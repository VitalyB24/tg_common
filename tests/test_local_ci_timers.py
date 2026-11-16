"""Tests for tg_common.tools.local_ci_timers: which places in a test file count as depending on real
time (fixed sleeps under a second, waits and delays under 0.2 s, asserts on measured time), the limits
of each kind, how a place is tied to the tests that reach it, and which files are read."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci_timers as timers


def _scan(source: str, rel: str = "tests/test_sample.py"):
    return timers.scan_source(textwrap.dedent(source), rel)[0]


def _kinds(source: str):
    return [(finding.kind, finding.value) for finding in _scan(source)]


# ---------------------------------------------------------------- sleep

@pytest.mark.parametrize("seconds, listed", [
    ("0", False), ("0.001", True), ("0.5", True), ("0.999", True), ("1", False), ("1.0", False),
    ("30", False), ("-0.5", False)])
def test_a_sleep_is_listed_between_zero_and_one_second(seconds, listed):
    kinds = _kinds(f"import time\ndef test_x():\n    time.sleep({seconds})\n")
    assert kinds == ([("sleep", float(seconds))] if listed else [])


def test_sleep_is_found_under_any_spelling():
    source = """
        import asyncio, time
        import time as _time
        from time import sleep
        def test_x():
            _time.sleep(0.1)
            sleep(0.2)
        async def test_y():
            await asyncio.sleep(0.3)
        """
    assert _kinds(source) == [("sleep", 0.1), ("sleep", 0.2), ("sleep", 0.3)]


def test_a_sleep_knows_its_loop_and_the_check_after_it():
    findings = _scan("""
        import time
        def test_fixed():
            start()
            time.sleep(0.3)
            assert done()
        def test_polls():
            while not done():
                time.sleep(0.01)
        def test_nothing_checked_after():
            assert ready()
            time.sleep(0.3)
        """)
    facts = {finding.function: (finding.in_loop, finding.before_assert) for finding in findings}
    assert facts == {"test_fixed": (False, True), "test_polls": (True, False),
                     "test_nothing_checked_after": (False, False)}


def test_a_number_behind_a_name_is_followed():
    source = """
        import time
        PAUSE = 0.05
        LONG = 5
        def test_x():
            local = PAUSE * 2
            time.sleep(PAUSE)
            time.sleep(local)
            time.sleep(LONG)
            time.sleep(unknown)
            time.sleep(1 / 0)
        """
    assert _kinds(source) == [("sleep", 0.05), ("sleep", 0.1)]


# ---------------------------------------------------------------- timeout

@pytest.mark.parametrize("seconds, listed", [
    ("0", False), ("0.01", True), ("0.199", True), ("0.2", False), ("5", False)])
def test_a_timeout_is_listed_below_a_fifth_of_a_second(seconds, listed):
    kinds = _kinds(f"def test_x(ev):\n    ev.wait(timeout={seconds})\n")
    assert kinds == ([("timeout", float(seconds))] if listed else [])


def test_timeouts_are_found_as_keywords_and_as_first_arguments():
    source = """
        import asyncio
        def test_x(ev, thread, future, q):
            ev.wait(0.05)
            thread.join(0.06)
            future.result(0.07)
            q.get(timeout=0.08)
            asyncio.wait_for(job(), 0.09)
            run(timeout_s=0.1)
            ", ".join(["a"])
            {}.get(0.01)
        """
    assert _kinds(source) == [("timeout", 0.05), ("timeout", 0.06), ("timeout", 0.07), ("timeout", 0.08),
                              ("timeout", 0.09), ("timeout", 0.1)]


# ---------------------------------------------------------------- delay

def test_a_short_delay_put_into_the_code_under_test_is_listed():
    source = """
        import threading
        from unittest import mock
        def test_x(monkeypatch, app):
            monkeypatch.setattr(app, "FLUSH_DEBOUNCE_SEC", 0.05)
            monkeypatch.setattr("app.RETRY_DELAY", 0.01)
            monkeypatch.setenv("APP_POLL_INTERVAL", "0.02")
            mock.patch.object(app, "TTL", 0.03)
            app.GRACE = 0.04
            make(interval=0.06, title="x")
            threading.Timer(0.07, callback)
        """
    assert _kinds(source) == [("delay", 0.05), ("delay", 0.01), ("delay", 0.02), ("delay", 0.03),
                              ("delay", 0.04), ("delay", 0.06), ("delay", 0.07)]


def test_long_delays_and_other_names_are_left_alone():
    source = """
        import threading
        def test_x(monkeypatch, app):
            monkeypatch.setattr(app, "FLUSH_DEBOUNCE_SEC", 0.2)
            monkeypatch.setattr(app, "MAX_ITEMS", 0.05)
            monkeypatch.setattr(app, "RETRY_DELAY", 0)
            monkeypatch.setenv("APP_POLL_INTERVAL", "soon")
            app.RATIO = 0.05
            make(scale=0.05)
            threading.Timer(60, callback)
            delay = 0.05
        """
    assert _kinds(source) == []


@pytest.mark.parametrize("name, value, seconds", [
    ("DEBOUNCE_MS", 50, 0.05), ("DEBOUNCE_MS", 199, 0.199), ("DEBOUNCE_MS", 200, None),
    ("WAIT_MILLIS", 5, 0.005), ("DEBOUNCE_SEC", 50, None)])
def test_a_name_in_milliseconds_is_read_as_milliseconds(name, value, seconds):
    kinds = _kinds(f"def test_x(monkeypatch, app):\n    monkeypatch.setattr(app, '{name}', {value})\n")
    assert kinds == ([("delay", seconds)] if seconds is not None else [])


# ---------------------------------------------------------------- elapsed

def test_an_assert_on_measured_time_is_listed():
    source = """
        import time
        def test_fast():
            started = time.monotonic()
            work()
            assert time.monotonic() - started < 0.5
        def test_named():
            t0 = time.perf_counter()
            work()
            elapsed = time.perf_counter() - t0
            assert elapsed >= 0.05
        def test_no_clock_here(delta):
            assert delta < 3
        def test_clock_but_other_check():
            stamp = time.time()
            assert count() < 3
        """
    findings = _scan(source)
    assert [(finding.function, finding.kind, finding.value) for finding in findings] == [
        ("test_fast", "elapsed", 0.5), ("test_named", "elapsed", 0.05)]


# ---------------------------------------------------------------- where a place belongs

def test_a_place_carries_its_file_line_code_and_owner():
    findings = _scan("""
        import time
        class TestGroup:
            def test_method(self):
                def inner():
                    time.sleep(0.1)
                inner()
        def helper():
            time.sleep(0.2)
        time.sleep(0.3)
        """, "pkg/tests/test_place.py")
    assert [(f.file, f.line, f.function, f.code) for f in findings] == [
        ("pkg/tests/test_place.py", 6, "TestGroup.test_method", "time.sleep(0.1)"),
        ("pkg/tests/test_place.py", 9, "helper", "time.sleep(0.2)")]


def test_a_file_that_does_not_parse_gives_nothing():
    assert timers.scan_source("def broken(:\n", "tests/test_bad.py") == ([], [])


def _select(files: dict[str, str]) -> list[str]:
    return timers.select_tests({rel: timers.scan_source(textwrap.dedent(text), rel)
                                for rel, text in files.items()})


def test_tests_are_selected_directly_and_through_helpers_and_fixtures():
    selected = _select({"tests/test_a.py": """
        import time, pytest
        def _pause():
            time.sleep(0.1)
        def _wrapped():
            _pause()
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        @pytest.fixture(autouse=True)
        def _everywhere(monkeypatch, app):
            monkeypatch.setattr(app, "TICK_INTERVAL", 0.01)
        def test_direct():
            time.sleep(0.1)
        def test_uses_fixture(quick):
            pass
        def test_uses_helper_of_a_helper():
            _wrapped()
        def test_untouched():
            pass
        class TestGroup:
            def test_method(self, quick):
                pass
        class Helpers:
            def test_not_a_test_class(self):
                time.sleep(0.1)
        """})
    assert selected == ["tests/test_a.py::TestGroup::test_method", "tests/test_a.py::test_direct",
                        "tests/test_a.py::test_uses_fixture", "tests/test_a.py::test_uses_helper_of_a_helper"]


def test_a_conftest_fixture_selects_the_tests_below_its_folder_only():
    conftest = """
        import pytest
        @pytest.fixture
        def quick(monkeypatch, app):
            monkeypatch.setattr(app, "DEBOUNCE", 0.05)
        """
    user = "def test_uses(quick):\n    pass\ndef test_plain():\n    pass\n"
    selected = _select({"tests/unit/conftest.py": conftest, "tests/unit/test_in.py": user,
                        "tests/unit/deep/test_deeper.py": user, "tests/other/test_out.py": user})
    assert selected == ["tests/unit/deep/test_deeper.py::test_uses", "tests/unit/test_in.py::test_uses"]
    assert _select({"conftest.py": conftest, "tests/test_any.py": user}) == ["tests/test_any.py::test_uses"]


# ---------------------------------------------------------------- which files are read

@pytest.mark.parametrize("name, yes", [
    ("test_a.py", True), ("a_test.py", True), ("conftest.py", True), ("helpers.py", False),
    ("test_a.txt", False), ("testing.py", False)])
def test_which_file_names_are_test_files(name, yes):
    assert timers.is_test_file(name) is yes


def _sleeper(tmp: Path, rel: str) -> None:
    path = tmp / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import time\ndef test_x():\n    time.sleep(0.1)\n", encoding="utf-8")


def test_scan_tree_walks_the_folder_but_not_caches_or_other_repositories(tmp_path):
    for rel in ("tests/test_a.py", "tests/sub/test_b.py", "tests/helpers.py", "tests/__pycache__/test_c.py",
                ".venv/lib/test_d.py", "vendored/tests/test_e.py", "other_repo/tests/test_f.py"):
        _sleeper(tmp_path, rel)
    (tmp_path / "other_repo" / ".github").mkdir()
    (tmp_path / ".github").mkdir()  # the scanned repository's own workflow folder changes nothing
    (tmp_path / "tests" / "test_binary.py").write_bytes(b"\xff\xfe\x00broken")
    findings, selected = timers.scan_tree(tmp_path)
    assert [finding.file for finding in findings] == ["tests/sub/test_b.py", "tests/test_a.py",
                                                      "vendored/tests/test_e.py"]
    assert selected == ["tests/sub/test_b.py::test_x", "tests/test_a.py::test_x",
                        "vendored/tests/test_e.py::test_x"]


def test_scan_tree_can_take_only_the_files_git_tracks(tmp_path):
    _sleeper(tmp_path, "tests/test_tracked.py")
    _sleeper(tmp_path, "tests/test_untracked.py")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "tests/test_tracked.py"], cwd=tmp_path, check=True, capture_output=True)
    assert [f.file for f in timers.scan_tree(tmp_path, tracked_only=True)[0]] == ["tests/test_tracked.py"]
    assert len(timers.scan_tree(tmp_path)[0]) == 2


def test_the_command_line_prints_places_and_json(tmp_path, capsys):
    _sleeper(tmp_path, "tests/test_a.py")
    assert timers.main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "tests/test_a.py:3  test_x  sleep 0.1s  time.sleep(0.1)" in out and "1 place(s) in 1 test(s)" in out
    assert timers.main([str(tmp_path), "--json"]) == 0
    assert '"tests": [\n  "tests/test_a.py::test_x"\n ]' in capsys.readouterr().out
