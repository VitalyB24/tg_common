"""Tests for pruning old runs in tg_common.tools.local_ci next to a run that is still going: the
name a run reserves when it starts keeps its folders, a name left behind long ago by a run that was
killed does not, and a folder that is no reservation protects nothing."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci

DAY = 86400


def _run(root: Path, name: str, tokens: list[str]) -> Path:
    """The folder of a run that kept the working folders of its legs."""
    folder = root / "runs" / name
    folder.mkdir(parents=True)
    (folder / local_ci.RUN_MARKER).write_text(json.dumps(tokens), encoding="utf-8")
    for token in tokens:
        for letter in "whtv":
            (root / letter / token).mkdir(parents=True)
    return folder


def _left(root: Path, tokens: list[str]) -> list[bool]:
    return [(root / letter / token).is_dir() for token in tokens for letter in "whtv"]


def _seven_runs(root: Path) -> tuple[Path, list[str], Path, list[Path], str]:
    """Seven runs, the oldest two beyond what prune keeps. The oldest one took its name the way a
    starting run does; the name is returned too, still reserved."""
    second = _run(root, "20261214-100001-1", ["ab10"])
    newer = [_run(root, f"20261214-10000{number}-1", [f"ab{number}0"]) for number in range(2, 7)]
    name = local_ci.run_token(root)  # never a name whose folders exist, so none of the above
    legs = [name + local_ci._base36(number) for number in range(2)]
    first = _run(root, "20261214-100000-1", legs)
    return first, legs, second, newer, name


@pytest.mark.parametrize("age", [0, 2 * DAY], ids=["just-started", "two-days-in"])
def test_prune_leaves_the_folders_of_a_run_that_still_holds_its_name(tmp_path, age):
    first, legs, second, newer, name = _seven_runs(tmp_path)
    started = time.time() - age
    os.utime(tmp_path / "h" / (name + "-"), (started, started))
    local_ci.prune(tmp_path, local_ci.KEEP_RUNS, newer[-1])
    assert first.is_dir() and _left(tmp_path, legs) == [True] * 8
    assert not second.exists() and _left(tmp_path, ["ab10"]) == [False] * 4  # a finished run of that age goes
    assert all(folder.is_dir() for folder in newer)


def test_a_name_left_behind_long_ago_by_a_killed_run_protects_nothing(tmp_path):
    first, legs, second, newer, name = _seven_runs(tmp_path)
    long_ago = time.time() - 400 * DAY
    os.utime(tmp_path / "h" / (name + "-"), (long_ago, long_ago))
    local_ci.prune(tmp_path, local_ci.KEEP_RUNS, newer[-1])
    assert not first.exists() and _left(tmp_path, legs) == [False] * 8
    assert not second.exists() and all(folder.is_dir() for folder in newer)


def test_a_run_that_gave_its_name_back_is_pruned_as_before(tmp_path):
    first, legs, second, newer, name = _seven_runs(tmp_path)
    local_ci.remove_tree(tmp_path / "h" / (name + "-"))  # what the end of a run does
    (tmp_path / "h" / "-").mkdir()  # not a name any run reserves
    (tmp_path / "h" / (name + "x")).mkdir()  # a leg's home folder, not a reservation
    local_ci.prune(tmp_path, local_ci.KEEP_RUNS, newer[-1])
    assert not first.exists() and _left(tmp_path, legs) == [False] * 8
    assert not second.exists() and all(folder.is_dir() for folder in newer)
