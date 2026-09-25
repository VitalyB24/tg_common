"""Tests for tg_common.scheduler: the background tick loop and the throttle
stamp. No sleeps: the ticker tests hand the thread a stop event and wait on
events with a timeout, the throttle tests drive a fake clock."""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.scheduler import Throttle, run_ticker

WAIT = 5.0   # an upper bound for a thread that should react at once


class _Log:
    def __init__(self):
        self.records = []

    def exception(self, msg, *a):
        self.records.append(msg % a if a else msg)


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---- run_ticker ----

def test_ticker_is_a_named_daemon_thread():
    stop = threading.Event()
    stop.set()
    t = run_ticker("clubs-scheduler", 60, lambda: None, log=_Log(), stop=stop)
    assert t.name == "clubs-scheduler"
    assert t.daemon is True
    t.join(WAIT)
    assert not t.is_alive()


def test_ticker_calls_fn_repeatedly_until_stopped():
    stop, third = threading.Event(), threading.Event()
    calls = []

    def fn():
        calls.append(1)
        if len(calls) == 3:
            third.set()

    t = run_ticker("t", 0, fn, log=_Log(), stop=stop)
    assert third.wait(WAIT)
    stop.set()
    t.join(WAIT)
    assert not t.is_alive()
    assert len(calls) >= 3


def test_ticker_logs_a_failing_tick_and_goes_on():
    stop, after = threading.Event(), threading.Event()
    log = _Log()
    calls = []

    def fn():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        after.set()

    t = run_ticker("digest", 0, fn, log=log, stop=stop)
    assert after.wait(WAIT)          # the second call happened: the loop survived
    stop.set()
    t.join(WAIT)
    assert log.records[0] == "digest tick failed"


def test_ticker_runs_nothing_when_stopped_beforehand():
    stop = threading.Event()
    stop.set()
    calls = []
    t = run_ticker("t", 0, lambda: calls.append(1), log=_Log(), stop=stop)
    t.join(WAIT)
    assert not t.is_alive()
    assert calls == []


def test_ticker_stop_interrupts_the_pause():
    stop, ran = threading.Event(), threading.Event()
    t = run_ticker("t", 3600, ran.set, log=_Log(), stop=stop)
    assert ran.wait(WAIT)
    stop.set()                       # an hour-long pause ends at once
    t.join(WAIT)
    assert not t.is_alive()


def test_ticker_without_a_stop_event_keeps_running():
    ran = threading.Event()
    t = run_ticker("t", 3600, ran.set, log=_Log())
    assert ran.wait(WAIT)
    assert t.is_alive() and t.daemon    # parked in its pause; a daemon, so exit is not blocked


def test_ticker_pauses_between_calls_not_before_the_first():
    stop, ran = threading.Event(), threading.Event()
    calls = []

    def fn():
        calls.append(1)
        ran.set()

    t = run_ticker("t", 3600, fn, log=_Log(), stop=stop)
    assert ran.wait(WAIT)            # the first call is immediate, not an hour away
    stop.set()
    t.join(WAIT)
    assert calls == [1]


# ---- Throttle ----

def test_throttle_first_call_is_due_and_stamps():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.last is None
    assert th.due() is True
    assert th.last == 1000.0


def test_throttle_not_due_within_the_interval():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.due() is True
    clock.t = 1599.9
    assert th.due() is False
    assert th.last == 1000.0         # a refused call does not move the stamp


def test_throttle_due_again_once_the_interval_passed():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.due() is True
    clock.t = 1600.0
    assert th.due() is True          # exactly the interval counts as passed
    assert th.last == 1600.0
    clock.t = 1700.0
    assert th.due() is False


def test_throttle_force_bypasses_the_interval_and_restamps():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.due() is True
    clock.t = 1010.0
    assert th.due(force=True) is True
    assert th.last == 1010.0
    clock.t = 1605.0                 # 605 s after the first stamp, 595 after the forced one
    assert th.due() is False


def test_throttle_reset_rearms():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.due() is True
    assert th.due() is False
    th.reset()
    assert th.last is None
    assert th.due() is True


def test_throttle_explicit_now_overrides_the_clock():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    assert th.due(now=5.0) is True
    assert th.last == 5.0
    assert th.due(now=604.9) is False
    assert th.due(now=605.0) is True


def test_throttle_default_clock_is_wall_time():
    th = Throttle(60)
    assert th.due() is True
    assert th.due() is False         # a second call in the same instant is inside the interval
    assert isinstance(th.last, float)


def test_throttle_interval_is_a_public_float():
    th = Throttle(5)
    assert th.interval == 5.0
    th.interval = 0.0                # a zero interval makes every call due
    assert th.due(now=1.0) and th.due(now=1.0)


def test_throttle_concurrent_calls_get_exactly_one_true():
    clock = _Clock(1000.0)
    th = Throttle(600, clock=clock)
    n = 8
    start = threading.Barrier(n)
    results = []
    lock = threading.Lock()

    def ask():
        start.wait(WAIT)
        r = th.due()
        with lock:
            results.append(r)

    threads = [threading.Thread(target=ask) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(WAIT)
    assert results.count(True) == 1 and len(results) == n
