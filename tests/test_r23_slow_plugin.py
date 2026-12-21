"""Tests for tg_common.tools.local_ci_slow: in the background mode a thread is held before each
thread-pool task and each time it comes back from a wait, and a test that was skipped is reported
as skipped."""
import concurrent.futures
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common.tools import local_ci_slow as slow

TOOLS = Path(tg_common.__file__).resolve().parent / "tools"


class _Stalls:
    """Stands in for the plugin's state: grants every stall, takes no time for it, and notes the
    stalls of the threads under test (named ``held...``) in one list with the marks those threads
    leave themselves. A thread some other test left behind is granted its stall and not noted."""
    stall = 0.0

    def __init__(self):
        self.events: list[str] = []

    def take(self):
        if threading.current_thread().name.startswith("held"):
            self.events.append("stall")
        return True


def test_background_mode_holds_a_pool_thread_before_each_task_it_runs():
    state = _Stalls()
    undo = slow._install_background(state)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="held") as pool:
            pool.submit(state.events.append, "first").result(timeout=30)
            pool.submit(state.events.append, "second").result(timeout=30)
    finally:
        undo()
    # One stall as the pool starts its thread, then one before each task. The thread is already
    # running when the second task comes: only the stall before the task itself is left for it.
    assert state.events == ["stall", "stall", "first", "stall", "second"]


def test_background_mode_holds_a_thread_each_time_it_comes_back_from_a_wait():
    state = _Stalls()
    jobs: queue.Queue = queue.Queue()
    jobs.put("job")

    def work():
        state.events.append(jobs.get())
        time.sleep(0)
        state.events.append("slept")
        threading.Event().wait(0)
        state.events.append("waited")

    undo = slow._install_background(state)
    try:
        worker = threading.Thread(target=work, name="held")
        worker.start()
        worker.join(30)
    finally:
        undo()
    # Its start, then the return from Queue.get, from time.sleep and from Event.wait.
    assert state.events == ["stall", "stall", "job", "stall", "slept", "stall", "waited"]


SKIPS = '''
import pytest


@pytest.mark.skip(reason="not on this machine")
def test_marked_as_skipped():
    raise AssertionError("never runs")


@pytest.mark.skipif(True, reason="not on this machine")
def test_skipped_on_a_condition():
    raise AssertionError("never runs")


@pytest.fixture
def unavailable():
    pytest.skip("nothing to run it against")


def test_skipped_by_its_fixture(unavailable):
    raise AssertionError("never runs")


def test_runs():
    assert True
'''


def test_a_skipped_test_among_the_listed_ones_is_reported_as_skipped(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_skips.py").write_text(SKIPS, encoding="utf-8")
    report, listing = tmp_path / "report.json", tmp_path / "only.txt"
    listing.write_text("tests/test_skips.py\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    env["PYTHONPATH"] = str(TOOLS)
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "local_ci_slow", "-p", "no:cacheprovider", "-q",
                           "tests", "--slow-runner=repeat", f"--slow-only={listing.as_posix()}",
                           f"--slow-report={report.as_posix()}"], cwd=tmp_path, env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    assert report.is_file(), proc.stdout + proc.stderr
    document = json.loads(report.read_text(encoding="utf-8"))
    told = {node.split("::", 1)[1]: (info["outcome"], info["runs"], info["failed_runs"], info["message"])
            for node, info in document["tests"].items()}
    assert told == {"test_marked_as_skipped": ("skipped", 0, 0, ""),
                    "test_skipped_on_a_condition": ("skipped", 0, 0, ""),
                    "test_skipped_by_its_fixture": ("skipped", 0, 0, ""),
                    "test_runs": ("passed", 1, 0, "")}
    assert proc.returncode == 0 and document["unmatched"] == []
