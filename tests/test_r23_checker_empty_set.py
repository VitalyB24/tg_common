"""Tests for tg_common.tools.check_proxy_discipline: a run that found no module checked nothing,
and that is a failure with its own line and exit code in either layout - a wrong folder or pattern
list must not read as a clean run."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools.check_proxy_discipline import (FLAT_HINT, PACKAGE_HINT, PATTERNS, flat_modules, main,
                                                    package_modules, run)

NOTHING_TO_CHECK = ("check_proxy_discipline: no controller modules found - nothing was checked "
                    "(a wrong package folder or pattern list?)")
NO_MODULES = ("check_proxy_discipline: no modules found - nothing was checked "
              "(a wrong folder, or no module besides bot.py?)")


def _package(root):
    """A package with one plain module: it matches no pattern and holds no proxy marker."""
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "util.py").write_text("def plain():\n    return 1\n", encoding="utf-8")


@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
def test_a_package_run_with_no_module_to_check_fails_with_its_own_line_and_code(tmp_path, strict):
    _package(tmp_path)
    files = package_modules(tmp_path, "pkg", PATTERNS)
    lines = []
    code = run(tmp_path, files, layout="package", hint=PACKAGE_HINT, out=lines.append, strict=strict)
    assert files == []
    assert (code, lines) == (2, [NOTHING_TO_CHECK])


@pytest.mark.parametrize("args", [
    ["--package", "nothere"],
    ["--package", "pkg"],
    ["--package", "pkg", "--pattern", "jobs_*.py", "--pattern", "handlers.py"],
], ids=["no-such-package", "no-controller-in-the-package", "patterns-match-nothing"])
def test_the_command_line_does_not_pass_a_package_with_nothing_to_check(tmp_path, capsys, args):
    _package(tmp_path)
    assert main(["--root", str(tmp_path), "--layout", "package", *args]) == 2
    assert capsys.readouterr().out.strip() == NOTHING_TO_CHECK


def test_a_package_with_one_controller_module_is_checked_and_passes(tmp_path, capsys):
    _package(tmp_path)
    (tmp_path / "pkg" / "handlers.py").write_text("def handle(update):\n    return update\n", encoding="utf-8")
    assert main(["--root", str(tmp_path), "--layout", "package", "--package", "pkg"]) == 0
    assert capsys.readouterr().out.strip() == "check_proxy_discipline: OK - 1 module(s) clean"


# ---- the flat layout ----

def _flat(root, *names):
    """A bot folder with these files; each holds one plain function."""
    for name in names:
        (root / name).write_text("def plain():\n    return 1\n", encoding="utf-8")


@pytest.mark.parametrize("strict", [False, True], ids=["plain", "strict"])
def test_a_flat_run_with_no_module_to_check_fails_with_its_own_line_and_code(tmp_path, strict):
    _flat(tmp_path, "bot.py", "conftest.py", "test_bot.py", "make-keyboard.py")
    files = flat_modules(tmp_path)
    lines = []
    code = run(tmp_path, files, layout="flat", hint=FLAT_HINT, out=lines.append, strict=strict)
    assert files == []
    assert (code, lines) == (2, [NO_MODULES])


@pytest.mark.parametrize("names, args", [
    ((), []),
    (("bot.py", "conftest.py"), []),
    (("bot.py", "handlers.py"), ["--skip", "handlers.py"]),
    (("bot.py", "gen_views.py"), ["--skip-prefix", "gen_"]),
], ids=["empty-folder", "only-the-skipped-names", "the-one-module-skipped-by-name",
        "the-one-module-skipped-by-prefix"])
def test_the_command_line_does_not_pass_a_flat_folder_with_nothing_to_check(tmp_path, capsys, names, args):
    _flat(tmp_path, *names)
    assert main(["--root", str(tmp_path), *args]) == 2
    assert capsys.readouterr().out.strip() == NO_MODULES


def test_a_folder_that_does_not_exist_is_not_a_clean_flat_run(tmp_path, capsys):
    assert main(["--root", str(tmp_path / "nothere")]) == 2
    assert capsys.readouterr().out.strip() == NO_MODULES


def test_a_flat_folder_with_one_module_is_checked_and_passes(tmp_path, capsys):
    _flat(tmp_path, "bot.py", "handlers.py")
    assert main(["--root", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "check_proxy_discipline: OK - 1 module(s) clean, 0 skipped"
