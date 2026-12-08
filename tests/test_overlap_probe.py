"""Tests for tg_common.testing.OverlapProbe: the check "two calls never run the
guarded step at once" without a sleep in the test.

A toy step under a lock gives `max_inside == 1`, the same step without the lock
gives 2 - on an idle machine and on a slowed runner alike (the local_ci_slow
plugin stalling the test's thread, or making every other thread late: the
conditions under which a test that widens the race with a short sleep stops
seeing a missing lock). A call that never returns fails the test instead of
leaving it green, and an error raised inside a call reaches the test."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common.testing import OverlapProbe

PACKAGE = Path(tg_common.__file__).resolve().parent
TOOLS = PACKAGE / "tools"


class _Service:
    """A toy action: `call` runs `step` under a lock - or bare, when `guarded` is false."""

    def __init__(self, step, *, guarded: bool = True):
        self._step, self._guarded, self._lock = step, guarded, threading.Lock()

    def call(self):
        if not self._guarded:
            return self._step()
        with self._lock:
            return self._step()


class _SendOnce:
    """The shape of an idempotent action: "already sent?" - send - "mark as sent",
    all of it under the lock (or bare, when `guarded` is false)."""

    def __init__(self, send, *, guarded: bool = True):
        self._send, self._guarded, self._lock = send, guarded, threading.Lock()
        self.sent = False

    def _once(self) -> str:
        if self.sent:
            return "skipped"
        self._send()
        self.sent = True
        return "sent"

    def call(self) -> str:
        if not self._guarded:
            return self._once()
        with self._lock:
            return self._once()


def test_a_guarded_step_is_entered_by_one_call_at_a_time():
    probe = OverlapProbe(settle=0.2)
    service = _Service(probe.enter)
    probe.run(service.call, service.call)
    assert probe.max_inside == 1


def test_an_unguarded_step_is_seen_overlapping_at_once():
    # A long settle time and a short timeout: were the first call to sit the
    # settle time out instead of leaving once the second is in, run() would fail.
    probe = OverlapProbe(settle=3600, timeout=20)
    service = _Service(probe.enter, guarded=False)
    probe.run(service.call, service.call)
    assert probe.max_inside == 2


def test_an_idempotent_action_under_its_lock_reaches_the_step_once():
    probe = OverlapProbe(settle=0.2)
    action = _SendOnce(probe.enter)
    assert probe.run(action.call, action.call) == ["sent", "skipped"]
    assert probe.max_inside == 1


def test_an_idempotent_action_without_its_lock_sends_twice():
    probe = OverlapProbe(settle=3600, timeout=20)
    action = _SendOnce(probe.enter, guarded=False)
    assert probe.run(action.call, action.call) == ["sent", "sent"]
    assert probe.max_inside == 2


@pytest.mark.parametrize("late", ["before its thread is started", "after its thread is started"])
def test_a_second_call_that_begins_late_does_not_hide_an_overlap(monkeypatch, late):
    """On a loaded runner the second call may begin long after the first went
    in: the test's thread loses the processor before it starts the second
    thread, or the new thread is slow to get going. The first call waits for
    the second from the moment the second begins to run - not from its own
    entry, nor from the start of the thread - so neither delay takes anything
    from the settle time."""
    probe = OverlapProbe(settle=0.5)
    service = _Service(probe.enter, guarded=False)
    real_start, started = threading.Thread.start, []

    def late_start(thread):
        started.append(thread)
        if len(started) == 2:                   # the second call; the delay is longer than settle
            if late == "before its thread is started":
                time.sleep(1.0)
            else:
                run = thread.run
                thread.run = lambda: (time.sleep(1.0), run())
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", late_start)
    probe.run(service.call, service.call)
    assert probe.max_inside == 2


def test_three_calls_are_run_and_answered_in_the_order_given():
    probe = OverlapProbe(settle=0.2)
    service = _Service(probe.enter)
    assert probe.run(lambda: service.call() or "a", lambda: "b", lambda: service.call() or "c") == ["a", "b", "c"]
    assert probe.max_inside == 1


def test_the_first_call_is_let_go_once_every_other_call_is_over():
    # The other call returns without reaching the step: nobody is left to overlap
    # with, so the first call does not sit the settle time out (run() would fail).
    probe = OverlapProbe(settle=3600, timeout=20)
    assert probe.run(lambda: probe.enter() or "inside", lambda: "elsewhere") == ["inside", "elsewhere"]
    assert probe.max_inside == 1


def test_calls_that_never_reach_the_step_leave_the_probe_at_zero():
    probe = OverlapProbe(settle=3600, timeout=20)
    assert probe.run(lambda: 1, lambda: 2) == [1, 2]
    assert probe.max_inside == 0


def test_a_call_that_never_returns_fails_the_test():
    probe = OverlapProbe(settle=0.05, timeout=0.5)
    release = threading.Event()

    def stuck():
        probe.enter()
        release.wait(60)

    try:
        with pytest.raises(AssertionError) as failure:
            probe.run(stuck, stuck)
    finally:
        release.set()
    assert str(failure.value) == ("OverlapProbe: 2 of 2 calls still running after 0.5 s (call 1, 2): "
                                  "a deadlock, or a step that never returns")


def _thread_start_delay() -> float:
    """How long a new thread takes to begin running here: next to nothing,
    unless the runner is slowed."""
    began = threading.Event()
    asked = time.monotonic()
    threading.Thread(target=began.set, daemon=True).start()
    assert began.wait(60)
    return time.monotonic() - asked


def test_a_deadlocked_second_call_fails_the_test_and_names_that_call():
    # The first call has to come and go before the time is up, wherever threads start late.
    timeout = 1.0 + 6 * _thread_start_delay()
    probe = OverlapProbe(settle=0.05, timeout=timeout)
    never = threading.Event()

    def second():
        never.wait(120)                         # stands for a lock nobody will release

    try:
        with pytest.raises(AssertionError) as failure:
            probe.run(probe.enter, second)
    finally:
        never.set()
    assert f"1 of 2 calls still running after {timeout:g} s (call 2)" in str(failure.value)
    assert probe.max_inside == 1


def test_an_error_inside_a_call_reaches_the_test():
    probe = OverlapProbe(settle=0.05)

    def broken():
        probe.enter()
        raise RuntimeError("the handler crashed")

    with pytest.raises(RuntimeError, match="the handler crashed"):
        probe.run(broken, lambda: None)


def test_a_failed_expectation_inside_a_call_reaches_the_test():
    probe = OverlapProbe(settle=0.05)

    def disappointed():
        pytest.fail("the stub was called with the wrong argument")

    with pytest.raises(pytest.fail.Exception, match="wrong argument"):
        probe.run(lambda: None, disappointed)


def test_run_needs_two_calls_to_have_something_to_overlap():
    probe = OverlapProbe()
    with pytest.raises(ValueError):
        probe.run(lambda: None)
    with pytest.raises(ValueError):
        probe.run()


def test_enter_alone_holds_the_first_caller_until_the_second_comes():
    """Without run(): the test starts its own threads, the first to enter waits for
    a second one (up to the settle time, counted from its own entry)."""
    probe = OverlapProbe(settle=3600, timeout=20)
    threads = [threading.Thread(target=probe.enter, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert [thread.is_alive() for thread in threads] == [False, False]
    assert probe.max_inside == 2


def test_the_defaults_are_a_second_of_settle_and_thirty_of_timeout():
    probe = OverlapProbe()
    assert (probe.settle, probe.timeout, probe.max_inside) == (1.0, 30.0, 0)


# ---- on a slowed runner ---------------------------------------------------------------

CHILD = '''
import threading

from tg_common.testing import OverlapProbe


class _Service:
    def __init__(self, step, *, guarded=True):
        self._step, self._guarded, self._lock = step, guarded, threading.Lock()

    def call(self):
        if not self._guarded:
            return self._step()
        with self._lock:
            return self._step()


def test_guarded():
    probe = OverlapProbe()
    service = _Service(probe.enter)
    probe.run(service.call, service.call)
    assert probe.max_inside == 1


def test_unguarded():
    probe = OverlapProbe()
    service = _Service(probe.enter, guarded=False)
    probe.run(service.call, service.call)
    assert probe.max_inside == 2
'''


@pytest.mark.parametrize("mode", ["main", "background"])
def test_the_verdicts_hold_on_a_slowed_runner(tmp_path, mode):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_child.py").write_text(CHILD, encoding="utf-8")
    report = tmp_path / "report.json"
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TOOLS), str(PACKAGE.parent),
                                                     env.get("PYTHONPATH", "")]))
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "local_ci_slow", "-p", "no:cacheprovider",
                           "-q", "tests", f"--slow-runner={mode}", f"--slow-report={report.as_posix()}"],
                          cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    document = json.loads(report.read_text(encoding="utf-8"))
    assert document["mode"] == mode
    outcomes = {node.split("::", 1)[1]: info for node, info in document["tests"].items()}
    assert {name: info["outcome"] for name, info in outcomes.items()} == {
        "test_guarded": "passed", "test_unguarded": "passed"}
    assert all(info["stalls"] >= 1 for info in outcomes.values()), outcomes   # the runner was slowed
