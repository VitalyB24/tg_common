"""Tests for two refusals of tg_common.tools.local_ci: an interpreter the caller named (--python
VERSION=PATH or the LOCAL_CI_PYTHON_ variable) that is missing or of another version stops the run
instead of giving way to another interpreter, and a root in or below the folder that holds the
clones is refused whether or not the workflow checks out a sibling. Both end with exit code 2."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci

VERSION = "%d.%d" % sys.version_info[:2]
FULL = "%d.%d.%d" % sys.version_info[:3]
VARIABLE = "LOCAL_CI_PYTHON_" + VERSION.replace(".", "_")
OWN_CHECKOUT_ONLY = (
    "on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v7\n"
    f"      - uses: actions/setup-python@v7\n        with:\n          python-version: '{VERSION}'\n"
    "      - run: python -c 1\n")
WITH_A_SIBLING_CHECKOUT = (
    "on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v7\n"
    "        with:\n          path: app\n      - uses: actions/checkout@v7\n        with:\n"
    "          repository: someone/shared\n          path: shared\n"
    f"      - uses: actions/setup-python@v7\n        with:\n          python-version: '{VERSION}'\n"
    "      - run: python -c 1\n")


def _git(cwd: Path, *args: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=cwd, env=env,
                   check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)


def _make_repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "--quiet", "--initial-branch=main")
    for rel, text in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    _git(path, "add", "--all")
    _git(path, "commit", "--quiet", "-m", "first")
    return path


@pytest.fixture
def no_other_interpreters(monkeypatch):
    """Nothing but the arguments of the test names an interpreter, and none is found on PATH."""
    monkeypatch.delenv(VARIABLE, raising=False)
    monkeypatch.delenv("LOCAL_CI_PYTHON_2_6", raising=False)
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: None)


# ---------------------------------------------------------------- a named interpreter

@pytest.mark.parametrize("how", ["argument", "variable"])
@pytest.mark.parametrize("fault", ["missing-file", "another-version"])
def test_a_named_interpreter_that_cannot_be_used_is_refused_not_replaced(
        tmp_path, monkeypatch, no_other_interpreters, how, fault):
    version = VERSION if fault == "missing-file" else "2.6"
    path = str(tmp_path / "gone" / "python.exe") if fault == "missing-file" else sys.executable
    variable = "LOCAL_CI_PYTHON_" + version.replace(".", "_")
    explicit = {}
    if how == "argument":
        explicit[version] = path
    else:
        monkeypatch.setenv(variable, path)
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.find_python(version, tmp_path, explicit)
    text = str(caught.value)
    assert ("is not a file" if fault == "missing-file" else "is not a working Python 2.6") in text
    assert text.startswith(f"--python {version}: " if how == "argument" else f"{variable}: ")


def test_an_interpreter_that_was_not_named_is_looked_for_as_before(tmp_path, monkeypatch, no_other_interpreters):
    running = (Path(sys.executable), FULL)
    broken = tmp_path / "python" / (VERSION + ".0") / "python.exe"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"")
    assert local_ci.find_python(VERSION, tmp_path, {}) == running  # one that is merely found and broken is skipped
    assert local_ci.find_python("2.6", tmp_path, {}) is None  # nothing found is an answer, not a refusal


def test_a_named_interpreter_that_works_is_taken_and_the_argument_is_asked_first(
        tmp_path, monkeypatch, no_other_interpreters):
    running = (Path(sys.executable), FULL)
    assert local_ci.find_python(VERSION, tmp_path, {VERSION: sys.executable}) == running
    monkeypatch.setenv(VARIABLE, sys.executable)
    assert local_ci.find_python(VERSION, tmp_path, {}) == running
    monkeypatch.setenv(VARIABLE, str(tmp_path / "gone" / "python.exe"))
    assert local_ci.find_python(VERSION, tmp_path, {VERSION: sys.executable}) == running


@pytest.mark.parametrize("how", ["argument", "variable"])
def test_a_run_with_a_named_interpreter_that_is_missing_does_not_start(
        tmp_path, monkeypatch, capsys, no_other_interpreters, how):
    clones = tmp_path / "clones"
    _make_repo(clones / "app", {local_ci.WORKFLOW: OWN_CHECKOUT_ONLY})
    gone = str(tmp_path / "gone" / "python.exe")
    argv = ["run", "app", "--clones", str(clones), "--root", str(tmp_path / "ci-root"), "--plan"]
    if how == "argument":
        argv += ["--python", f"{VERSION}={gone}"]
    else:
        monkeypatch.setenv(VARIABLE, gone)
    assert local_ci.main(argv) == 2
    captured = capsys.readouterr()
    assert "is not a file; a named interpreter is never replaced by another one" in captured.err
    assert (f"local_ci: --python {VERSION}: " if how == "argument" else f"local_ci: {VARIABLE}: ") in captured.err
    assert "workspace" not in captured.out  # no plan was printed


# ---------------------------------------------------------------- the root and the folder of the clones

@pytest.fixture
def app(tmp_path) -> local_ci.Repo:
    (tmp_path / "clones" / "shared").mkdir(parents=True)
    return local_ci.repo_at(_make_repo(tmp_path / "clones" / "app", {"a.txt": "a\n"}))


@pytest.mark.parametrize("siblings", [set(), {"shared"}], ids=["own-checkout-only", "with-a-sibling-checkout"])
@pytest.mark.parametrize("below", [(), ("ci-root",), ("deep", "er", "ci-root")],
                         ids=["the-folder-itself", "right-below", "deep-below"])
def test_a_root_in_or_below_the_folder_of_the_clones_is_refused_for_either_workflow(tmp_path, app, below, siblings):
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.check_root((tmp_path / "clones").joinpath(*below), [app], siblings)
    assert ("which contains shared" if siblings else "which holds the clone of app") in str(caught.value)


@pytest.mark.parametrize("siblings", [set(), {"shared"}], ids=["own-checkout-only", "with-a-sibling-checkout"])
def test_a_root_next_to_the_folder_of_the_clones_is_accepted_for_either_workflow(tmp_path, app, siblings):
    for good in (tmp_path / "ci-root", tmp_path / "elsewhere" / "ci-root"):
        assert local_ci.check_root(good, [app], siblings) == good.resolve()


@pytest.mark.parametrize("workflow, reason", [
    (OWN_CHECKOUT_ONLY, "which holds the clone of app"), (WITH_A_SIBLING_CHECKOUT, "which contains shared"),
], ids=["own-checkout-only", "with-a-sibling-checkout"])
def test_a_run_with_its_root_below_the_folder_of_the_clones_does_not_start(
        tmp_path, capsys, no_other_interpreters, workflow, reason):
    clones = tmp_path / "clones"
    (clones / "shared").mkdir(parents=True)
    _make_repo(clones / "app", {local_ci.WORKFLOW: workflow})
    assert local_ci.main(["run", "app", "--clones", str(clones), "--root", str(clones / "ci-root"), "--plan"]) == 2
    captured = capsys.readouterr()
    assert reason in captured.err and "workspace" not in captured.out
