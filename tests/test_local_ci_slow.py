"""Tests for tg_common.tools.local_ci_slow, the pytest plugin that simulates a slow CI runner: each
mode fails the kind of test it is meant to fail and leaves a sound test alone, repeats are counted
per test, --slow-only runs just the listed tests, the stall budget is honoured, and what a mode
patches is put back. The plugin is driven the way it is used - by a child pytest that loads it."""
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common
from tg_common.tools import local_ci_slow as slow

TOOLS = Path(tg_common.__file__).resolve().parent / "tools"
FILE = "tests/test_probe.py"

PROBE = '''
import threading
import time

import pytest


def test_races_a_short_timer():
    fired = []
    timer = threading.Timer(0.05, fired.append, args=(1,))
    timer.start()
    seen = list(fired)
    timer.cancel()
    assert seen == []


def test_waits_for_the_timer():
    fired = threading.Event()
    timer = threading.Timer(0.05, fired.set)
    timer.start()
    assert fired.wait(20)


def test_fixed_sleep_then_check():
    done = []
    worker = threading.Thread(target=lambda: done.append(1))
    worker.start()
    time.sleep(0.2)
    seen = list(done)
    worker.join()
    assert seen == [1]


def test_joins_the_worker():
    done = []
    worker = threading.Thread(target=lambda: done.append(1))
    worker.start()
    worker.join(20)
    assert done == [1]


def test_clocks_tick_64_times_a_second():
    for _ in range(50):
        for clock in (time.time, time.monotonic):
            ticks = clock() * 64
            assert abs(ticks - round(ticks)) < 1e-6


@pytest.mark.parametrize("value", [1, 2])
def test_with_cases(value):
    assert value


class TestGroup:
    def test_inside(self):
        assert True
'''


def _child(tmp_path: Path, *args: str, only: list[str] | None = None) -> dict:
    """Run the probe file under a child pytest with the plugin loaded; return the plugin's report."""
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_probe.py").write_text(PROBE, encoding="utf-8")
    report = tmp_path / "report.json"
    extra = [f"--slow-report={report.as_posix()}"]
    if only is not None:
        listing = tmp_path / "only.txt"
        listing.write_text("\n".join(only) + "\n", encoding="utf-8")
        extra.append(f"--slow-only={listing.as_posix()}")
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(TOOLS), env.get("PYTHONPATH", "")]))
    proc = subprocess.run([sys.executable, "-m", "pytest", "-p", "local_ci_slow", "-p", "no:cacheprovider", "-q",
                           "tests", *args, *extra], cwd=tmp_path, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    assert report.is_file(), proc.stdout + proc.stderr
    document = json.loads(report.read_text(encoding="utf-8"))
    document["exit"] = proc.returncode
    return document


def _outcomes(document: dict) -> dict[str, str]:
    return {node.split("::", 1)[1]: info["outcome"] for node, info in document["tests"].items()}


def test_main_mode_fails_the_test_that_races_a_timer_and_no_other(tmp_path):
    names = ["test_races_a_short_timer", "test_waits_for_the_timer", "test_fixed_sleep_then_check",
             "test_joins_the_worker"]
    document = _child(tmp_path, "--slow-runner=main", "--slow-stall=0.2", only=[f"{FILE}::{n}" for n in names])
    assert _outcomes(document) == {"test_races_a_short_timer": "failed", "test_waits_for_the_timer": "passed",
                                   "test_fixed_sleep_then_check": "passed", "test_joins_the_worker": "passed"}
    racing = document["tests"][f"{FILE}::test_races_a_short_timer"]
    assert racing["stalls"] == 6 and racing["runs"] == 1 and racing["failed_runs"] == 1  # one per line
    assert "assert [1] == []" in racing["message"] and not racing["budget_exhausted"]
    assert (document["mode"], document["stall"], document["exit"]) == ("main", 0.2, 1)
    assert document["python"] == "%d.%d.%d" % sys.version_info[:3]


def test_background_mode_fails_the_fixed_sleep_and_no_other(tmp_path):
    names = ["test_races_a_short_timer", "test_waits_for_the_timer", "test_fixed_sleep_then_check",
             "test_joins_the_worker"]
    document = _child(tmp_path, "--slow-runner=background", "--slow-stall=0.6",
                      only=[f"{FILE}::{n}" for n in names])
    assert _outcomes(document) == {"test_races_a_short_timer": "passed", "test_waits_for_the_timer": "passed",
                                   "test_fixed_sleep_then_check": "failed", "test_joins_the_worker": "passed"}
    assert document["tests"][f"{FILE}::test_fixed_sleep_then_check"]["stalls"] >= 1
    assert document["tests"][f"{FILE}::test_waits_for_the_timer"]["stalls"] >= 2  # its start and its wait


def test_clock_mode_makes_both_clocks_coarse_and_repeats(tmp_path):
    only = [f"{FILE}::test_clocks_tick_64_times_a_second", f"{FILE}::test_with_cases"]
    document = _child(tmp_path, "--slow-runner=clock", "--slow-repeat=3", only=only)
    assert document["exit"] == 0, document
    assert {node.split("::", 1)[1]: (info["outcome"], info["runs"]) for node, info in document["tests"].items()} == {
        "test_clocks_tick_64_times_a_second": ("passed", 3), "test_with_cases[1]": ("passed", 3),
        "test_with_cases[2]": ("passed", 3)}


def test_repeat_mode_changes_nothing_but_the_count(tmp_path):
    document = _child(tmp_path, "--slow-runner=repeat", "--slow-repeat=2",
                      only=[f"{FILE}::test_clocks_tick_64_times_a_second", f"{FILE}::TestGroup"])
    clocks = document["tests"][f"{FILE}::test_clocks_tick_64_times_a_second"]
    assert (clocks["outcome"], clocks["runs"], clocks["failed_runs"]) == ("failed", 2, 2)  # real clocks are finer
    assert document["tests"][f"{FILE}::TestGroup::test_inside"]["runs"] == 2


@pytest.mark.parametrize("only, ran, unmatched", [
    ([f"{FILE}::TestGroup"], ["TestGroup::test_inside"], []),
    ([f"{FILE}::test_with_cases[2]"], ["test_with_cases[2]"], []),
    ([f"{FILE}::test_with_cases", f"{FILE}::test_missing"], ["test_with_cases[1]", "test_with_cases[2]"],
     [f"{FILE}::test_missing"]),
    (["tests\\test_probe.py::TestGroup::test_inside"], ["TestGroup::test_inside"], []),
])
def test_only_the_listed_tests_run(tmp_path, only, ran, unmatched):
    document = _child(tmp_path, "--slow-runner=repeat", only=only)
    assert sorted(_outcomes(document)) == sorted(ran)
    assert document["unmatched"] == [entry.replace("\\", "/") for entry in unmatched]


def test_a_listed_file_runs_whole_and_nothing_listed_runs_everything(tmp_path):
    assert len(_child(tmp_path, "--slow-runner=repeat", only=["tests/test_probe.py"])["tests"]) == 8
    document = _child(tmp_path)  # the plugin loaded without a mode: nothing is slowed, all tests run
    assert document["mode"] is None and len(document["tests"]) == 8
    assert {info["stalls"] for info in document["tests"].values()} == {0}


def test_the_budget_caps_the_stalls_of_one_test(tmp_path):
    only = [f"{FILE}::test_waits_for_the_timer", f"{FILE}::TestGroup"]
    document = _child(tmp_path, "--slow-runner=main", "--slow-stall=0.1", "--slow-budget=0.25", only=only)
    waits = document["tests"][f"{FILE}::test_waits_for_the_timer"]
    assert (waits["outcome"], waits["stalls"], waits["budget_exhausted"]) == ("passed", 2, True)
    inside = document["tests"][f"{FILE}::TestGroup::test_inside"]  # one line: one stall, budget not reached
    assert (inside["stalls"], inside["budget_exhausted"]) == (1, False)


CHILD = '''
import os


def test_what_a_child_process_would_inherit():
    assert os.environ.get("PYTEST_ADDOPTS") == "-p no:cacheprovider"
    assert "plugin-folder" not in os.environ.get("PYTHONPATH", "")
    assert os.environ["PYTHONPATH"].split(os.pathsep) == [os.environ["KEPT_FOLDER"]]
'''


def test_the_plugin_takes_its_own_options_out_of_the_environment(tmp_path):
    """local_ci.py passes the plugin through PYTEST_ADDOPTS and PYTHONPATH; a test that starts another
    pytest must not hand those on, or the child would be a slowed session of the listed tests only."""
    plugin_folder, kept = tmp_path / "plugin-folder", tmp_path / "kept"
    plugin_folder.mkdir()
    kept.mkdir()
    (plugin_folder / "local_ci_slow.py").write_bytes((TOOLS / "local_ci_slow.py").read_bytes())
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_child.py").write_text(CHILD, encoding="utf-8")
    report = tmp_path / "report.json"
    env = {key: value for key, value in os.environ.items() if key != "PYTEST_ADDOPTS"}
    # Quoted the way local_ci.py builds the variable: the temp folder may have a space in its path.
    own_options = shlex.join(["-p", "local_ci_slow", "--slow-runner=repeat", f"--slow-report={report.as_posix()}"])
    env.update({"PYTHONPATH": os.pathsep.join([str(plugin_folder), str(kept)]), "KEPT_FOLDER": str(kept),
                "PYTEST_ADDOPTS": f"-p no:cacheprovider {own_options}"})
    proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"], cwd=tmp_path, env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(report.read_text(encoding="utf-8"))["mode"] == "repeat"


class _Budget:
    """What the patches ask of the plugin's state: may this thread be stalled once more?"""
    stall = 0.05

    def __init__(self):
        self.taken = 0

    def take(self):
        self.taken += 1
        return True


def test_background_patches_hold_other_threads_and_are_put_back():
    before = (threading.Thread.start, threading.Event.wait, queue.Queue.get, time.sleep)
    state = _Budget()
    undo = slow._install_background(state)
    try:
        ran_at: list[float] = []
        started = time.perf_counter()
        worker = threading.Thread(target=lambda: ran_at.append(time.perf_counter() - started))
        worker.start()
        worker.join(20)
        assert ran_at and ran_at[0] >= 0.04 and state.taken == 1  # the worker began one stall late
        time.sleep(0)  # the main thread itself is never held
        assert state.taken == 1
    finally:
        undo()
    assert (threading.Thread.start, threading.Event.wait, queue.Queue.get, time.sleep) == before


def test_clock_patch_is_put_back():
    before = (time.time, time.monotonic)
    undo = slow._install_clock()
    try:
        assert (time.time() * 64).is_integer() and (time.monotonic() * 64).is_integer()
    finally:
        undo()
    assert (time.time, time.monotonic) == before
