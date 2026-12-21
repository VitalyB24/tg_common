"""Tests for tg_common.tools.check_proxy_discipline: the bare-global analysis
(a name a function reaches for that is neither local, nor bound at the
module's top level, nor a builtin; a write-only ``global X``), the flat and
the package module sets, the report lines and exit codes of both layouts, and
the CLI in-process and as a plain script."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common.tools.check_proxy_discipline import (FLAT_HINT, PACKAGE_HINT, PATTERNS,
                                                    SKIP_NAMES, SKIP_PREFIXES, check_file,
                                                    flat_modules, main, package_modules, run)

SCRIPT = Path(tg_common.__file__).resolve().parent / "tools" / "check_proxy_discipline.py"

CLEAN = (
    "import os\n"
    "from pathlib import Path as P\n"
    "LIMIT = 3\n"
    "\n"
    "def uses_locals_module_names_and_builtins(x):\n"
    "    y = len(x) + LIMIT\n"
    "    return os.path.join(str(y), P('a').name)\n"
    "\n"
    "def call_time_proxy(chat_id):\n"
    "    import bot\n"
    "    return bot.send_message(chat_id, 'hi')\n"
)
BAD = (
    "def _probe_bad():\n"
    "    return _PROBE_UNDEFINED_GLOBAL\n"
)
PROXY_USER = "from pkg._bot_proxy import BotProxy\nbot = BotProxy()\n\n"
NOTHING_TO_CHECK = ("check_proxy_discipline: no controller modules found - nothing was checked "
                    "(a wrong package folder or pattern list?)")


def _write(root: Path, name: str, text: str, encoding: str = "utf-8") -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding=encoding)
    return p


def _run(root, files, **kw):
    lines = []
    rc = run(root, files, out=lines.append, **kw)
    return rc, lines


# ---- check_file: the analysis --------------------------------------------------

def test_clean_module_has_no_violations(tmp_path):
    assert check_file(_write(tmp_path, "clean.py", CLEAN)) == []


def test_bare_global_in_a_function_is_a_violation(tmp_path):
    assert check_file(_write(tmp_path, "bad.py", BAD)) == [("_probe_bad", "_PROBE_UNDEFINED_GLOBAL")]


def test_write_only_global_without_a_top_level_binding_is_a_violation(tmp_path):
    src = "def bump():\n    global COUNTER\n    COUNTER = 1\n"
    assert check_file(_write(tmp_path, "w.py", src)) == [("bump", "COUNTER")]


def test_global_declared_and_bound_at_the_top_level_is_fine(tmp_path):
    src = "COUNTER = 0\n\ndef bump():\n    global COUNTER\n    COUNTER += 1\n"
    assert check_file(_write(tmp_path, "w.py", src)) == []


def test_every_top_level_binding_form_counts(tmp_path):
    src = (
        "import json as J\n"
        "try:\n    import fancy\nexcept ImportError:\n    fancy = None\n"
        "if J:\n    FLAG = 1\nelse:\n    FLAG = 0\n"
        "A, (B, *C) = 1, (2, 3)\n"
        "D: int = 4\n"
        "for I in range(2):\n    pass\n"
        "with open(__file__) as FH:\n    pass\n"
        "class K:\n    pass\n"
        "def outer(v):\n"
        "    def inner():\n"
        "        return (v, J, fancy, FLAG, A, B, C, D, I, FH, K, outer)\n"
        "    return inner\n"
    )
    assert check_file(_write(tmp_path, "forms.py", src)) == []


def test_star_import_module_is_skipped_unless_asked(tmp_path):
    p = _write(tmp_path, "star.py", "from os.path import *\n\ndef f():\n    return join('a', 'b')\n")
    assert check_file(p) is None
    assert check_file(p, skip_star_imports=False) == [("f", "join")]


def test_check_file_reads_a_utf8_bom(tmp_path):
    p = _write(tmp_path, "bom.py", CLEAN, encoding="utf-8-sig")
    assert p.read_bytes().startswith(b"\xef\xbb\xbf")
    assert check_file(p) == []


# ---- the module sets ----------------------------------------------------------

def test_flat_modules_skips_bot_conftest_and_the_prefixes(tmp_path):
    for name in ("bot.py", "conftest.py", "make-report.py", "test_x.py", "_streaming_smoke.py",
                 "b_mod.py", "a_mod.py", "notes.txt"):
        _write(tmp_path, name, "X = 1\n")
    _write(tmp_path, "sub/nested.py", "X = 1\n")
    assert [p.name for p in flat_modules(tmp_path)] == ["a_mod.py", "b_mod.py"]
    custom = flat_modules(tmp_path, skip_names={"a_mod.py"}, skip_prefixes=("make-",))
    assert [p.name for p in custom] == ["_streaming_smoke.py", "b_mod.py", "bot.py",
                                        "conftest.py", "test_x.py"]
    assert SKIP_NAMES == {"bot.py", "conftest.py"}
    assert SKIP_PREFIXES == ("make-", "test_", "_streaming_smoke")


@pytest.fixture
def pkg_root(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/_bot_proxy.py", "class BotProxy:\n    pass\n")
    _write(tmp_path, "pkg/jobs_a.py", PROXY_USER + "def tick():\n    return bot.now()\n")
    _write(tmp_path, "pkg/handlers.py", "def handle(u):\n    return u\n")
    _write(tmp_path, "pkg/notify.py", PROXY_USER + "def ping():\n    return bot.ping()\n")
    _write(tmp_path, "pkg/_render_x.py", "from ._render_core import *\n\ndef draw():\n    return esc('x')\n")
    _write(tmp_path, "pkg/util.py", "def plain():\n    return 1\n")
    _write(tmp_path, "pkg/views.py", "def view():\n    return 1\n")
    return tmp_path


def test_package_modules_takes_the_patterns_and_the_proxy_users_not_the_proxy(pkg_root):
    names = [p.name for p in package_modules(pkg_root, "pkg", PATTERNS)]
    assert names == ["handlers.py", "jobs_a.py", "notify.py", "views.py"]
    only = package_modules(pkg_root, "pkg", ("util.py",), proxy_marker="")
    assert [p.name for p in only] == ["util.py"]
    assert package_modules(pkg_root, "elsewhere", PATTERNS) == []


# ---- run: the report lines and exit codes ---------------------------------------

def test_flat_run_reports_ok_with_the_counts(tmp_path):
    _write(tmp_path, "clean.py", CLEAN)
    _write(tmp_path, "star.py", "from os.path import *\n")
    _write(tmp_path, "bot.py", BAD)              # the proxied namespace: never scanned
    rc, lines = _run(tmp_path, flat_modules(tmp_path), layout="flat", hint=FLAT_HINT)
    assert rc == 0
    assert lines == ["check_proxy_discipline: star.py has a star import - skipped",
                     "check_proxy_discipline: OK - 1 module(s) clean, 1 skipped"]


def test_flat_run_lists_each_violation_with_the_hint_and_fails(tmp_path):
    _write(tmp_path, "bad.py", BAD + "\n\ndef other():\n    global LATE\n    LATE = 2\n")
    _write(tmp_path, "clean.py", CLEAN)
    rc, lines = _run(tmp_path, flat_modules(tmp_path), layout="flat", hint=FLAT_HINT)
    assert rc == 1
    assert lines == [
        "bad.py: _probe_bad() references bare global '_PROBE_UNDEFINED_GLOBAL' "
        "(not module-level, not builtin - missing call-time 'import bot' / bot. prefix?)",
        "bad.py: other() references bare global 'LATE' "
        "(not module-level, not builtin - missing call-time 'import bot' / bot. prefix?)",
        "check_proxy_discipline: 2 violation(s)",
    ]


def test_package_run_reports_the_count_and_a_violation_with_the_package_hint(pkg_root):
    files = package_modules(pkg_root, "pkg", PATTERNS)
    rc, lines = _run(pkg_root, files, layout="package", hint=PACKAGE_HINT)
    assert rc == 0 and lines == ["check_proxy_discipline: OK - 4 module(s) clean"]
    _write(pkg_root, "pkg/notify.py", PROXY_USER + BAD)
    rc, lines = _run(pkg_root, files, layout="package", hint=PACKAGE_HINT)
    rel = Path("pkg") / "notify.py"
    assert rc == 1 and lines == [
        f"{rel}: _probe_bad() references bare global '_PROBE_UNDEFINED_GLOBAL' "
        "(not module-level, not builtin - missing bot./tasks. proxy prefix?)",
        "check_proxy_discipline: 1 violation(s)",
    ]


def test_package_run_without_modules_is_a_failure_not_a_pass(tmp_path):
    rc, lines = _run(tmp_path, [], layout="package", hint=PACKAGE_HINT)
    assert rc == 2 and lines == [NOTHING_TO_CHECK]


def test_star_import_view_modules_stay_out_of_the_package_scan(pkg_root):
    files = package_modules(pkg_root, "pkg", PATTERNS)
    rc, lines = _run(pkg_root, files, layout="package", hint=PACKAGE_HINT)
    assert rc == 0 and not any("_render_" in line for line in lines)


def test_run_rejects_an_unknown_layout(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, [], layout="nested", hint="?")


def test_a_file_outside_the_root_is_reported_by_its_own_path(tmp_path):
    bad = _write(tmp_path / "elsewhere", "bad.py", BAD)
    rc, lines = _run(tmp_path / "root", [bad], layout="flat", hint="h")
    assert rc == 1 and lines[0].startswith(f"{bad}: _probe_bad()")


# ---- the CLI ------------------------------------------------------------------

def test_main_flat_defaults_and_the_skip_options(tmp_path, capsys):
    _write(tmp_path, "clean.py", CLEAN)
    _write(tmp_path, "bot.py", BAD)
    _write(tmp_path, "extra.py", BAD)
    _write(tmp_path, "gen_x.py", BAD)
    assert main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "extra.py: _probe_bad()" in out and "gen_x.py: _probe_bad()" in out
    assert "bot.py" not in out
    assert main(["--root", str(tmp_path), "--skip", "extra.py", "--skip-prefix", "gen_"]) == 0
    assert capsys.readouterr().out.strip() == "check_proxy_discipline: OK - 1 module(s) clean, 0 skipped"


def test_main_package_layout_patterns_and_package(pkg_root, capsys):
    assert main(["--root", str(pkg_root), "--layout", "package", "--package", "pkg"]) == 0
    assert capsys.readouterr().out.strip() == "check_proxy_discipline: OK - 4 module(s) clean"
    _write(pkg_root, "pkg/util.py", BAD)
    assert main(["--root", str(pkg_root), "--layout", "package", "--package", "pkg",
                 "--pattern", "util.py", "--pattern", "views.py"]) == 1
    out = capsys.readouterr().out
    assert "util.py: _probe_bad()" in out and "check_proxy_discipline: 1 violation(s)" in out
    assert main(["--root", str(pkg_root), "--layout", "package", "--package", "nothere"]) == 2
    assert capsys.readouterr().out.strip() == NOTHING_TO_CHECK


def test_cli_runs_as_a_plain_script_in_isolated_mode(tmp_path):
    """The bots' forwarders and CI call the file directly; ``-I`` proves it
    needs nothing on sys.path (standard library only)."""
    _write(tmp_path, "clean.py", CLEAN)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")

    def cli(*args):
        p = subprocess.run([sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), *args],
                           capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
        return p.returncode, p.stdout + p.stderr

    rc, out = cli()
    assert rc == 0, out
    assert out.strip() == "check_proxy_discipline: OK - 1 module(s) clean, 0 skipped"
    rc, out = cli("--layout", "package")
    assert rc == 2 and "--layout package needs --package NAME" in out, out
    rc, out = cli("--layout", "package", "--package", "pkg")
    assert rc == 2, out
    assert out.strip() == NOTHING_TO_CHECK
    _write(tmp_path, "bad.py", BAD)
    rc, out = cli()
    assert rc == 1, out
    assert ("bad.py: _probe_bad() references bare global '_PROBE_UNDEFINED_GLOBAL' "
            "(not module-level, not builtin - missing call-time 'import bot' / bot. prefix?)") in out
    assert out.strip().splitlines()[-1] == "check_proxy_discipline: 1 violation(s)"
