"""Tests for tg_common.polling: the offset/backoff helpers, the startup drain
and the long-poll loop (driven by scripted fetches that end with SystemExit)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import polling
from tg_common.polling import (backoff_delay, drain_backlog, get_updates, next_offset,
                               run_long_poll)


class _Log:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, a):
        self.records.append((level, msg % a if a else msg))

    def info(self, msg, *a, **k):
        self._add("info", msg, a)

    def warning(self, msg, *a, **k):
        self._add("warning", msg, a)

    def error(self, msg, *a, **k):
        self._add("error", msg, a)

    def exception(self, msg, *a, **k):
        self._add("exception", msg, a)

    def levels(self):
        return [r[0] for r in self.records]


@pytest.fixture
def sleeps(monkeypatch):
    calls = []
    monkeypatch.setattr(polling.time, "sleep", lambda s: calls.append(s))
    return calls


# ---- helpers --------------------------------------------------------------

def test_next_offset_advances_past_update():
    assert next_offset(None, {"update_id": 10}) == 11
    assert next_offset(5, {"update_id": 42}) == 43


def test_next_offset_keeps_offset_without_update_id():
    assert next_offset(7, {}) == 7
    assert next_offset(None, {"message": {}}) is None


def test_backoff_delay_ladder_and_cap():
    assert [backoff_delay(n) for n in range(1, 6)] == [3, 6, 12, 24, 30]
    assert backoff_delay(50) == 30
    assert [backoff_delay(n, base=5, cap=60) for n in (1, 2, 3, 4, 5)] == [5, 10, 20, 40, 60]


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise OSError(f"http {self.status_code}")

    def json(self):
        return self._payload


class _Session:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        return self.resp


def test_get_updates_drops_none_params_and_returns_json():
    s = _Session(_Resp({"ok": True, "result": []}))
    out = get_updates(s, "123456789:ZZEtoken", params={"timeout": 30, "offset": None}, http_timeout=40)
    assert out == {"ok": True, "result": []}
    url, params, timeout = s.calls[0]
    assert url.endswith("/bot123456789:ZZEtoken/getUpdates")
    assert params == {"timeout": 30}
    assert timeout == 40


def test_get_updates_check_status_raises_on_http_error():
    s = _Session(_Resp({"ok": False}, status=502))
    with pytest.raises(OSError):
        get_updates(s, "t", params={}, http_timeout=1, check_status=True)
    assert get_updates(s, "t", params={}, http_timeout=1) == {"ok": False}


# ---- drain ----------------------------------------------------------------

def test_drain_backlog_returns_next_offset_and_updates():
    log = _Log()
    updates = [{"update_id": 3}, {"update_id": 9}]
    assert drain_backlog(lambda: {"ok": True, "result": updates}, log=log) == (10, updates, True)
    assert log.records == []


def test_drain_backlog_nothing_pending():
    assert drain_backlog(lambda: {"ok": True, "result": []}, log=_Log()) == (None, [], True)


def test_drain_backlog_failure_is_logged_not_raised(sleeps):
    log = _Log()

    def boom():
        raise OSError("down")

    assert drain_backlog(boom, log=log, redact=lambda e: "R") == (None, [], False)
    assert log.records == [("warning", "startup drain failed: R")]
    assert sleeps == []


def _raising_redact(e):
    raise TypeError("expected string or bytes-like object")


def test_drain_backlog_raising_redactor_still_returns(sleeps):
    """The redactor runs inside the except block: if it raises, the failed drain
    must still come back as ok=False, logged by the error's type name only."""
    log = _Log()

    def boom():
        raise OSError("down /bot123:secret/getUpdates")

    assert drain_backlog(boom, log=log, redact=_raising_redact) == (None, [], False)
    assert log.records == [("warning", "startup drain failed: <OSError>")]


def test_drain_backlog_retries_with_attempt_numbers(sleeps):
    log = _Log()
    seen = []

    def flaky():
        seen.append(1)
        if len(seen) < 3:
            raise OSError("down")
        return {"ok": True, "result": [{"update_id": 1}]}

    assert drain_backlog(flaky, log=log, attempts=3, retry_sleep=2.5) == (2, [{"update_id": 1}], True)
    assert [r[1] for r in log.records] == ["startup drain attempt 1/3 failed: down",
                                           "startup drain attempt 2/3 failed: down"]
    assert sleeps == [2.5, 2.5]


# ---- long poll ------------------------------------------------------------

def _scripted(*responses):
    """A fetch that returns the scripted responses (an Exception instance is
    raised) and records the offsets it was called with; the loop is ended by
    a trailing SystemExit."""
    script = list(responses) + [SystemExit()]
    offsets = []

    def fetch(offset):
        offsets.append(offset)
        r = script.pop(0)
        if isinstance(r, BaseException):
            raise r
        return r
    fetch.offsets = offsets
    return fetch


def _run(fetch, dispatch=None, **kw):
    log = kw.pop("log", _Log())
    got = []
    with pytest.raises(SystemExit):
        run_long_poll(fetch, dispatch or got.append, log=log, **kw)
    return got, log


def test_run_long_poll_dispatches_and_advances_offset(sleeps):
    fetch = _scripted({"ok": True, "result": [{"update_id": 1}, {"update_id": 2}]},
                      {"ok": True, "result": []})
    got, log = _run(fetch, offset=0)
    assert [u["update_id"] for u in got] == [1, 2]
    assert fetch.offsets == [0, 3, 3]
    assert sleeps == [] and log.records == []


def test_run_long_poll_not_ok_backs_off_and_honours_conflict_floor(sleeps):
    fetch = _scripted({"ok": False, "error_code": 400}, {"ok": False, "error_code": 409},
                      {"ok": True, "result": []}, {"ok": False, "error_code": 500})
    got, log = _run(fetch, conflict_floor=15)
    assert sleeps == [3, 15, 3]          # 3, max(6, 15), then the ladder restarted
    assert log.levels() == ["warning", "warning", "warning"]


def test_run_long_poll_network_error_warns_then_escalates(sleeps):
    fetch = _scripted(OSError("a"), OSError("b"), OSError("c"))
    got, log = _run(fetch, escalate_after=3, redact=lambda e: f"<{e}>")
    assert sleeps == [3, 6, 12]
    assert log.levels() == ["warning", "warning", "error"]
    assert log.records[0][1] == "getUpdates failed (1 in a row), backing off 3s: <a>"


def test_run_long_poll_unexpected_error_logs_traceback(sleeps):
    fetch = _scripted(RuntimeError("weird"))
    got, log = _run(fetch, network_errors=(OSError,))
    assert log.levels() == ["exception"]
    assert sleeps == [3]


def test_run_long_poll_no_backoff_errors_just_repoll(sleeps):
    fetch = _scripted(TimeoutError("read"), {"ok": True, "result": [{"update_id": 5}]})
    got, log = _run(fetch, no_backoff_errors=(TimeoutError,))
    assert [u["update_id"] for u in got] == [5]
    assert sleeps == [] and log.levels() == ["info"]


def test_run_long_poll_raising_redactor_keeps_polling(sleeps):
    """A redactor that raises must not turn a read timeout or a network error
    into an exception that leaves the loop: the line falls back to the error's
    type name (never its text, which may carry the token URL) and polling goes on."""
    fetch = _scripted(TimeoutError("read"), OSError("down /bot123:secret/getUpdates"),
                      OSError("again"), {"ok": True, "result": [{"update_id": 5}]})
    got, log = _run(fetch, no_backoff_errors=(TimeoutError,), escalate_after=2,
                    redact=_raising_redact)
    assert [u["update_id"] for u in got] == [5]
    assert log.records == [
        ("info", "getUpdates read timeout, reconnecting: <TimeoutError>"),
        ("warning", "getUpdates failed (1 in a row), backing off 3s: <OSError>"),
        ("error", "getUpdates failed (2 in a row), backing off 6s: <OSError>"),
    ]


def test_run_long_poll_on_batch_veto_skips_dispatch_but_advances(sleeps):
    fetch = _scripted({"ok": True, "result": [{"update_id": 7}]},
                      {"ok": True, "result": [{"update_id": 8}]})
    seen = []
    got, log = _run(fetch, on_batch=lambda b: seen.append(len(b)) or (len(seen) > 1))
    assert seen == [1, 1]
    assert [u["update_id"] for u in got] == [8]
    assert fetch.offsets == [None, 8, 9]


def test_run_long_poll_after_poll_runs_per_ok_poll_and_survives_errors(sleeps):
    fetch = _scripted({"ok": True, "result": []}, {"ok": False}, {"ok": True, "result": []})
    ticks = []

    def hook():
        ticks.append(1)
        if len(ticks) == 1:
            raise RuntimeError("hook")

    got, log = _run(fetch, after_poll=hook)
    assert len(ticks) == 2
    assert log.levels() == ["exception", "warning"]


def test_run_long_poll_dispatch_error_isolated(sleeps):
    fetch = _scripted({"ok": True, "result": [{"update_id": 1}, {"update_id": 2}]})
    got = []

    def dispatch(u):
        if u["update_id"] == 1:
            raise ValueError("bad update")
        got.append(u)

    _, log = _run(fetch, dispatch)
    assert [u["update_id"] for u in got] == [2]
    assert log.records == [("exception", "dispatch failed for update_id=1")]


def test_run_long_poll_dispatch_system_exit_propagates(sleeps):
    fetch = _scripted({"ok": True, "result": [{"update_id": 1}]})

    def dispatch(u):
        raise SystemExit()

    with pytest.raises(SystemExit):
        run_long_poll(fetch, dispatch, log=_Log())
    assert fetch.offsets == [None]
