"""The name of the temp file the atomic writers of tg_util work through:
`.<target name>.tmp.<pid>.<8 hex digits>`, in the folder of the target. The
`.*.tmp.*` line of the bots' .gitignore and every "no temp file is left" check
of the suite hang on that name: under another name those checks see nothing."""
import fnmatch
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_util
from tg_common.tg_util import atomic_write_json, atomic_write_text


@pytest.fixture
def replaced(monkeypatch):
    """Every os.replace the writers make, as (source, target): recorded, then carried out."""
    seen: list[tuple[str, str]] = []
    real = os.replace

    def replace(src, dst, *a, **kw):
        seen.append((os.fspath(src), os.fspath(dst)))
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(tg_util.os, "replace", replace)
    return seen


@pytest.mark.parametrize("write", [
    lambda path: atomic_write_json(path, {"a": 1}),
    lambda path: atomic_write_text(path, "text"),
], ids=["json", "text"])
def test_the_temp_file_is_a_dot_file_named_after_the_target_in_its_folder(tmp_path, replaced, write):
    target = str(tmp_path / "state.json")
    write(target)
    (source, goal), = replaced
    assert goal == target
    assert os.path.samefile(os.path.dirname(source), tmp_path)
    name = os.path.basename(source)
    assert re.fullmatch(r"\.state\.json\.tmp\.%d\.[0-9a-f]{8}" % os.getpid(), name), name
    assert fnmatch.fnmatchcase(name, ".*.tmp.*")             # the line of the bots' .gitignore
    assert ".tmp." in name                                   # what the leftover checks of the suite look for
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_two_writes_of_one_target_go_through_two_temp_files(tmp_path, replaced):
    target = str(tmp_path / "state.json")
    atomic_write_json(target, {"a": 1})
    atomic_write_json(target, {"a": 2})
    first, second = (os.path.basename(source) for source, _ in replaced)
    assert first != second
    assert first.rsplit(".", 1)[0] == second.rsplit(".", 1)[0] == f".state.json.tmp.{os.getpid()}"


def test_a_bare_file_name_gets_its_temp_file_in_the_current_folder(tmp_path, replaced, monkeypatch):
    monkeypatch.chdir(tmp_path)
    atomic_write_text("notes.txt", "text")
    (source, goal), = replaced
    assert goal == "notes.txt"
    assert os.path.samefile(os.path.dirname(source), tmp_path)
    assert re.fullmatch(r"\.notes\.txt\.tmp\.\d+\.[0-9a-f]{8}", os.path.basename(source))
