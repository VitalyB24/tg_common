"""Tests for the log level of a run of `{"ok": false}` bodies in tg_common.polling.run_long_poll.

With `escalate_after=N` the line of the Nth failure in a row is an ERROR, not a
WARNING - for a refusal that arrives as a body (401, 409, a JSON 5xx) just as
for a fetch that raised: both kinds count towards the one threshold, and a
clean poll starts the count again. The backoff and the floor of a 409 do not
depend on the level, and without a threshold every line stays a WARNING."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import polling

NOT_OK = {"ok": False, "error_code": 401, "description": "Unauthorized"}
CONFLICT = {"ok": False, "error_code": 409,
            "description": "Conflict: terminated by other getUpdates request"}
CLEAN = {"ok": True, "result": []}


class _Log:
    """Records (level, formatted message) of every call."""
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("info", "warning", "error", "exception"):
            return lambda msg, *a, **k: self.records.append((level, (msg % a) if a else msg))
        raise AttributeError(level)

    def levels(self):
        return [level for level, _ in self.records]


def _poll(monkeypatch, script, **kw):
    """Run the loop over ``script`` - a reply or an exception per poll - and stop
    it when the script ends. Returns the log and the pauses the loop asked for."""
    pauses = []
    monkeypatch.setattr(polling.time, "sleep", pauses.append)
    log = _Log()
    steps = iter(script)

    def fetch(offset):
        try:
            step = next(steps)
        except StopIteration:
            raise KeyboardInterrupt from None
        if isinstance(step, BaseException):
            raise step
        return step

    with pytest.raises(KeyboardInterrupt):
        polling.run_long_poll(fetch, lambda u: None, log=log, **kw)
    return log, pauses


def test_a_run_of_not_ok_bodies_becomes_an_error_at_the_threshold(monkeypatch):
    log, _pauses = _poll(monkeypatch, [NOT_OK] * 4, escalate_after=2)
    assert log.levels() == ["warning", "error", "error", "error"]
    assert log.records[1][1] == f"getUpdates not ok (2 in a row), backing off 6s: {NOT_OK!r}"


def test_failed_fetches_and_not_ok_bodies_count_towards_one_threshold(monkeypatch):
    log, _pauses = _poll(monkeypatch, [OSError("down"), NOT_OK, NOT_OK], escalate_after=2)
    assert log.levels() == ["warning", "error", "error"]


def test_a_clean_poll_brings_the_line_back_to_a_warning(monkeypatch):
    log, _pauses = _poll(monkeypatch, [NOT_OK, NOT_OK, CLEAN, NOT_OK], escalate_after=2)
    assert log.levels() == ["warning", "error", "warning"]


def test_an_escalated_conflict_still_honours_its_floor(monkeypatch):
    log, pauses = _poll(monkeypatch, [CONFLICT] * 3, escalate_after=2, conflict_floor=20)
    assert log.levels() == ["warning", "error", "error"]
    assert pauses == [20, 20, 20]


def test_not_ok_bodies_stay_warnings_without_a_threshold(monkeypatch):
    log, pauses = _poll(monkeypatch, [NOT_OK] * 4)
    assert log.levels() == ["warning"] * 4
    assert pauses == [3, 6, 12, 24]


def test_the_backoff_of_not_ok_bodies_does_not_depend_on_the_threshold(monkeypatch):
    _log, pauses = _poll(monkeypatch, [NOT_OK] * 4, escalate_after=2)
    assert pauses == [3, 6, 12, 24]
