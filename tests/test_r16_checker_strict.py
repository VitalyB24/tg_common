"""Tests for the ``--strict`` switch of tg_common.tools.check_proxy_discipline:
a flat-layout module skipped for its star import is still noted and counted in
the summary line, and under ``--strict`` (``run(..., strict=True)``) that skip
is also a failure (exit 1) with its own line, so a module whose bare globals
cannot be analysed never passes CI unseen; without the switch the exit code
and the output are the ones of before."""
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common.tools.check_proxy_discipline import FLAT_HINT, flat_modules, main, run

SCRIPT = Path(tg_common.__file__).resolve().parent / "tools" / "check_proxy_discipline.py"

CLEAN = "LIMIT = 3\n\n\ndef f(x):\n    return len(x) + LIMIT\n"
STAR = "from os.path import *\n\n\ndef g():\n    return join('a', 'b')\n"
BAD = "def h():\n    return _PROBE_UNDEFINED_GLOBAL\n"
SKIP_NOTE = "check_proxy_discipline: star.py has a star import - skipped"
SUMMARY = "check_proxy_discipline: OK - 1 module(s) clean, 1 skipped"
STRICT_LINE = "check_proxy_discipline: 1 module(s) skipped (star import) - fail under --strict"


def _write(root: Path, name: str, text: str) -> Path:
    p = root / name
    p.write_text(text, encoding="utf-8")
    return p


def _root(tmp_path: Path, *, with_star: bool = True) -> Path:
    _write(tmp_path, "clean.py", CLEAN)
    if with_star:
        _write(tmp_path, "star.py", STAR)
    return tmp_path


def test_strict_flag_fails_on_a_skipped_module_after_the_summary_line(tmp_path, capsys):
    root = _root(tmp_path)
    assert main(["--root", str(root), "--strict"]) == 1
    assert capsys.readouterr().out.splitlines() == [SKIP_NOTE, SUMMARY, STRICT_LINE]


def test_run_strict_keyword_fails_on_a_skipped_module(tmp_path):
    root = _root(tmp_path)
    lines = []
    rc = run(root, flat_modules(root), layout="flat", hint=FLAT_HINT, strict=True,
             out=lines.append)
    assert rc == 1
    assert lines == [SKIP_NOTE, SUMMARY, STRICT_LINE]


def test_strict_is_silent_when_nothing_is_skipped(tmp_path, capsys):
    root = _root(tmp_path, with_star=False)
    assert main(["--root", str(root), "--strict"]) == 0
    assert capsys.readouterr().out.strip() == "check_proxy_discipline: OK - 1 module(s) clean, 0 skipped"


def test_strict_still_lists_the_violations(tmp_path, capsys):
    root = _root(tmp_path)
    _write(root, "bad.py", BAD)
    assert main(["--root", str(root), "--strict"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("bad.py: h() references bare global '_PROBE_UNDEFINED_GLOBAL'")
    assert SKIP_NOTE in out
    assert "check_proxy_discipline: 1 violation(s)" in out


def test_strict_reaches_the_plain_script(tmp_path):
    root = _root(tmp_path)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
    p = subprocess.run([sys.executable, "-I", str(SCRIPT), "--root", str(root), "--strict"],
                       capture_output=True, text=True, encoding="utf-8", env=env, timeout=60)
    assert p.returncode == 1, p.stdout + p.stderr
    assert p.stdout.splitlines() == [SKIP_NOTE, SUMMARY, STRICT_LINE]


def test_without_strict_a_skipped_module_still_passes(tmp_path, capsys):
    root = _root(tmp_path)
    assert main(["--root", str(root)]) == 0
    assert capsys.readouterr().out.splitlines() == [SKIP_NOTE, SUMMARY]
