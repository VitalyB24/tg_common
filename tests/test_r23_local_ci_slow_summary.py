"""Tests for the summary of tg_common.tools.local_ci's slow command: a repository in which nothing
was selected is named instead of being counted among the tests that hold, a leg whose steps were all
skipped has not passed, and a test that passed without the whole slowdown is marked - in the detail
of the mode's step, in the summary and, when it was repeated fewer times than asked, in the notes."""
import json
import os
import sys
import textwrap
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci

HOLDS = "Every selected test holds in every mode."
NOTHING_IN_APP = "No timer-dependent tests were selected in app: nothing was slowed down there."
WORKFLOW = textwrap.dedent("""\
    on: push
    jobs:
      test:
        runs-on: ubuntu-latest
        strategy:
          matrix:
            python-version: ["3.13"]
        steps:
          - uses: actions/checkout@v7
          - uses: actions/setup-python@v7
            with:
              python-version: ${{ matrix.python-version }}
          - name: Tests
            run: python -m pytest tests/ -q
    """)


def _leg(tmp_path: Path, name: str = "app", token: str = "za0") -> local_ci.Leg:
    job = local_ci.parse_workflow(WORKFLOW, "ci.yml")[0]
    root = tmp_path / "root"
    repo = local_ci.Repo(tmp_path / "clones" / name, name, f"someone/{name}")
    leg = local_ci.Leg(repo, job, "3.13", root / "runs" / "20261214-000000-1" / f"{name}-py3-13",
                       f"{name} py3.13", root, token)
    leg.python, leg.python_full = Path(sys.executable), "3.13.0"
    return leg


def _leg_with_nothing_to_select(tmp_path: Path, monkeypatch) -> local_ci.Leg:
    """A leg of the slow command whose tree has a test, but none that depends on real time."""
    leg = _leg(tmp_path)
    tests = leg.workspace / "tests"
    tests.mkdir(parents=True)
    (tests / "test_sums.py").write_text("def test_two_and_two():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    options = local_ci.Options(root=leg.area, clones=tmp_path / "clones")
    options.variants = (local_ci.Variant("main", ["--slow-runner=main"]),)
    for action in ("do_checkout", "do_setup_python"):
        monkeypatch.setattr(local_ci, action, lambda leg, step, options: local_ci.StepResult(step.name, "ok", 0.1))
    local_ci.run_leg(leg, options)
    return leg


def _info(outcome: str = "passed", *, stalls: int = 3, exhausted: bool = False, runs: int = 1) -> dict:
    """One test of the plugin's report."""
    return {"outcome": outcome, "runs": runs, "failed_runs": runs if outcome == "failed" else 0, "stalls": stalls,
            "budget_exhausted": exhausted, "message": ""}


def _measured_leg(tmp_path: Path, slow: dict[str, dict], name: str = "lib") -> local_ci.Leg:
    """A leg whose modes have run: ``slow`` is mode -> {node id: what the plugin reported}."""
    leg = _leg(tmp_path, name, "zb0")
    leg.slow = {mode: {"mode": mode, "tests": tests} for mode, tests in slow.items()}
    leg.results = [local_ci.StepResult(f"Tests [slow: {mode}]", "ok", 1.0) for mode in slow]
    return leg


def _run_mode(tmp_path: Path, monkeypatch, mode: str, document: dict) -> local_ci.Leg:
    """One mode of the slow command over a leg; the plugin's report is handed in, no pytest runs."""
    leg = _leg(tmp_path)
    leg.logs.mkdir(parents=True)
    step = next(step for step in leg.job.steps if local_ci.is_test_step(step))
    options = local_ci.Options(root=leg.area, clones=tmp_path / "clones", tests=tuple(document["tests"]))
    options.variants = (local_ci.Variant(mode, [f"--slow-runner={mode}"]),)

    def ran(leg, step, options, deadline, variant):
        variant.report.write_text(json.dumps(document), encoding="utf-8")
        return local_ci.StepResult(f"{step.name} [slow: {variant.name}]", "ok", 0.1)

    monkeypatch.setattr(local_ci, "do_run", ran)
    local_ci._run_variants(leg, step, options, time.monotonic() + 60)
    return leg


# ---------------------------------------------------------------- nothing selected

def test_a_repository_with_nothing_selected_is_named_and_not_said_to_hold(tmp_path, monkeypatch, capsys):
    leg = _leg_with_nothing_to_select(tmp_path, monkeypatch)
    code = local_ci.report([leg], leg.dir.parent, True)
    out = capsys.readouterr().out
    assert [(result.name, result.status) for result in leg.results][-1] == ("Tests [slow]", "skipped")
    assert "no timer-dependent tests found" in out
    assert HOLDS not in out  # nothing was selected, so nothing held
    assert NOTHING_IN_APP in out
    assert code == 0 and leg.ok  # the step stays skipped and the leg has passed


def test_the_tests_of_another_repository_are_summed_up_apart_from_the_one_with_nothing_selected(
        tmp_path, monkeypatch, capsys):
    idle = _leg_with_nothing_to_select(tmp_path, monkeypatch)
    held = _measured_leg(tmp_path, {"main": {"tests/test_a.py::test_waits": _info()}})
    local_ci._report_slow([idle, held])
    out = capsys.readouterr().out
    assert NOTHING_IN_APP in out
    assert HOLDS not in out  # that line is for a run in which every repository had tests to slow down
    assert "The tests selected in the other repositories hold in every mode." in out


def test_a_failing_test_is_listed_next_to_the_repository_with_nothing_selected(tmp_path, monkeypatch, capsys):
    idle = _leg_with_nothing_to_select(tmp_path, monkeypatch)
    broken = _measured_leg(tmp_path, {"main": {"tests/test_a.py::test_races": _info("failed")}})
    local_ci._report_slow([idle, broken])
    out = capsys.readouterr().out
    assert "Tests that do not hold on a slow runner:" in out and "tests/test_a.py::test_races" in out
    assert NOTHING_IN_APP in out
    assert HOLDS not in out and "hold in every mode" not in out


def test_every_selected_test_holding_is_said_when_each_repository_had_a_selection(tmp_path, capsys):
    node = "tests/test_a.py::test_waits"
    leg = _measured_leg(tmp_path, {"main": {node: _info()}, "clock": {node: _info(stalls=0, runs=20)}})
    local_ci._report_slow([leg])
    out = capsys.readouterr().out
    assert out.count(HOLDS) == 1
    assert "selected in" not in out and node not in out


@pytest.mark.parametrize("statuses, passed", [
    (["skipped", "skipped"], False), ([], False), (["ok", "skipped"], True), (["ok", "error", "skipped"], False),
], ids=["all-skipped", "no-steps", "ok-then-skipped", "error-in-the-middle"])
def test_a_leg_has_passed_only_with_a_step_that_ran_and_none_that_failed(tmp_path, capsys, statuses, passed):
    leg = _leg(tmp_path)
    leg.results = [local_ci.StepResult(f"step {number}", status) for number, status in enumerate(statuses, 1)]
    assert leg.ok is passed
    assert local_ci.report([leg], leg.dir.parent, False) == (0 if passed else 1)


# ---------------------------------------------------------------- passed, but not slowed in full

def test_a_test_that_passed_out_of_stall_budget_is_marked_and_not_said_to_hold(tmp_path, capsys):
    leg = _measured_leg(tmp_path, {"main": {"tests/test_a.py::test_long": _info(stalls=40, exhausted=True)}})
    local_ci._report_slow([leg])
    out = capsys.readouterr().out
    assert HOLDS not in out
    row = next(line for line in out.splitlines() if "tests/test_a.py::test_long" in line)
    assert row.endswith("ok, out of budget")
    assert "the stall budget ran out before the test ended" in out


@pytest.mark.parametrize("mode, marked", [("main", True), ("background", True), ("clock", False), ("load", False)])
def test_a_test_that_passed_without_a_stall_is_marked_in_the_modes_that_add_stalls(tmp_path, capsys, mode, marked):
    leg = _measured_leg(tmp_path, {mode: {"tests/test_a.py::TestCase::test_method": _info(stalls=0)}})
    local_ci._report_slow([leg])
    out = capsys.readouterr().out
    assert ("ok, without a stall" in out) is marked
    assert (HOLDS in out) is not marked


def test_a_mark_stays_in_the_row_of_a_test_that_fails_in_another_mode(tmp_path, capsys):
    node = "tests/test_a.py::test_long"
    leg = _measured_leg(tmp_path, {"main": {node: _info("failed")},
                                   "background": {node: _info(stalls=4, exhausted=True)}})
    local_ci._report_slow([leg])
    out = capsys.readouterr().out
    rows = [line for line in out.splitlines() if node in line]
    assert len(rows) == 1 and "ok, out of budget" in rows[0] and rows[0].endswith("FAIL")  # background, then main
    assert "Tests that do not hold on a slow runner:" in out and "passed without the whole slowdown" not in out


def test_a_skipped_test_and_a_slowed_one_carry_no_mark(tmp_path, capsys):
    leg = _measured_leg(tmp_path, {"main": {"tests/test_a.py::test_elsewhere": _info("skipped", stalls=0, runs=0),
                                            "tests/test_a.py::test_waits": _info(stalls=5)}})
    local_ci._report_slow([leg])
    out = capsys.readouterr().out
    assert HOLDS in out and "without a stall" not in out and "out of budget" not in out


def test_the_step_of_a_mode_counts_the_tests_that_were_not_slowed_in_full(tmp_path, monkeypatch):
    leg = _run_mode(tmp_path, monkeypatch, "main", {"mode": "main", "repeat": 1, "unmatched": [], "tests": {
        "tests/test_a.py::test_long": _info(stalls=40, exhausted=True),
        "tests/test_a.py::TestCase::test_method": _info(stalls=0),
        "tests/test_a.py::test_other_method": _info(stalls=0),
        "tests/test_a.py::test_waits": _info(stalls=7),
        "tests/test_a.py::test_elsewhere": _info("skipped", stalls=0, runs=0),
        "tests/test_a.py::test_races": _info("failed", stalls=0)}})
    # only a test that passed is counted as not slowed in full
    assert leg.results[-1].detail == ("5 of 6 test(s) hold; fail: tests/test_a.py::test_races; 1 out of budget; "
                                      "2 without a stall")
    assert leg.notes == []


def test_the_step_of_a_mode_says_nothing_more_when_every_test_was_slowed(tmp_path, monkeypatch):
    leg = _run_mode(tmp_path, monkeypatch, "clock", {"mode": "clock", "repeat": 20, "unmatched": [], "tests": {
        "tests/test_a.py::test_waits": _info(stalls=0, runs=20),
        "tests/test_a.py::test_races": _info("failed", stalls=0, runs=20)}})
    assert leg.results[-1].detail == "1 of 2 test(s) hold; fail: tests/test_a.py::test_races"
    assert leg.notes == []


def test_a_test_repeated_fewer_times_than_asked_is_noted(tmp_path, monkeypatch):
    leg = _run_mode(tmp_path, monkeypatch, "clock", {"mode": "clock", "repeat": 20, "unmatched": [], "tests": {
        "tests/test_a.py::test_waits": _info(stalls=0, runs=20),
        "tests/test_a.py::TestCase::test_method": _info(stalls=0, runs=1),
        "tests/test_a.py::TestCase::test_other": _info(stalls=0, runs=1),
        "tests/test_a.py::test_elsewhere": _info("skipped", stalls=0, runs=0)}})
    assert leg.notes == ["app py3.13, clock: 2 test(s) ran fewer than 20 times "
                         "(tests/test_a.py::TestCase::test_method and 1 more)"]
    assert leg.results[-1].detail == "4 of 4 test(s) hold"
