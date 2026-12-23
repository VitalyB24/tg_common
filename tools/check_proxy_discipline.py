"""Guard the late-binding discipline of the modules split out of a bot's bot.py.

Every module extracted from the ``bot.py`` monolith reaches shared state and
its former neighbours through a call-time proxy (an ``import bot`` inside the
function and ``bot.<name>``, or a package's late-binding proxies
``bot.<name>`` / ``tasks.<name>``), never through a bare global that used to
resolve in the monolith's namespace. A missed prefix compiles fine and only
explodes (NameError) when that code path runs, which for rarely exercised
paths can be long after the refactor. This checker finds such names
statically: any symbol a function references that is neither local, nor bound
at the module's top level, nor a builtin, is a violation. (ruff's F821 covers
most of this; the checker adds write-only ``global X`` declarations and needs
no project ruff configuration.)

Two layouts share the one analysis:
  * ``flat`` - the top-level ``*.py`` of a single-directory bot
    (``flat_modules``), minus ``bot.py`` itself (the namespace being proxied),
    ``conftest.py`` and the ``make-`` / ``test_`` / ``_streaming_smoke``
    files. A star import of a module next to the file (``from x import *``
    or ``from .x import *`` with ``x.py`` in the same directory) is read from
    that file's own top-level bindings - its literal ``__all__`` when it has
    one, else its public names, star imports followed - and the module is
    analysed like any other; a module whose star import cannot be read that
    way (a library, a dotted or a missing module) is skipped with a note.
  * ``package`` - the controller modules of a package (``package_modules``):
    the files matching the patterns plus every module of the package that
    reaches for the late-binding proxies (the ``_bot_proxy`` marker), so a
    controller named outside the closed list is scanned too instead of
    passing CI unseen. The pure view modules built on a star import hold no
    proxy and stay out.

A bot keeps a thin ``tools/check_proxy_discipline.py`` forwarder that locates
``tg_common`` and calls ``run`` with its layout (the README shows it). This
file is also a CLI, as a module (``python -m tg_common.tools.check_proxy_discipline
--root DIR``) and as a plain script (stdlib only, nothing to import);
``--root`` defaults to the current directory.

Exit codes: 0 - clean; 1 - violations (listed per file / function / name), or - under
``--strict`` (``run(..., strict=True)``) - a flat-layout module skipped for its star import:
such a module's bare globals pass unseen, and the switch makes that skip a failure instead
of a note; 2 - nothing to check: the flat layout found no module besides the skipped ones,
the package layout no controller module (a wrong folder or pattern list must not read as a
pass), or a wrong command line.
"""
from __future__ import annotations

import argparse
import ast
import builtins
import symtable
import sys
from collections.abc import Callable, Iterable
from pathlib import Path

SKIP_NAMES = frozenset({"bot.py", "conftest.py"})
SKIP_PREFIXES = ("make-", "test_", "_streaming_smoke")
# The controller modules of the package layout's first consumer.
PATTERNS = ("jobs_*.py", "handlers.py", "predictions.py",
            "views.py", "admin_cmds.py", "_db_*.py")
PROXY_MARKER = "_bot_proxy"
LAYOUTS = ("flat", "package")
FLAT_HINT = "missing call-time 'import bot' / bot. prefix?"
PACKAGE_HINT = "missing bot./tasks. proxy prefix?"
BUILTINS = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__",
                                 "__loader__", "__package__", "__builtins__"}


def _module_bindings(tree: ast.Module) -> set[str]:
    """Names actually BOUND at the module's top level. symtable's module table
    is not usable for this: a ``global X`` inside a function adds X to the
    module table even when nothing at the top level ever binds it - exactly
    the miss this checker exists to catch. The body of an ``if`` that never
    runs (``if TYPE_CHECKING:``, a constant false) binds nothing: a name kept
    for the type checker alone is a NameError when the function runs."""
    names: set[str] = set()

    def bind_target(t):
        if isinstance(t, ast.Name):
            names.add(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                bind_target(e)
        elif isinstance(t, ast.Starred):
            bind_target(t.value)

    def never_runs(test):
        # ``if TYPE_CHECKING:`` (bare or as ``typing.TYPE_CHECKING``) and
        # ``if False:`` - a body kept for the type checker, never executed.
        if isinstance(test, ast.Constant):
            return not test.value
        return (test.id if isinstance(test, ast.Name)
                else getattr(test, "attr", None)) == "TYPE_CHECKING"

    def bind_walrus(node):
        # ``NAME := value`` binds in the scope that evaluates the expression:
        # follow the expressions of a statement, not its nested statements
        # (scan visits them itself) and not the scope a lambda opens.
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.stmt, ast.Lambda)):
                continue
            if isinstance(child, ast.NamedExpr):
                names.add(child.target.id)
            bind_walrus(child)

    def scan(body):
        for node in body:
            bind_walrus(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                names.add(node.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    bind_target(t)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                bind_target(node.target)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    names.add(a.asname or a.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                for a in node.names:
                    names.add(a.asname or a.name)
            elif isinstance(node, (ast.If, ast.Try, ast.TryStar)):
                if not (isinstance(node, ast.If) and never_runs(node.test)):
                    scan(node.body)
                for h in getattr(node, "handlers", []):
                    scan(h.body)
                scan(node.orelse)
                scan(getattr(node, "finalbody", []))
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    for p in ast.walk(case.pattern):
                        if isinstance(p, (ast.MatchAs, ast.MatchStar)) and p.name:
                            names.add(p.name)
                        elif isinstance(p, ast.MatchMapping) and p.rest:
                            names.add(p.rest)
                    scan(case.body)
            elif isinstance(node, ast.TypeAlias):
                names.add(node.name.id)
            elif isinstance(node, (ast.For, ast.While)):
                if isinstance(node, ast.For):
                    bind_target(node.target)
                scan(node.body)
                scan(node.orelse)
            elif isinstance(node, ast.With):
                for item in node.items:
                    if item.optional_vars is not None:
                        bind_target(item.optional_vars)
                scan(node.body)
    scan(tree.body)
    return names


def _star_sources(tree: ast.Module) -> list[tuple[str | None, int]]:
    """The ``(module, level)`` of every ``from ... import *`` in ``tree``."""
    return [(n.module, n.level) for n in ast.walk(tree)
            if isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names)]


def _literal_all(tree: ast.Module) -> list[str] | None:
    """The strings of a top-level ``__all__ = [...]`` / ``(...)`` literal; None
    when there is none, or when ``__all__`` is also built some other way (an
    augmented assignment, a call, an ``append``) - then every public name is
    the only safe assumption."""
    names: list[str] | None = None
    for node in tree.body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, (ast.AnnAssign, ast.AugAssign)) else [])
        if not any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            continue
        value = node.value if isinstance(node, (ast.Assign, ast.AnnAssign)) else None
        if not (isinstance(value, (ast.List, ast.Tuple))
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in value.elts)):
            return None
        names = [e.value for e in value.elts]
    if any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "__all__"
           for n in ast.walk(tree)):
        return None
    return names


def _star_bindings(path: Path, tree: ast.Module,
                   seen: tuple[Path, ...] = ()) -> tuple[set[str], bool]:
    """What the star imports of the module at ``path`` bring in: the names,
    and whether every one of them could be read. A readable source is a
    module next to the file - ``from x import *`` or ``from .x import *``
    with ``x.py`` in the same directory; its exports are its literal
    ``__all__`` or else its public top-level bindings plus what its own star
    imports bring in (followed the same way; a cycle adds nothing new).
    Anything else - a library, a dotted or a deeper relative module, a
    missing or unparsable file - cannot be read."""
    names: set[str] = set()
    complete = True
    seen = seen + (path.resolve(),)
    for module, level in _star_sources(tree):
        file = path.parent / f"{module}.py" if module and "." not in module and level <= 1 else None
        if file is None or not file.is_file():
            complete = False
            continue
        if file.resolve() in seen:
            continue
        try:
            sub = ast.parse(file.read_text(encoding="utf-8-sig"), str(file))
        except (OSError, SyntaxError, UnicodeDecodeError):
            complete = False
            continue
        exported = _literal_all(sub)
        if exported is None:
            sub_names, sub_complete = _star_bindings(file, sub, seen)
            complete = complete and sub_complete
            exported = [n for n in _module_bindings(sub) | sub_names
                        if not n.startswith("_") and n != "*"]
        names.update(exported)
    return names, complete


def check_file(path: Path, *, skip_star_imports: bool = True) -> list[tuple[str, str]] | None:
    """The ``(function, name)`` pairs of ``path`` where a function reaches for
    a name that is neither local, nor bound at the module's top level, nor a
    builtin; an empty list for a clean module. The names a star import of a
    module next to the file brings in (``_star_bindings``) count as bound at
    the top level. None when a star import cannot be read that way and
    ``skip_star_imports`` is on (such a module cannot be analysed); with it
    off the module is analysed with the names that could be read. The file
    is read as ``utf-8-sig``, so a BOM does not count as
    a syntax error."""
    src = path.read_text(encoding="utf-8-sig")
    tree = ast.parse(src, str(path))
    star_names, star_complete = _star_bindings(path, tree)
    if skip_star_imports and not star_complete:
        return None
    top = symtable.symtable(src, str(path), "exec")
    module_names = _module_bindings(tree) | star_names
    bad: list[tuple[str, str]] = []

    def walk(scope):
        for sym in scope.get_symbols():
            if sym.get_name() in BUILTINS:
                continue
            if not (sym.is_referenced() or sym.is_assigned()):
                continue
            # In a function scope a symbol resolved neither locally nor as a
            # parameter/cell must come from the module globals. An explicit
            # ``global X`` (is_declared_global) is a write path to the module
            # namespace and must be flagged even when symtable does not mark
            # it referenced (write-only globals).
            if scope.get_type() != "module" and (
                    sym.is_global() or sym.is_declared_global()):
                if sym.get_name() not in module_names:
                    bad.append((scope.get_name(), sym.get_name()))
        for child in scope.get_children():
            walk(child)

    for child in top.get_children():
        walk(child)
    return bad


def flat_modules(root: Path, *, skip_names: Iterable[str] = SKIP_NAMES,
                 skip_prefixes: Iterable[str] = SKIP_PREFIXES) -> list[Path]:
    """The top-level ``*.py`` of ``root`` in name order, without the files in
    ``skip_names`` and the ones starting with one of ``skip_prefixes``."""
    skip_names = set(skip_names)
    skip_prefixes = tuple(skip_prefixes)
    return [p for p in sorted(root.glob("*.py"))
            if p.name not in skip_names and not p.name.startswith(skip_prefixes)]


def package_modules(root: Path, package: str, patterns: tuple[str, ...], *,
                    proxy_marker: str = PROXY_MARKER) -> list[Path]:
    """The controller modules of ``root/package``: the files matching
    ``patterns`` plus every ``*.py`` of the package whose source mentions
    ``proxy_marker`` (the proxy module itself, ``<proxy_marker>.py``, aside),
    in path order. An empty marker turns the source scan off."""
    pkg = root / package
    files = {p for pat in patterns for p in pkg.glob(pat)}
    if proxy_marker:
        for p in pkg.glob("*.py"):
            if p.name != f"{proxy_marker}.py" and proxy_marker in p.read_text(encoding="utf-8-sig"):
                files.add(p)
    return sorted(files)


def _relative(path: Path, root: Path) -> Path:
    try:
        return path.relative_to(root)
    except ValueError:
        return path


def run(root: Path, files: list[Path], *, layout: str, hint: str,
        out: Callable[[str], object] = print, strict: bool = False) -> int:
    """Check ``files`` (paths under ``root``), print one line per violation
    and the summary line through ``out``, and return the exit code: 0 clean,
    1 with violations, 2 with nothing to check. ``layout`` picks the flat or
    the package conventions (the star-import skip and its count are the flat
    layout's; an empty set is a failure with a line of its own and exit code
    2 in either layout - a wrong folder or pattern list must not pass as
    clean);
    ``hint`` ends every violation line. With ``strict`` a flat-layout skip is
    a failure too: the summary line is followed by its own line and the exit
    code is 1."""
    if layout not in LAYOUTS:
        raise ValueError(f"layout must be one of {LAYOUTS}, not {layout!r}")
    if not files:
        if layout == "package":
            out("check_proxy_discipline: no controller modules found - nothing was checked "
                "(a wrong package folder or pattern list?)")
        else:
            out("check_proxy_discipline: no modules found - nothing was checked "
                "(a wrong folder, or no module besides bot.py?)")
        return 2
    failures = skipped = scanned = 0
    for f in files:
        result = check_file(f, skip_star_imports=(layout == "flat"))
        if result is None:
            skipped += 1
            out(f"check_proxy_discipline: {f.name} has a star import - skipped")
            continue
        scanned += 1
        rel = _relative(f, root)
        for func, name in result:
            out(f"{rel}: {func}() references bare global '{name}' "
                f"(not module-level, not builtin - {hint})")
            failures += 1
    if failures:
        out(f"check_proxy_discipline: {failures} violation(s)")
        return 1
    if layout == "flat":
        out(f"check_proxy_discipline: OK - {scanned} module(s) clean, {skipped} skipped")
    else:
        out(f"check_proxy_discipline: OK - {len(files)} module(s) clean")
    if strict and skipped:
        out(f"check_proxy_discipline: {skipped} module(s) skipped (star import) - fail under --strict")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="check_proxy_discipline",
        description="Flag bare globals in the modules split out of a bot's bot.py "
                    "(a missed call-time 'import bot' / proxy prefix).")
    ap.add_argument("--root", default=".", metavar="DIR",
                    help="the bot folder (default: the current directory)")
    ap.add_argument("--layout", choices=LAYOUTS, default="flat",
                    help="flat: the top-level modules of DIR; package: the controller "
                         "modules of a package under DIR (default: flat)")
    ap.add_argument("--package", default=None, metavar="NAME",
                    help="package layout: the package folder under DIR (required with "
                         "--layout package)")
    ap.add_argument("--pattern", action="append", default=None, metavar="GLOB",
                    help="package layout: a file pattern to scan; repeatable, the given "
                         "patterns replace the default list (" + ", ".join(PATTERNS) + ")")
    ap.add_argument("--skip", action="append", default=None, metavar="NAME",
                    help="flat layout: a file name to leave out; repeatable, added to the "
                         "default set (" + ", ".join(sorted(SKIP_NAMES)) + ")")
    ap.add_argument("--skip-prefix", action="append", default=None, metavar="P",
                    help="flat layout: a file-name prefix to leave out; repeatable, added to "
                         "the default set (" + ", ".join(SKIP_PREFIXES) + ")")
    ap.add_argument("--strict", action="store_true",
                    help="flat layout: a module skipped for its star import fails the run "
                         "(exit 1) instead of only being noted")
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    if args.layout == "flat":
        files = flat_modules(root, skip_names=SKIP_NAMES | set(args.skip or ()),
                             skip_prefixes=SKIP_PREFIXES + tuple(args.skip_prefix or ()))
        return run(root, files, layout="flat", hint=FLAT_HINT, strict=args.strict)
    if not args.package:
        ap.error("--layout package needs --package NAME")
    files = package_modules(root, args.package, tuple(args.pattern or PATTERNS))
    return run(root, files, layout="package", hint=PACKAGE_HINT)


if __name__ == "__main__":
    sys.exit(main())
