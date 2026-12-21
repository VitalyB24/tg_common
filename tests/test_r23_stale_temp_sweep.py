"""remove_stale_temp_files of tg_util: the sweep of the temp files an atomic
writer left behind when its process was stopped between the write and the
replace. It removes only regular files of the named folder whose name is
exactly a writer's temp name - `.<target name>.tmp.<pid>.<8 hex digits>` - and
whose modification time is more than an hour old (or `max_age` seconds),
reports the count in one log line, warns about a file it could not remove and
never raises. File times are set with os.utime; nothing here sleeps."""
import logging
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_util
from tg_common.tg_util import atomic_write_json, atomic_write_text

LOG = logging.getLogger("stale-temp-sweep-test")
HOUR = 3600.0


def _sweep(folder, **kw):
    return tg_util.remove_stale_temp_files(folder, LOG, **kw)


def _put(folder, name: str, *, age: float):
    """A file `name` in `folder`, last modified `age` seconds ago."""
    path = folder / name
    path.write_text("{}", encoding="utf-8")
    stamp = time.time() - age
    os.utime(path, (stamp, stamp))
    return path


def _names(folder) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


class _Stopped(BaseException):
    """Stands for the stop of the process: not an Exception, so the writer's own clean-up does not run."""


@pytest.mark.parametrize("write", [
    lambda path: atomic_write_json(path, {"a": 2}),
    lambda path: atomic_write_text(path, "new text"),
], ids=["json", "text"])
def test_the_leftover_of_a_writer_stopped_before_the_replace_is_removed_once_stale(tmp_path, monkeypatch, write):
    target = tmp_path / "state.json"
    target.write_text("old", encoding="utf-8")

    def stop(src, dst, *a, **kw):
        raise _Stopped

    with monkeypatch.context() as m:
        m.setattr(tg_util.os, "replace", stop)
        with pytest.raises(_Stopped):
            write(str(target))
    leftover, = (p for p in tmp_path.iterdir() if p.name != "state.json")
    assert _sweep(tmp_path) == 0                             # just written: not stale yet
    assert leftover.exists()
    stamp = time.time() - 2 * HOUR
    os.utime(leftover, (stamp, stamp))
    assert _sweep(tmp_path) == 1
    assert _names(tmp_path) == ["state.json"]
    assert target.read_text(encoding="utf-8") == "old"


def test_stale_temp_files_are_removed_and_counted_in_one_log_line(tmp_path, caplog):
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=2 * HOUR)
    _put(tmp_path, ".notes.txt.tmp.17.ffffffff", age=30 * HOUR)
    _put(tmp_path, "state.json", age=2 * HOUR)
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert _sweep(tmp_path) == 2
    assert _names(tmp_path) == ["state.json"]
    record, = caplog.records
    assert record.name == LOG.name and record.levelno == logging.INFO
    assert "2" in record.getMessage() and str(tmp_path) in record.getMessage()


def test_a_temp_file_younger_than_an_hour_stays_and_nothing_is_logged(tmp_path, caplog):
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=HOUR / 2)
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert _sweep(tmp_path) == 0
    assert _names(tmp_path) == [".state.json.tmp.4242.0123abcd"]
    assert caplog.records == []


def test_the_age_is_a_keyword_the_caller_may_set(tmp_path):
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=120)
    _put(tmp_path, ".state.json.tmp.4242.89abcdef", age=10)
    assert _sweep(tmp_path) == 0
    assert _sweep(tmp_path, max_age=60) == 1
    assert _names(tmp_path) == [".state.json.tmp.4242.89abcdef"]
    with pytest.raises(TypeError):
        tg_util.remove_stale_temp_files(tmp_path, LOG, 60)   # the age is not positional


@pytest.mark.parametrize("name", [
    "state.json.tmp.4242.0123abcd",
    ".state.json.bak.4242.0123abcd",
    ".state.json.tmp.4242.0123abc",
    ".state.json.tmp.4242.0123abcde",
    ".state.json.tmp.4242.0123abcg",
    ".state.json.tmp.4242.0123ABCD",
    ".state.json.tmp.self.0123abcd",
    ".state.json.tmp.4242.0123abcd.bak",
    ".state.json.tmp.0123abcd",
    "..tmp.4242.0123abcd",
    ".state.json",
    "state.json",
], ids=["no_leading_dot", "other_suffix", "seven_digits", "nine_digits", "not_hex", "capital_hex", "pid_not_a_number",
        "longer_name", "no_pid", "no_target_name", "dot_file", "the_target"])
def test_a_file_whose_name_only_resembles_a_temp_name_stays(tmp_path, caplog, name):
    _put(tmp_path, name, age=2 * HOUR)
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert _sweep(tmp_path) == 0
    assert _names(tmp_path) == [name]
    assert caplog.records == []


def test_a_folder_named_like_a_temp_file_stays(tmp_path, caplog):
    folder = tmp_path / ".state.json.tmp.4242.0123abcd"
    folder.mkdir()
    (folder / "kept.txt").write_text("kept", encoding="utf-8")
    stamp = time.time() - 2 * HOUR
    os.utime(folder, (stamp, stamp))
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert _sweep(tmp_path) == 0
    assert (folder / "kept.txt").read_text(encoding="utf-8") == "kept"
    assert caplog.records == []


def test_a_temp_file_of_a_subfolder_stays(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    inner = _put(sub, ".state.json.tmp.4242.0123abcd", age=2 * HOUR)
    assert _sweep(tmp_path) == 0
    assert inner.exists()
    assert _sweep(sub) == 1                                  # the folder that was named is swept
    assert not inner.exists()


def test_a_file_that_cannot_be_removed_is_warned_about_and_the_others_are_removed(tmp_path, monkeypatch, caplog):
    held = ".b.json.tmp.4242.0123abcd"
    for name in (".a.json.tmp.4242.0123abcd", held, ".c.json.tmp.4242.0123abcd"):
        _put(tmp_path, name, age=2 * HOUR)
    real = os.remove

    def remove(path, *a, **kw):
        if os.path.basename(os.fspath(path)) == held:
            raise PermissionError(13, "the file is held", os.fspath(path))
        return real(path, *a, **kw)

    with caplog.at_level(logging.DEBUG, logger=LOG.name), monkeypatch.context() as m:
        m.setattr(tg_util.os, "remove", remove)
        assert _sweep(tmp_path) == 2
    assert _names(tmp_path) == [held]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and held in warnings[0].getMessage()
    counted, = (r for r in caplog.records if r.levelno == logging.INFO)
    assert "2" in counted.getMessage()


def test_a_missing_folder_is_swept_as_an_empty_one(tmp_path, caplog):
    with caplog.at_level(logging.DEBUG, logger=LOG.name):
        assert _sweep(tmp_path / "not-created-yet") == 0
    assert caplog.records == []


def test_a_folder_that_cannot_be_listed_gives_a_warning_not_an_error(tmp_path, monkeypatch, caplog):
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=2 * HOUR)

    def refuse(path):
        raise PermissionError(13, "access denied", os.fspath(path))

    with caplog.at_level(logging.DEBUG, logger=LOG.name), monkeypatch.context() as m:
        m.setattr(tg_util.os, "scandir", refuse)
        assert _sweep(tmp_path) == 0
    record, = caplog.records
    assert record.levelno == logging.WARNING and str(tmp_path) in record.getMessage()
    assert _names(tmp_path) == [".state.json.tmp.4242.0123abcd"]


def test_the_folder_may_be_given_as_text_or_as_a_path(tmp_path):
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=2 * HOUR)
    assert _sweep(str(tmp_path)) == 1
    _put(tmp_path, ".state.json.tmp.4242.0123abcd", age=2 * HOUR)
    assert _sweep(tmp_path) == 1
    assert _names(tmp_path) == []
