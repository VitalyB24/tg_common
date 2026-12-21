"""Tests for the order of the steps of the atomic writers of `tg_util`: the temp
file is flushed and synced to disk before it replaces the target, so a power
loss right after the replace cannot leave a target whose data never reached
the disk. Only the order of the calls - and that the data was already in the
file when it was synced - can be pinned here."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_util
from tg_common.tg_util import atomic_write_json, atomic_write_text


@pytest.fixture
def steps(monkeypatch):
    """The writer's fsync and replace calls in order: ("fsync", bytes in the
    synced file at that moment) and ("replace", name of the target)."""
    seen: list[tuple] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd):
        seen.append(("fsync", os.fstat(fd).st_size))
        return real_fsync(fd)

    def replace(src, dst, *a, **kw):
        seen.append(("replace", os.path.basename(dst)))
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(tg_util.os, "fsync", fsync)
    monkeypatch.setattr(tg_util.os, "replace", replace)
    return seen


def test_json_is_flushed_and_synced_before_it_replaces_the_target(tmp_path, steps):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    atomic_write_json(str(target), {"a": 1}, indent=None)
    assert steps == [("fsync", len('{"a": 1}')), ("replace", "state.json")]
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}


def test_text_is_flushed_and_synced_before_it_replaces_the_target(tmp_path, steps):
    target = tmp_path / "note.txt"
    atomic_write_text(str(target), "abc")
    assert steps == [("fsync", 3), ("replace", "note.txt")]
    assert target.read_text(encoding="utf-8") == "abc"
