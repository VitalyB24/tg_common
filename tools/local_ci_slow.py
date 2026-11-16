"""pytest plugin: run tests the way a slow, loaded CI runner would run them.

A test that waits a fixed time, or races a short timer, passes on a fast idle
machine and fails now and then on a hosted runner: the runner is slower, other
jobs share its processor, and before Python 3.13 the Windows clocks tick only
64 times a second. This plugin makes those conditions happen on purpose, so
such a test fails here, every time, instead of once in a while on CI.

``local_ci.py slow`` loads it with ``-p local_ci_slow`` into the fresh
environment of a run; it needs only pytest and the standard library and
changes nothing unless ``--slow-runner`` is given.

Modes (``--slow-runner``):
  main        Before every line of the test function, the test's own thread
              sleeps ``--slow-stall`` seconds while every other thread keeps
              running. That is what a test meets when the runner takes the
              processor away between two of its calls: a debounce, a TTL or a
              timeout that "cannot" run out in between does run out.
  background  Every other thread is late by ``--slow-stall`` seconds: when it
              starts, each time it returns from a wait (Event.wait, Queue.get,
              time.sleep) and before each thread-pool task. A test that sleeps
              a fixed time and then checks what a worker did finds the worker
              has not done it yet.
  clock       ``time.time()`` and ``time.monotonic()`` tick 64 times a second,
              as the Windows clocks do before Python 3.13 (there the first of
              them ticks finer only while some program has raised the system
              timer resolution, which a runner does not have). Each test runs
              ``--slow-repeat`` times, because what goes wrong depends on
              where in a tick the test starts.
  repeat      Each test runs ``--slow-repeat`` times with nothing else changed.
              ``local_ci.py`` offers it as it is ("repeat": on Python 3.12 for
              Windows this meets the interpreter's own coarse clocks) and on
              one processor core shared with busy processes ("load").

The plugin removes its own options from the environment once it has read them,
so a test that starts another pytest gets an ordinary session.

``--slow-budget`` caps the stalls added to one test (seconds); a test that
used the whole budget is marked in the report, because it was only partly
slowed. ``--slow-only FILE`` runs just the node ids listed in the file, and
``--slow-report FILE`` writes the outcome of every test as JSON.
"""
from __future__ import annotations

import concurrent.futures.thread
import inspect
import json
import math
import os
import queue
import re
import sys
import threading
import time

import pytest

TICK = 1 / 64
_REAL_SLEEP = time.sleep
_REPEAT_FIXTURE = "_local_ci_repeat"
_REPEAT_ID = re.compile(r"(?:(?<=\[)run\d+-|-run\d+(?=\])|\[run\d+\])")
_KEY = pytest.StashKey()
_CURRENT: dict = {}  # the state of the running session, for the hooks that get no config
_OWN_OPTIONS = "-p local_ci_slow"  # local_ci.py appends this and what follows to PYTEST_ADDOPTS


def pytest_addoption(parser):
    group = parser.getgroup("slow runner", "simulate a slow, loaded CI runner")
    group.addoption("--slow-runner", choices=("main", "background", "clock", "repeat"), default=None,
                    help="what to slow down (see the module docstring)")
    group.addoption("--slow-stall", type=float, default=0.25, help="seconds per stall (0.25)")
    group.addoption("--slow-budget", type=float, default=10.0, help="most seconds of stalls per test (10)")
    group.addoption("--slow-repeat", type=int, default=1, help="clock and repeat modes: runs per test (1)")
    group.addoption("--slow-only", default=None, help="file with the node ids to run, one per line")
    group.addoption("--slow-report", default=None, help="write the outcome of every test to this JSON file")


class _State:
    def __init__(self, config):
        self.mode = config.getoption("slow_runner")
        self.stall = config.getoption("slow_stall")
        self.budget = config.getoption("slow_budget")
        self.repeat = max(config.getoption("slow_repeat"), 1)
        self.report_path = config.getoption("slow_report")
        self.wanted: list[str] = []
        only = config.getoption("slow_only")
        if only:
            with open(only, encoding="utf-8") as handle:
                self.wanted = [line.strip().replace("\\", "/") for line in handle if line.strip()]
        self.matched: set[str] = set()
        self.tests: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.active = False
        self.spent = 0.0
        self.stalls = 0
        self.exhausted = False
        self.undo = None

    def wants(self, nodeid: str) -> bool:
        """True when ``nodeid`` is one of the listed tests: the id itself, a parametrized case of it,
        or anything inside a listed file or class."""
        if not self.wanted:
            return True
        base = nodeid.split("[", 1)[0]
        hit = False
        for entry in self.wanted:
            if nodeid == entry or base == entry or base.startswith(entry + "::") \
                    or base.startswith(entry.rstrip("/") + "/"):
                self.matched.add(entry)
                hit = True
        return hit

    def begin(self) -> None:
        with self.lock:
            self.active, self.spent, self.stalls, self.exhausted = True, 0.0, 0, False

    def end(self, nodeid: str) -> None:
        with self.lock:
            self.active = False
            info = self.info(nodeid)
            info["stalls"] += self.stalls
            info["budget_exhausted"] = info["budget_exhausted"] or self.exhausted

    def take(self) -> bool:
        """Account for one stall. False once the test's budget is used up or no test is running."""
        with self.lock:
            if not self.active:
                return False
            if self.spent + self.stall > self.budget:
                self.exhausted = True
                return False
            self.spent += self.stall
            self.stalls += 1
            return True

    def info(self, nodeid: str) -> dict:
        return self.tests.setdefault(_REPEAT_ID.sub("", nodeid), {
            "outcome": "passed", "runs": 0, "failed_runs": 0, "stalls": 0, "budget_exhausted": False,
            "message": ""})


def _restore_environment():
    """Take this plugin's own options out of the environment. A test that starts another pytest, or
    any other Python, then hands it the environment the workflow defined - not a second slowed-down
    session that runs only the listed tests."""
    addopts = os.environ.get("PYTEST_ADDOPTS", "")
    if _OWN_OPTIONS in addopts:
        before = addopts.split(_OWN_OPTIONS, 1)[0].rstrip()
        if before:
            os.environ["PYTEST_ADDOPTS"] = before
        else:
            del os.environ["PYTEST_ADDOPTS"]
    here = os.path.normcase(os.path.dirname(os.path.abspath(__file__)))
    if "PYTHONPATH" in os.environ:
        others = [entry for entry in os.environ["PYTHONPATH"].split(os.pathsep)
                  if entry and os.path.normcase(os.path.abspath(entry)) != here]
        if others:
            os.environ["PYTHONPATH"] = os.pathsep.join(others)
        else:
            del os.environ["PYTHONPATH"]


def pytest_configure(config):
    state = _State(config)
    config.stash[_KEY] = state
    _CURRENT["state"] = state
    _restore_environment()
    if state.mode == "background":
        state.undo = _install_background(state)
    elif state.mode == "clock":
        state.undo = _install_clock()


def pytest_unconfigure(config):
    state = config.stash.get(_KEY, None)
    _CURRENT.pop("state", None)
    if state is not None and state.undo is not None:
        state.undo()
        state.undo = None


def pytest_generate_tests(metafunc):
    state = metafunc.config.stash[_KEY]
    if state.mode in ("clock", "repeat") and state.repeat > 1 and state.wants(metafunc.definition.nodeid):
        metafunc.fixturenames.append(_REPEAT_FIXTURE)
        metafunc.parametrize(_REPEAT_FIXTURE, range(state.repeat),
                             ids=[f"run{number + 1}" for number in range(state.repeat)])


@pytest.fixture
def _local_ci_repeat(request):
    return request.param


def pytest_collection_modifyitems(config, items):
    state = config.stash[_KEY]
    if not state.wanted:
        return
    keep, drop = [], []
    for item in items:
        (keep if state.wants(_REPEAT_ID.sub("", item.nodeid)) else drop).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    state = item.config.stash[_KEY]
    state.begin()
    try:
        return (yield)
    finally:
        state.end(item.nodeid)


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem):
    state = pyfuncitem.config.stash[_KEY]
    if state.mode != "main":
        return (yield)
    function = getattr(pyfuncitem.obj, "__func__", pyfuncitem.obj)
    code = inspect.unwrap(function).__code__

    def on_line(frame, event, arg):
        if event == "line" and state.take():
            _REAL_SLEEP(state.stall)
        return on_line

    def on_call(frame, event, arg):
        return on_line if frame.f_code is code else None

    previous = sys.gettrace()
    sys.settrace(on_call)
    try:
        return (yield)
    finally:
        sys.settrace(previous)


def pytest_runtest_logreport(report):
    state = _CURRENT.get("state")  # a report carries no config
    if state is None:
        return
    info = state.info(report.nodeid)
    if report.when == "call":
        info["runs"] += 1
        if report.failed:
            info["failed_runs"] += 1
        elif report.passed and info["outcome"] == "skipped":
            info["outcome"] = "passed"
    if report.failed:
        info["outcome"] = "failed"
        if not info["message"]:
            crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
            text = crash.message if crash is not None else str(report.longrepr)
            info["message"] = text.strip().splitlines()[0][:300] if text.strip() else ""
    elif report.skipped and info["runs"] == 0 and info["outcome"] != "failed":
        info["outcome"] = "skipped"


def pytest_sessionfinish(session):
    state = session.config.stash[_KEY]
    if not state.report_path:
        return
    document = {"mode": state.mode, "stall": state.stall, "budget": state.budget, "repeat": state.repeat,
                "python": "%d.%d.%d" % sys.version_info[:3], "tests": state.tests,
                "unmatched": sorted(set(state.wanted) - state.matched)}
    with open(state.report_path, "w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=1)


def _install_background(state):
    """Make every thread but the main one late. Returns the function that undoes it."""
    main = threading.main_thread()
    thread_start, event_wait, queue_get = threading.Thread.start, threading.Event.wait, queue.Queue.get
    sleep_before = time.sleep
    work_item = getattr(concurrent.futures.thread, "_WorkItem", None)
    item_run = getattr(work_item, "run", None)

    def held():
        if threading.current_thread() is not main and state.take():
            _REAL_SLEEP(state.stall)

    def start(self):
        run = self.run

        def late_run():
            held()
            run()

        self.run = late_run
        return thread_start(self)

    def wait(self, timeout=None):
        result = event_wait(self, timeout)
        held()
        return result

    def get(self, block=True, timeout=None):
        item = queue_get(self, block, timeout)
        held()
        return item

    def sleep(seconds):
        _REAL_SLEEP(seconds)
        held()

    def run_item(self, *args, **kwargs):
        held()
        return item_run(self, *args, **kwargs)

    threading.Thread.start, threading.Event.wait, queue.Queue.get, time.sleep = start, wait, get, sleep
    if item_run is not None:
        work_item.run = run_item

    def undo():
        threading.Thread.start, threading.Event.wait, queue.Queue.get = thread_start, event_wait, queue_get
        time.sleep = sleep_before
        if item_run is not None:
            work_item.run = item_run

    return undo


def _install_clock():
    """Make time.time() and time.monotonic() tick 64 times a second. Returns the undo function."""
    real_time, real_monotonic = time.time, time.monotonic

    def coarse_time():
        return math.floor(real_time() / TICK) * TICK

    def coarse_monotonic():
        return math.floor(real_monotonic() / TICK) * TICK

    time.time, time.monotonic = coarse_time, coarse_monotonic

    def undo():
        time.time, time.monotonic = real_time, real_monotonic

    return undo
