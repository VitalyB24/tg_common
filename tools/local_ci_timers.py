"""Find the tests that depend on real time.

A test depends on real time when its result hangs on how fast the machine is:
it sleeps a fixed moment and then checks what another thread did, or it sets a
delay or a timeout so short that a pause between two of its own calls outlasts
it, or it asserts how many seconds something took. Such tests pass on a fast
idle machine and fail now and then on a loaded CI runner.

This module reads test files (``test_*.py``, ``*_test.py``, ``conftest.py``)
without running them and lists four kinds of places, each inside a function:

  sleep    ``sleep(x)`` with 0 < x < 1 s. ``in_loop`` tells a polling loop
           (usually harmless: it waits for a condition up to a deadline) from
           a single fixed sleep; ``before_assert`` says a check follows it.
  timeout  a wait shorter than 0.2 s: ``timeout=x`` in a call, or the first
           argument of ``.wait(x)`` / ``.join(x)`` / ``.result(x)``.
  delay    a delay shorter than 0.2 s put into the code under test: a patched
           or assigned attribute whose name speaks of time (``..._DELAY``,
           ``DEBOUNCE``, ``TTL``, ``INTERVAL``, ``..._SEC`` and the like), a
           keyword argument with such a name, or ``Timer(x, ...)``.
  elapsed  an ``assert`` that compares measured time with a number.

The list is a starting point for a person, not a verdict: a fake clock or a
patched ``sleep`` makes a listed place harmless, and ``local_ci.py slow`` runs
the listed tests on a simulated slow runner to see which of them really break.

``scan_tree`` returns the places and the node ids of the tests they belong to:
the test itself, or every test that uses the fixture or helper holding the
place - by its name, as a method through ``self`` or ``cls``, by the name of
its class, or through ``usefixtures``. A helper of another module is not read:
a test that names one of ``REAL_TIME_HELPERS`` is selected as it is. When in
doubt a test is selected - one run more costs seconds. Standard library only.
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import json
import re
import subprocess
import sys
from pathlib import Path

SLEEP_BELOW = 1.0
DELAY_BELOW = 0.2
SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache", ".ruff_cache"})
# Helpers of other modules that wait on real time inside. The scan reads test files only and never
# sees such a wait, so a test that names one of them is selected as it is.
REAL_TIME_HELPERS = frozenset({"OverlapProbe"})

_TIME_WORDS = re.compile(r"(delay|debounce|timeout|interval|grace|ttl|wait|period|backoff|sleep|tick|poll|"
                         r"window|throttle|cooldown|secs?$|seconds|_ms$|millis)", re.I)
_MILLIS = re.compile(r"(_ms$|millis)", re.I)
_ELAPSED_NAMES = re.compile(r"(elapsed|duration|took|delta|latency|spent|waited)", re.I)
_CLOCKS = frozenset({"time", "monotonic", "perf_counter"})
_WAITERS = frozenset({"wait", "join", "result"})
_PATCHERS = frozenset({"setattr", "setenv", "setitem", "object", "patch"})
_OPERATORS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
              ast.Div: lambda a, b: a / b}


@dataclasses.dataclass(frozen=True)
class Finding:
    file: str  # posix path relative to the scanned folder
    line: int
    function: str  # "test_x", "TestA.test_x", or the fixture / helper that holds the place
    kind: str  # "sleep", "timeout", "delay" or "elapsed"
    value: float  # seconds
    code: str  # the source line
    in_loop: bool = False
    before_assert: bool = False


@dataclasses.dataclass
class _Function:
    qualname: str
    is_test: bool
    autouse: bool
    names: frozenset[str]  # every name the function mentions: parameters, self.x / cls.x and usefixtures included


def is_test_file(name: str) -> bool:
    return name == "conftest.py" or (name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py")))


def _number(node: ast.AST | None, constants: dict[str, float]) -> float | None:
    if isinstance(node, ast.Constant):
        value = node.value
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _number(node.operand, constants)
        return None if value is None else -value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        left, right = _number(node.left, constants), _number(node.right, constants)
        if left is None or right is None:
            return None
        try:
            return _OPERATORS[type(node.op)](left, right)
        except ZeroDivisionError:
            return None
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _constants(body: list[ast.stmt], known: dict[str, float], *, deep: bool) -> dict[str, float]:
    """Names bound once to a number: ``DELAY = 0.05``. ``deep`` also looks inside nested blocks."""
    found = dict(known)
    nodes = (node for stmt in body for node in ast.walk(stmt)) if deep else iter(body)
    for node in nodes:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = _number(node.value, found)
            if value is not None:
                found[node.targets[0].id] = value
    return found


def _call_name(call: ast.Call) -> str:
    function = call.func
    if isinstance(function, ast.Attribute):
        return function.attr
    return function.id if isinstance(function, ast.Name) else ""


def _is_clock_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and not node.args and _call_name(node) in _CLOCKS


def _seconds(name: str, value: float) -> float:
    return value / 1000 if _MILLIS.search(name) else value


class _FunctionScan:
    def __init__(self, rel: str, lines: list[str], qualname: str, node: ast.AST, constants: dict[str, float]):
        self.rel, self.lines, self.qualname = rel, lines, qualname
        self.constants = _constants(node.body, constants, deep=True)
        self.uses_clock = any(_is_clock_call(child) for child in ast.walk(node))
        self.assert_lines = [child.lineno for child in ast.walk(node) if isinstance(child, ast.Assert)]
        self.findings: list[Finding] = []
        self.seen: set[tuple[int, str]] = set()
        for stmt in node.body:
            self.visit(stmt, False)

    def add(self, node: ast.AST, kind: str, value: float, in_loop: bool) -> None:
        if (node.lineno, kind) in self.seen:
            return
        self.seen.add((node.lineno, kind))
        code = self.lines[node.lineno - 1].strip() if node.lineno <= len(self.lines) else ""
        self.findings.append(Finding(self.rel, node.lineno, self.qualname, kind, round(value, 6), code, in_loop,
                                     any(line > node.lineno for line in self.assert_lines)))

    def visit(self, node: ast.AST, in_loop: bool) -> None:
        if isinstance(node, ast.Call):
            self.call(node, in_loop)
        elif isinstance(node, ast.Assign):
            value = _number(node.value, self.constants)
            for target in node.targets:
                if isinstance(target, ast.Attribute) and value is not None and _TIME_WORDS.search(target.attr) \
                        and 0 < _seconds(target.attr, value) < DELAY_BELOW:
                    self.add(node, "delay", _seconds(target.attr, value), in_loop)
        elif isinstance(node, ast.Assert) and self.uses_clock:
            self.elapsed(node, in_loop)
        inside = in_loop or isinstance(node, (ast.For, ast.AsyncFor, ast.While))
        for child in ast.iter_child_nodes(node):
            self.visit(child, inside)

    def call(self, call: ast.Call, in_loop: bool) -> None:
        name, args = _call_name(call), call.args
        first = _number(args[0], self.constants) if args else None
        if name == "sleep" and first is not None and 0 < first < SLEEP_BELOW:
            self.add(call, "sleep", first, in_loop)
        elif name == "Timer" and first is not None and 0 < first < DELAY_BELOW:
            self.add(call, "delay", first, in_loop)
        elif name in _WAITERS and first is not None and 0 < first < DELAY_BELOW:
            self.add(call, "timeout", first, in_loop)
        elif name == "wait_for" and len(args) >= 2:
            second = _number(args[1], self.constants)
            if second is not None and 0 < second < DELAY_BELOW:
                self.add(call, "timeout", second, in_loop)
        for keyword in call.keywords:
            value = _number(keyword.value, self.constants)
            if keyword.arg and value is not None and _TIME_WORDS.search(keyword.arg) \
                    and 0 < _seconds(keyword.arg, value) < DELAY_BELOW:
                self.add(call, "timeout" if "timeout" in keyword.arg.lower() else "delay",
                         _seconds(keyword.arg, value), in_loop)
        if name in _PATCHERS:
            self.patch(call, in_loop)

    def patch(self, call: ast.Call, in_loop: bool) -> None:
        """monkeypatch.setattr(obj, "SOME_DELAY", 0.05) and its relatives."""
        target = next((arg.value for arg in call.args
                       if isinstance(arg, ast.Constant) and isinstance(arg.value, str)), None)
        if not target or not _TIME_WORDS.search(target.rsplit(".", 1)[-1]):
            return
        for node in (*call.args, *(keyword.value for keyword in call.keywords)):
            value = _number(node, self.constants)
            if value is None and isinstance(node, ast.Constant) and isinstance(node.value, str) \
                    and node.value != target:
                try:
                    value = float(node.value)
                except ValueError:
                    value = None
            if value is not None and 0 < _seconds(target, value) < DELAY_BELOW:
                self.add(call, "delay", _seconds(target, value), in_loop)
                return

    def elapsed(self, node: ast.Assert, in_loop: bool) -> None:
        for compare in ast.walk(node.test):
            if not isinstance(compare, ast.Compare):
                continue
            sides = [compare.left, *compare.comparators]
            numbers = [value for value in (_number(side, {}) for side in sides) if value is not None]
            timed = any(_is_clock_call(child) or (isinstance(child, ast.Name) and _ELAPSED_NAMES.search(child.id))
                        for side in sides for child in ast.walk(side))
            if numbers and timed:
                self.add(node, "elapsed", numbers[0], in_loop)
                return


def _decorated_fixture(node: ast.AST) -> tuple[bool, bool]:
    """(is a pytest fixture, is autouse)."""
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
        if name == "fixture":
            autouse = isinstance(decorator, ast.Call) and any(
                keyword.arg == "autouse" and isinstance(keyword.value, ast.Constant) and keyword.value.value
                for keyword in decorator.keywords)
            return True, autouse
    return False, False


def _usefixtures(nodes: list[ast.AST]) -> set[str]:
    """The fixture names given to ``usefixtures(...)`` anywhere inside ``nodes``."""
    return {arg.value for node in nodes for call in ast.walk(node)
            if isinstance(call, ast.Call) and _call_name(call) == "usefixtures"
            for arg in call.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)}


def _marks(body: list[ast.stmt], decorators: list[ast.expr]) -> set[str]:
    """The fixtures a module or a class hands to every test inside it: ``usefixtures`` in its
    ``pytestmark`` or among the decorators of the class."""
    assigned = [stmt.value for stmt in body if isinstance(stmt, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in stmt.targets)]
    return _usefixtures([*assigned, *decorators])


def scan_source(text: str, rel: str) -> tuple[list[Finding], list[_Function]]:
    """The places in one test file and a summary of its functions. A file that does not parse gives nothing."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return [], []
    lines = text.splitlines()
    constants = _constants(tree.body, {}, deep=False)
    findings: list[Finding] = []
    functions: list[_Function] = []

    def take(node: ast.AST, owner: str, marked: set[str]) -> None:
        qualname = f"{owner}.{node.name}" if owner else node.name
        _fixture, autouse = _decorated_fixture(node)
        names = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
        names |= {child.arg for child in ast.walk(node) if isinstance(child, ast.arg)}
        # A method helper is called as ``self.helper`` or ``cls.helper``; a real-time helper of
        # another module may be named as ``module.Helper``.
        names |= {child.attr for child in ast.walk(node) if isinstance(child, ast.Attribute)
                  and (child.attr in REAL_TIME_HELPERS
                       or isinstance(child.value, ast.Name) and child.value.id in ("self", "cls"))}
        is_test = node.name.startswith("test") and (not owner or owner.startswith("Test"))
        names |= marked | _usefixtures(node.decorator_list)
        functions.append(_Function(qualname, is_test, autouse, frozenset(names)))
        findings.extend(_FunctionScan(rel, lines, qualname, node, constants).findings)

    marked = _marks(tree.body, [])
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            take(node, "", marked)
        elif isinstance(node, ast.ClassDef):
            inside = marked | _marks(node.body, node.decorator_list)
            for member in node.body:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    take(member, node.name, inside)
    return findings, functions


def _reached_as(function: _Function) -> set[str]:
    """The names a test reaches a helper or a fixture by: its own and, for a method of a helper
    class, the name of the class - a test builds the object and calls the method on it."""
    owner, _, simple = function.qualname.rpartition(".")
    return {simple, owner} if owner and not owner.startswith("Test") else {simple}


def _closure(seeds: set[str], functions: list[_Function]) -> set[str]:
    """``seeds`` plus the helpers and fixtures that reach them, by name."""
    names = set(seeds)
    grown = True
    while grown:
        grown = False
        for function in functions:
            simple = function.qualname.rsplit(".", 1)[-1]
            if not function.is_test and simple not in names and function.names & names:
                names |= _reached_as(function)
                grown = True
    return names


def select_tests(scanned: dict[str, tuple[list[Finding], list[_Function]]]) -> list[str]:
    """Node ids of the tests the findings belong to: a test with a finding, or a test that uses a
    helper or fixture with one (a conftest fixture counts for the tests below its folder; an autouse
    fixture is left out, it would select everything), and a test that reaches one of
    ``REAL_TIME_HELPERS`` - a helper whose wait sits in a module this scan does not read."""
    selected: set[str] = set()
    shared: list[tuple[str, set[str]]] = []  # (conftest folder, fixture names)
    per_file: dict[str, set[str]] = {}
    for rel, (findings, functions) in scanned.items():
        by_name = {function.qualname: function for function in functions}
        seeds: set[str] = set(REAL_TIME_HELPERS)
        for finding in findings:
            function = by_name.get(finding.function)
            if function is None or function.autouse:
                continue
            if function.is_test:
                selected.add(f"{rel}::{function.qualname.replace('.', '::')}")
            else:
                seeds |= _reached_as(function)
        if seeds:
            names = _closure(seeds, functions)
            per_file[rel] = names
            if rel.rsplit("/", 1)[-1] == "conftest.py":
                shared.append((rel.rsplit("/", 1)[0] + "/" if "/" in rel else "", names))
    for rel, (_findings, functions) in scanned.items():
        names = set(per_file.get(rel, ()))
        for folder, fixture_names in shared:
            if rel.startswith(folder):
                names |= fixture_names
        if not names:
            continue
        for function in functions:
            if function.is_test and function.names & names:
                selected.add(f"{rel}::{function.qualname.replace('.', '::')}")
    return sorted(selected)


def _test_files(base: Path, tracked_only: bool) -> list[Path]:
    if tracked_only:
        listed = subprocess.run(["git", "-C", str(base), "ls-files", "-z", "--", "*.py"], capture_output=True,
                                stdin=subprocess.DEVNULL)
        names = [name for name in listed.stdout.decode("utf-8", "replace").split("\0") if name]
        return sorted(base / name for name in names if is_test_file(name.rsplit("/", 1)[-1]))
    found: list[Path] = []
    stack = [base]
    while stack:
        folder = stack.pop()
        for entry in sorted(folder.iterdir()):
            if entry.is_dir():
                # Another repository checked out inside this one has its own workflow folder.
                if entry.name not in SKIP_DIRS and not (entry / ".github").is_dir():
                    stack.append(entry)
            elif is_test_file(entry.name):
                found.append(entry)
    return sorted(found)


def scan_tree(base: Path, tracked_only: bool = False) -> tuple[list[Finding], list[str]]:
    """Every place in the test files below ``base`` and the node ids of the tests they belong to.
    ``tracked_only`` takes the files git tracks instead of walking the folder."""
    scanned: dict[str, tuple[list[Finding], list[_Function]]] = {}
    for path in _test_files(base, tracked_only):
        rel = path.relative_to(base).as_posix()
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        scanned[rel] = scan_source(text, rel)
    findings = sorted((finding for found, _functions in scanned.values() for finding in found),
                      key=lambda finding: (finding.file, finding.line, finding.kind))
    return findings, select_tests(scanned)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", nargs="?", default=".", help="the repository to scan (the current folder)")
    parser.add_argument("--json", action="store_true", help="print JSON instead of lines")
    args = parser.parse_args(argv)
    findings, node_ids = scan_tree(Path(args.folder).resolve())
    if args.json:
        json.dump({"places": [dataclasses.asdict(finding) for finding in findings], "tests": node_ids},
                  sys.stdout, ensure_ascii=False, indent=1)
        return 0
    for finding in findings:
        print(f"{finding.file}:{finding.line}  {finding.function}  {finding.kind} {finding.value:g}s  {finding.code}")
    print(f"{len(findings)} place(s) in {len(node_ids)} test(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
