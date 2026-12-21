"""Tests for three promises of tg_common.tools.local_ci that had no test of their own: a step the
tool refuses fails its leg and names the reason, an interrupted run exits with 130 whatever its
report says, and the timers command lists only the files git tracks."""
import argparse
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci

VERSION = "%d.%d" % sys.version_info[:2]
TIMED = '''
import threading


def test_waits_for_a_short_timer():
    fired = threading.Event()
    timer = threading.Timer(0.05, fired.set)
    timer.start()
    assert fired.wait(20)
'''


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=cwd, env=env,
                   check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def _leg(tmp_path: Path, job: local_ci.Job) -> local_ci.Leg:
    root = tmp_path / "root"
    repo = local_ci.Repo(tmp_path / "clones" / "app", "app", "someone/app")
    leg = local_ci.Leg(repo, job, VERSION, root / "runs" / "20261214-000000-1" / "app-py", f"app py{VERSION}",
                       root, "zc0")
    leg.python, leg.python_full = Path(sys.executable), "%d.%d.%d" % sys.version_info[:3]
    return leg


def _job() -> local_ci.Job:
    steps = (local_ci.Step(1, "Fetch the shared package", "checkout", repository="someone/shared", path="shared"),
             local_ci.Step(2, "Run actions/setup-python@v7", "setup-python", python_version=VERSION),
             local_ci.Step(3, "Tests", "run", run="python -m pytest tests/ -q", shell="bash"))
    return local_ci.Job("test", "ubuntu-latest", "linux", (VERSION,), steps, 5.0)


def test_a_step_the_tool_refuses_fails_the_leg_and_names_the_reason(tmp_path, capsys):
    shared = tmp_path / "clones" / "shared"
    shared.mkdir(parents=True)
    _git(shared, "init", "--quiet")
    _git(shared, "remote", "add", "origin", "https://example.invalid/other/shared.git")
    leg = _leg(tmp_path, _job())
    local_ci.run_leg(leg, local_ci.Options(root=leg.area, clones=tmp_path / "clones"))
    assert [(result.name, result.status) for result in leg.results] == [
        ("Fetch the shared package", "error"), ("Run actions/setup-python@v7", "skipped"), ("Tests", "skipped")]
    assert not leg.ok and local_ci.report([leg], leg.dir.parent, False) == 1
    assert "origin is other/shared, the workflow wants someone/shared" in capsys.readouterr().out


@pytest.mark.parametrize("status, reported", [("ok", 0), ("FAIL", 1)], ids=["every-leg-passed", "a-leg-failed"])
def test_an_interrupted_run_exits_with_130_whatever_its_report_says(tmp_path, monkeypatch, capsys, status, reported):
    leg = _leg(tmp_path, _job())
    monkeypatch.setattr(local_ci, "_ABORT", threading.Event())  # the tool's own flag stays down for other tests

    def interrupted(leg, options):
        leg.results.append(local_ci.StepResult("Tests", status, 0.1))
        raise KeyboardInterrupt  # what waiting for the legs gets when the run is interrupted

    report, codes = local_ci.report, []
    monkeypatch.setattr(local_ci, "run_leg", interrupted)
    monkeypatch.setattr(local_ci, "report", lambda *args: codes.append(report(*args)) or codes[-1])
    options = local_ci.Options(root=leg.area, clones=tmp_path / "clones")
    code = local_ci._run_legs(argparse.Namespace(jobs=1), options, [leg], leg.dir.parent)
    assert codes == [reported]  # the report itself tells a passed run from a failed one
    assert code == 130 and local_ci._ABORT.is_set()
    assert "interrupted" in capsys.readouterr().out


def test_the_timers_command_lists_only_the_files_git_tracks(tmp_path, capsys):
    clones = tmp_path / "clones"
    app = clones / "app"
    (app / "tests").mkdir(parents=True)
    (app / "tests" / "test_tracked.py").write_text(TIMED, encoding="utf-8")
    _git(app, "init", "--quiet", "--initial-branch=main")
    _git(app, "add", "--all")
    _git(app, "commit", "--quiet", "-m", "first")
    (app / "tests" / "test_untracked.py").write_text(TIMED, encoding="utf-8")
    listing = tmp_path / "timers.json"
    assert local_ci.main(["timers", "app", "--clones", str(clones), "--json", str(listing)]) == 0
    captured = capsys.readouterr()
    places = json.loads(listing.read_text(encoding="utf-8"))
    assert places and {place["file"] for place in places} == {"tests/test_tracked.py"}
    assert "test_tracked.py" in captured.out and "test_untracked" not in captured.out + captured.err
    assert f"app: {len(places)} place(s), 1 test(s)" in captured.err
