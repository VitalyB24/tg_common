"""Tests for the star-import handling of tg_common.tools.check_proxy_discipline:
``from x import *`` naming a module next to the checked file (``x.py`` in the
same directory, also written ``from .x import *``) is read from that file's
own top-level bindings - its literal ``__all__`` when it has one, else its
public names, star imports followed - so the module is analysed like any other
and a bare global in it is a violation; a star import that cannot be read that
way (a library such as ``os.path``) still skips the module with the same note."""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools.check_proxy_discipline import FLAT_HINT, check_file, flat_modules, main, run

HELPER = "import os\n\nVALUE = 1\n_hidden = 2\n\n\ndef join(a, b):\n    return a + b\n"
USES_EXPORTS = "from helper import *\n\n\ndef f():\n    return join(str(VALUE), os.sep)\n"
USES_MISSING = "from helper import *\n\n\ndef f():\n    return join(str(VALUE), missing)\n"
USES_HIDDEN = "from helper import *\n\n\ndef f():\n    return _hidden\n"
VIOLATION = ("star.py: f() references bare global 'missing' "
             "(not module-level, not builtin - missing call-time 'import bot' / bot. prefix?)")


def _write(root: Path, name: str, text: str) -> Path:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _run(root):
    lines = []
    rc = run(root, flat_modules(root), layout="flat", hint=FLAT_HINT, out=lines.append)
    return rc, lines


# ---- a local star import is read, so the module is analysed ----

def test_bare_global_behind_a_local_star_import_is_a_violation(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    star = _write(tmp_path, "star.py", USES_MISSING)
    assert check_file(star) == [("f", "missing")]


def test_run_reports_the_violation_behind_a_local_star_import(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    _write(tmp_path, "star.py", USES_MISSING)
    rc, lines = _run(tmp_path)
    assert rc == 1
    assert lines == [VIOLATION, "check_proxy_discipline: 1 violation(s)"]


def test_main_fails_on_the_violation_behind_a_local_star_import(tmp_path, capsys):
    _write(tmp_path, "helper.py", HELPER)
    _write(tmp_path, "star.py", USES_MISSING)
    assert main(["--root", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert VIOLATION in out
    assert "skipped" not in out


def test_names_of_a_local_star_import_are_not_violations(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    _write(tmp_path, "star.py", USES_EXPORTS)
    rc, lines = _run(tmp_path)
    assert rc == 0
    assert lines == ["check_proxy_discipline: OK - 2 module(s) clean, 0 skipped"]


# ---- what the local module exports ----

def test_literal_dunder_all_limits_what_a_local_star_import_brings(tmp_path):
    _write(tmp_path, "helper.py", '__all__ = ["join"]\n' + HELPER)
    star = _write(tmp_path, "star.py", USES_EXPORTS)
    assert sorted(check_file(star)) == [("f", "VALUE"), ("f", "os")]


def test_underscore_names_do_not_cross_a_local_star_import(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    star = _write(tmp_path, "star.py", USES_HIDDEN)
    assert check_file(star) == [("f", "_hidden")]


def test_a_literal_dunder_all_exports_an_underscore_name_too(tmp_path):
    _write(tmp_path, "helper.py", '__all__ = ("_hidden",)\n' + HELPER)
    star = _write(tmp_path, "star.py", USES_HIDDEN)
    assert check_file(star) == []


def test_a_dynamic_dunder_all_falls_back_to_the_public_names(tmp_path):
    # an __all__ that is built at run time cannot be read; every public name is
    # taken as exported, so nothing is flagged that may well be there
    _write(tmp_path, "helper.py", '__all__ = ["join"]\n__all__ += ["VALUE"]\n' + HELPER)
    star = _write(tmp_path, "star.py", USES_EXPORTS)
    assert check_file(star) == []


def test_star_imports_are_followed_through_the_local_module(tmp_path):
    _write(tmp_path, "base.py", "DEPTH = 2\n")
    _write(tmp_path, "helper.py", "from base import *\n\nVALUE = 1\n")
    star = _write(tmp_path, "star.py", "from helper import *\n\n\ndef f():\n    return DEPTH + VALUE\n")
    assert check_file(star) == []
    star = _write(tmp_path, "star.py", "from helper import *\n\n\ndef f():\n    return DEPTH + missing\n")
    assert check_file(star) == [("f", "missing")]


def test_a_star_import_cycle_between_local_modules_terminates(tmp_path):
    _write(tmp_path, "helper.py", "from star import *\n\nVALUE = 1\n")
    star = _write(tmp_path, "star.py",
                  "from helper import *\n\nOWN = 2\n\n\ndef f():\n    return VALUE + OWN + missing\n")
    assert check_file(star) == [("f", "missing")]


def test_relative_star_import_of_a_sibling_is_read_in_a_package(tmp_path):
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/_render_core.py", "def esc(s):\n    return s\n")
    view = _write(tmp_path, "pkg/views.py", "from ._render_core import *\n\n\ndef draw():\n    return esc('x')\n")
    assert check_file(view, skip_star_imports=False) == []
    assert check_file(view) == []


# ---- a star import that cannot be read still skips the module ----

def test_a_library_star_import_still_skips_the_module(tmp_path):
    _write(tmp_path, "clean.py", "LIMIT = 1\n")
    star = _write(tmp_path, "star.py", "from os.path import *\n\n\ndef f():\n    return join('a', 'b')\n")
    assert check_file(star) is None
    assert check_file(star, skip_star_imports=False) == [("f", "join")]
    rc, lines = _run(tmp_path)
    assert rc == 0
    assert lines == ["check_proxy_discipline: star.py has a star import - skipped",
                     "check_proxy_discipline: OK - 1 module(s) clean, 1 skipped"]


def test_one_unreadable_star_import_still_skips_the_module(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    star = _write(tmp_path, "star.py",
                  "from helper import *\nfrom os.path import *\n\n\ndef f():\n    return join(VALUE, missing)\n")
    assert check_file(star) is None
    assert check_file(star, skip_star_imports=False) == [("f", "missing")]


def test_a_dotted_or_missing_local_module_is_not_read(tmp_path):
    _write(tmp_path, "helper.py", HELPER)
    star = _write(tmp_path, "star.py", "from pkg.helper import *\n\n\ndef f():\n    return VALUE\n")
    assert check_file(star) is None
    star = _write(tmp_path, "star.py", "from nothere import *\n\n\ndef f():\n    return VALUE\n")
    assert check_file(star) is None
