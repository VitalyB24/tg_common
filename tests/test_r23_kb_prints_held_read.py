"""Tests for reading the keyboard fingerprints while another process holds the
file.

On Windows a file that was just rewritten - the deploy scripts edit the
fingerprints while the bot is stopped - may be held for a few milliseconds by
an antivirus scan or the search indexer, and opening it then fails with
PermissionError. `kb_refresh.load_kb_prints` retries such a read the way
`jsonstore.load_json` does: the first attempt and up to five more after pauses
of 20, 40, 80, 160 and 320 ms, on Windows only and for PermissionError only.
A file that stays held, or is unreadable for another reason, still means "push
the keyboard to everyone", with a warning, as before.

The refusals are scripted through monkeypatch and the pauses are recorded, not
slept, so nothing here depends on timing or on the platform the suite runs on."""
import builtins
import io
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_util
from tg_common.kb_refresh import kb_fingerprint, load_kb_prints, refresh_reply_keyboards

PAUSES = [0.02, 0.04, 0.08, 0.16, 0.32]
ATTEMPTS = len(PAUSES) + 1
CHATS = [100000001, 100000002, 100000003]
KB = {"keyboard": [[{"text": "Menu"}]]}


class _Log:
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("debug", "info", "warning", "error", "exception"):
            return lambda msg, *a, **k: self.records.append((level, (msg % a) if a else msg))
        raise AttributeError(level)

    def warnings(self):
        return [m for lvl, m in self.records if lvl == "warning"]


def _held(path) -> PermissionError:
    """What Windows raises while another process holds the file."""
    return PermissionError(13, "The process cannot access the file because it is being used "
                               "by another process", str(path))


def _refuse_read(monkeypatch, target, times, error=None) -> list:
    """Opening `target` for reading fails `times` times, then works; returns the list of attempts."""
    real = builtins.open
    attempts: list = []

    def opener(file, mode="r", *a, **kw):
        if ("r" in mode and "+" not in mode and isinstance(file, (str, os.PathLike))
                and os.path.abspath(file) == os.path.abspath(target)):
            attempts.append(1)
            if len(attempts) <= times:
                raise error if error is not None else _held(file)
        return real(file, mode, *a, **kw)

    monkeypatch.setattr(builtins, "open", opener)
    monkeypatch.setattr(io, "open", opener)
    return attempts


def _raw(path) -> str:
    """The file as it lies on disk, read past the scripted refusals."""
    fd = os.open(str(path), os.O_RDONLY)
    try:
        return os.read(fd, 1 << 20).decode("utf-8")
    finally:
        os.close(fd)


@pytest.fixture
def sleeps(monkeypatch):
    """The pauses the code takes, recorded instead of slept."""
    taken: list[float] = []
    monkeypatch.setattr(tg_util.time, "sleep", taken.append)
    return taken


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(tg_util, "_WINDOWS", True)


@pytest.fixture
def not_windows(monkeypatch):
    monkeypatch.setattr(tg_util, "_WINDOWS", False)


def _prints(tmp_path):
    """A fingerprints file that matches the keyboard of every chat."""
    path = tmp_path / "kb_fingerprints.json"
    stored = {str(c): kb_fingerprint(KB) for c in CHATS}
    path.write_text(json.dumps(stored), encoding="utf-8")
    return path, stored


def _refresh(path):
    log, pushed = _Log(), []
    n = refresh_reply_keyboards(chat_ids=CHATS, build=lambda cid: (KB, "menu"),
                                send=lambda cid, text, kb: pushed.append(cid) or {"ok": True},
                                prints_path=path, log=log)
    return n, pushed, log


# ---- the retry -----------------------------------------------------------------------

@pytest.mark.parametrize("refusals", [1, 2, 3, 4, 5])
def test_a_read_refused_for_a_moment_gets_through(tmp_path, monkeypatch, sleeps, windows, refusals):
    path, stored = _prints(tmp_path)
    attempts = _refuse_read(monkeypatch, path, refusals)
    log = _Log()
    assert load_kb_prints(path, log=log) == stored
    assert len(attempts) == refusals + 1 and sleeps == PAUSES[:refusals]
    assert log.records == []


def test_one_held_read_on_start_sends_the_keyboard_to_nobody(tmp_path, monkeypatch, sleeps, windows):
    path, stored = _prints(tmp_path)
    _refuse_read(monkeypatch, path, 1)
    n, pushed, log = _refresh(path)
    assert (n, pushed) == (0, []) and log.warnings() == []
    assert json.loads(_raw(path)) == stored


def test_a_file_that_stays_held_is_given_up_after_the_last_pause(tmp_path, monkeypatch, sleeps, windows):
    path, _ = _prints(tmp_path)
    attempts = _refuse_read(monkeypatch, path, ATTEMPTS)
    log = _Log()
    assert load_kb_prints(path, log=log) == {}
    assert len(attempts) == ATTEMPTS and sleeps == PAUSES
    assert len(log.warnings()) == 1 and "keyboard goes to everyone" in log.warnings()[0]


# ---- what stays as it was --------------------------------------------------------------

def test_a_file_that_stays_held_still_sends_the_keyboard_to_everyone(tmp_path, monkeypatch, sleeps, windows):
    path, stored = _prints(tmp_path)
    _refuse_read(monkeypatch, path, 99)
    n, pushed, log = _refresh(path)
    assert (n, pushed) == (len(CHATS), CHATS) and len(log.warnings()) == 1
    assert json.loads(_raw(path)) == stored                 # and the fingerprints are written anew


def test_off_windows_a_refused_read_is_not_retried(tmp_path, monkeypatch, sleeps, not_windows):
    path, _ = _prints(tmp_path)
    attempts = _refuse_read(monkeypatch, path, 1)
    log = _Log()
    assert load_kb_prints(path, log=log) == {}
    assert len(attempts) == 1 and sleeps == [] and len(log.warnings()) == 1


def test_an_error_other_than_a_held_file_is_not_retried(tmp_path, monkeypatch, sleeps, windows):
    path, _ = _prints(tmp_path)
    attempts = _refuse_read(monkeypatch, path, 1, error=OSError(5, "Input/output error"))
    log = _Log()
    assert load_kb_prints(path, log=log) == {}
    assert len(attempts) == 1 and sleeps == [] and len(log.warnings()) == 1


def test_a_corrupt_file_is_read_once(tmp_path, monkeypatch, sleeps, windows):
    path = tmp_path / "kb_fingerprints.json"
    path.write_text("{not json", encoding="utf-8")
    attempts = _refuse_read(monkeypatch, path, 0)
    log = _Log()
    assert load_kb_prints(path, log=log) == {}
    assert len(attempts) == 1 and sleeps == [] and len(log.warnings()) == 1


def test_a_missing_file_is_silent_and_costs_no_pause(tmp_path, sleeps, windows):
    log = _Log()
    assert load_kb_prints(tmp_path / "absent.json", log=log) == {}
    assert sleeps == [] and log.records == []
