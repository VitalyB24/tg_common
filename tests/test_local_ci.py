"""Tests for tg_common.tools.local_ci: reading a workflow file (what is taken from it, what is refused),
choosing repositories, interpreters and the root folder, exporting code from git without touching the
working tree, the environment a step gets, and whole runs of small made-up repositories - a passing
one, a failing step, a step over its time limit, a missing interpreter, a Windows-runner job, and the
slow-runner command."""
import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tools import local_ci

VERSION = "%d.%d" % sys.version_info[:2]
ON_WINDOWS = os.name == "nt"


def _workflow(steps: str, *, runs_on: str = "ubuntu-latest", head: str = "", job: str = "") -> str:
    return (f"name: CI\non:\n  push:\n    branches: [main]\n{textwrap.dedent(head)}jobs:\n  test:\n"
            f"    runs-on: {runs_on}\n{textwrap.indent(textwrap.dedent(job), '    ')}"
            f"    strategy:\n      matrix:\n        python-version: ['3.12', '3.13']\n    steps:\n"
            f"{textwrap.indent(textwrap.dedent(steps), '      ')}")


BASIC = textwrap.dedent("""\
    - uses: actions/checkout@v7
    - uses: actions/setup-python@v7
      with:
        python-version: ${{ matrix.python-version }}
    """)


def _job(steps: str = "", **kwargs) -> local_ci.Job:
    return local_ci.parse_workflow(_workflow(BASIC + textwrap.dedent(steps), **kwargs), "ci.yml")[0]


def _refused(text: str) -> str:
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.parse_workflow(text, "ci.yml")
    return str(caught.value)


# ---------------------------------------------------------------- reading a workflow

def test_a_workflow_gives_its_versions_steps_and_layout():
    job = local_ci.parse_workflow(_workflow("""
        - uses: actions/checkout@v7
          with:
            path: app
        - name: Fetch the shared package
          uses: actions/checkout@v7
          with:
            repository: someone/shared
            path: shared
            token: ${{ secrets.SHARED_READ }}
        - uses: actions/setup-python@v7
          with:
            python-version: ${{ matrix.python-version }}
        - name: Tests
          env:
            TOKEN: fake
          run: python -m pytest tests/ -q --basetemp="${{ runner.temp }}\\\\base"
        - name: Done
          shell: bash
          working-directory: shared
          timeout-minutes: 2
          run: test -s report.xml
        """, runs_on="windows-latest", head="defaults:\n  run:\n    working-directory: app\n",
        job="timeout-minutes: 7\n"), "ci.yml")[0]
    assert (job.job_id, job.os_family, job.versions, job.timeout_min) == ("test", "windows", ("3.12", "3.13"), 7.0)
    kinds = [(step.number, step.kind, step.name) for step in job.steps]
    assert kinds == [(1, "checkout", "Run actions/checkout@v7"), (2, "checkout", "Fetch the shared package"),
                     (3, "setup-python", "Run actions/setup-python@v7"), (4, "run", "Tests"), (5, "run", "Done")]
    assert (job.steps[0].repository, job.steps[0].path) == ("", "app")
    assert (job.steps[1].repository, job.steps[1].path) == ("someone/shared", "shared")
    tests, done = job.steps[3], job.steps[4]
    assert (tests.shell, tests.shell_explicit, tests.workdir, tests.env) == ("pwsh", False, "app", {"TOKEN": "fake"})
    assert (done.shell, done.shell_explicit, done.workdir, done.timeout_min) == ("bash", True, "shared", 2.0)
    assert local_ci.is_test_step(tests) and not local_ci.is_test_step(done)


def test_the_runner_decides_the_default_shell_and_time_limit():
    job = _job("- run: echo hi\n")
    assert (job.os_family, job.timeout_min) == ("linux", local_ci.DEFAULT_JOB_TIMEOUT_MIN)
    assert (job.steps[2].shell, job.steps[2].shell_explicit, job.steps[2].name) == ("bash", False, "Run echo hi")
    named = _job("- run: echo hi\n", head="defaults:\n  run:\n    shell: bash\n")
    assert named.steps[2].shell_explicit is True


def test_environment_is_merged_workflow_then_job_then_step():
    job = _job("""
        - run: echo hi
          env:
            A: step
            FLAG: true
            COUNT: 3
            EMPTY:
        """, head="env:\n  A: workflow\n  B: workflow\n  C: workflow\n", job="env:\n  B: job\n")
    assert job.steps[2].env == {"A": "step", "B": "job", "C": "workflow", "FLAG": "true", "COUNT": "3", "EMPTY": ""}


def test_a_literal_version_stands_in_for_a_matrix():
    text = ("on: push\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v7\n"
            "      - uses: actions/setup-python@v7\n        with:\n          python-version: '3.12'\n")
    assert local_ci.parse_workflow(text, "ci.yml")[0].versions == ("3.12",)
    assert "matrix lists none" in _refused(text.replace("'3.12'", "${{ matrix.python-version }}"))


@pytest.mark.parametrize("text, reason", [
    (_workflow(BASIC + "- uses: actions/cache@v4\n"), "action 'actions/cache@v4' is not supported"),
    (_workflow(BASIC + "- run: echo hi\n  if: always()\n"), "unsupported key(s) if"),
    (_workflow(BASIC + "- run: echo hi\n  continue-on-error: true\n"), "unsupported key(s) continue-on-error"),
    (_workflow(BASIC + "- run: echo ${{ github.sha }}\n"), "expression ${{ github.sha }} is not supported"),
    (_workflow(BASIC + "- run: echo ${{ secrets.TOKEN }}\n"), "expression ${{ secrets.TOKEN }} is not supported"),
    (_workflow(BASIC + "- run: echo hi\n  shell: cmd\n"), "shell 'cmd' is not supported"),
    (_workflow(BASIC + "- run: echo hi\n  working-directory: ../out\n"), "must be a relative path inside"),
    (_workflow(BASIC + "- run: echo hi\n  uses: actions/checkout@v7\n"), "either uses or run"),
    (_workflow(BASIC + "- name: nothing\n"), "neither uses nor run"),
    (_workflow(BASIC, runs_on="macos-latest"), "runs-on 'macos-latest' is not supported"),
    (_workflow(BASIC, runs_on="[self-hosted, linux]"), "runs-on must be a single runner label"),
    (_workflow(BASIC, job="services:\n  db:\n    image: postgres\n"), "unsupported key(s) services"),
    (_workflow(BASIC, job="needs: build\n"), "unsupported key(s) needs"),
    (_workflow(BASIC, head="unknown-top: 1\n"), "unsupported key(s) unknown-top"),
    (_workflow(BASIC).replace("python-version: ['3.12', '3.13']", "os: [a, b]"), "unsupported key(s) os"),
    (_workflow("- uses: actions/checkout@v7\n- run: echo early\n" + BASIC), "a run step before actions/setup-python"),
    (_workflow("- uses: actions/checkout@v7\n"), "no actions/setup-python step"),
    (_workflow("- uses: actions/setup-python@v7\n  with:\n    python-version: '3.12'\n"), "no actions/checkout"),
    (_workflow("- uses: actions/checkout@v7\n  with:\n    ref: main\n" + BASIC), "unsupported key(s) ref"),
    (_workflow("- uses: actions/checkout@v7\n  with:\n    path: /abs\n" + BASIC), "must be a relative path inside"),
    (_workflow("- uses: actions/checkout@v7\n- uses: actions/setup-python@v7\n"), "without python-version"),
    ("jobs: {}\n", "no jobs"),
    ("- just\n- a list\n", "not a workflow"),
    ("jobs: [unclosed\n", "not valid YAML"),
    ("jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps: []\n", "no steps"),
])
def test_what_cannot_be_reproduced_is_refused_not_skipped(text, reason):
    assert reason in _refused(text)


@pytest.mark.parametrize("script, yes", [
    ("python -m pytest tests/ -q", True), ("pytest", True), ("  pytest -q", True),
    ("python3.12 -m pytest", True), ('"C:\\py\\python.exe" -m pytest tests', True),
    ("echo start\npytest tests", True), ("cd app && pytest", True),
    ("python -m pip install pytest ruff", False), ("python tools/check.py", False),
    ("python -m pytest_helper", False), ("echo pytest", False)])
def test_the_test_step_is_the_one_that_runs_pytest(script, yes):
    assert local_ci.is_test_step(local_ci.Step(1, "x", "run", run=script)) is yes


def test_expressions_are_replaced_by_the_legs_values():
    values = {"matrix.python-version": "3.12", "runner.temp": "/tmp/t"}
    assert local_ci.expand("py${{ matrix.python-version }} in ${{runner.temp}}", values) == "py3.12 in /tmp/t"


# ---------------------------------------------------------------- arguments, interpreters, root

def test_python_arguments_select_versions_and_name_interpreters():
    assert local_ci.parse_python_args(["3.12", "3.13=/opt/py313", "3.12"]) == (["3.12", "3.13"],
                                                                              {"3.13": "/opt/py313"})
    assert local_ci.parse_python_args([]) == ([], {})
    for bad in ("3", "3.12.1", "py3.12", "=x"):
        with pytest.raises(local_ci.LocalCIError):
            local_ci.parse_python_args([bad])


def test_an_interpreter_is_looked_for_in_a_fixed_order_and_a_named_one_is_never_replaced(tmp_path, monkeypatch):
    def fake(folder: str) -> Path:
        exe = tmp_path / folder / "python.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        return exe

    stored_old = fake("root/python/3.12.9/tools")
    stored_new = fake("root/python/3.12.10/tools")
    fake("root/python/3.13.1/tools")
    named, given = fake("named"), fake("given")
    monkeypatch.setattr(local_ci, "_probe_python", lambda exe, version: "3.12.7" if Path(exe).is_file() else None)
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: None)
    monkeypatch.delenv("LOCAL_CI_PYTHON_3_12", raising=False)
    root = tmp_path / "root"
    assert local_ci.find_python("3.12", root, {})[0] == stored_new  # 3.12.10 is newer than 3.12.9
    stored_new.unlink()
    assert local_ci.find_python("3.12", root, {})[0] == stored_old
    monkeypatch.setenv("LOCAL_CI_PYTHON_3_12", str(named))
    assert local_ci.find_python("3.12", root, {})[0] == named
    assert local_ci.find_python("3.12", root, {"3.12": str(given)}) == (given, "3.12.7")
    with pytest.raises(local_ci.LocalCIError, match="is not a file"):
        local_ci.find_python("3.12", root, {"3.12": str(tmp_path / "missing.exe")})


def test_the_running_interpreter_is_the_last_resort_and_a_wrong_version_is_no_match(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCAL_CI_PYTHON_" + VERSION.replace(".", "_"), raising=False)
    monkeypatch.setattr(local_ci.shutil, "which", lambda name: None)
    found = local_ci.find_python(VERSION, tmp_path, {})
    assert found is not None and found[1] == "%d.%d.%d" % sys.version_info[:3]
    monkeypatch.delenv("LOCAL_CI_PYTHON_2_6", raising=False)
    assert local_ci.find_python("2.6", tmp_path, {}) is None
    with pytest.raises(local_ci.LocalCIError, match="is not a working Python 2.6"):
        local_ci.find_python("2.6", tmp_path, {"2.6": sys.executable})
    assert local_ci._probe_python(tmp_path / "nothing-here", VERSION) is None


def test_the_root_folder_comes_from_the_argument_the_variable_or_a_default(tmp_path, monkeypatch):
    monkeypatch.setenv(local_ci.ROOT_ENV, str(tmp_path / "from-env"))
    assert local_ci.default_root(tmp_path) == tmp_path / "from-env"
    monkeypatch.delenv(local_ci.ROOT_ENV)
    fallback = local_ci.default_root(tmp_path)
    assert fallback.name == "local-ci" and (fallback.parent == Path(tmp_path.anchor) if ON_WINDOWS
                                            else fallback == Path("/var/tmp/local-ci"))


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    done = subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args], cwd=cwd,
                          env=env, check=True, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return done.stdout.strip()


def _make_repo(path: Path, files: dict[str, str], origin: str = "") -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "--quiet", "--initial-branch=main")
    for rel, text in files.items():
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    _git(path, "add", "--all")
    _git(path, "commit", "--quiet", "-m", "first")
    if origin:
        _git(path, "remote", "add", "origin", origin)
    return path


def test_the_root_must_be_outside_the_repositories_and_away_from_the_other_clones(tmp_path):
    repo = local_ci.repo_at(_make_repo(tmp_path / "clones" / "app", {"a.txt": "a\n"}))
    (tmp_path / "clones" / "shared").mkdir()
    good = tmp_path / "elsewhere" / "ci-root"
    assert local_ci.check_root(good, [repo], {"shared"}) == good.resolve()
    with pytest.raises(local_ci.LocalCIError, match="which holds the clone of app"):
        local_ci.check_root(tmp_path / "clones" / "ci-root", [repo], set())
    for bad, reason in ((repo.path / "ci-root", "inside the repository"),
                        (tmp_path / "clones" / "ci-root", "which contains shared"),
                        (tmp_path / "clones" / "deep" / "er" / "ci-root", "which contains shared")):
        with pytest.raises(local_ci.LocalCIError) as caught:
            local_ci.check_root(bad, [repo], {"shared"})
        assert reason in str(caught.value)
    other = _make_repo(tmp_path / "unrelated", {"a.txt": "a\n"})
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.check_root(other / "ci-root", [repo], set())
    assert "inside a git working tree" in str(caught.value)


def test_repositories_are_given_by_path_by_name_by_the_current_folder_or_all(tmp_path, monkeypatch):
    clones = tmp_path / "clones"
    workflow = {local_ci.WORKFLOW: "jobs: {}\n", "pkg/x.txt": "x\n"}
    one = _make_repo(clones / "one", workflow, origin="https://example.invalid/someone/one.git")
    two = _make_repo(clones / "two", workflow, origin="git@example.invalid:someone/two")
    _make_repo(clones / "no-workflow", {"a.txt": "a\n"})
    (clones / "not-a-repo" / ".github" / "workflows").mkdir(parents=True)
    (clones / "not-a-repo" / local_ci.WORKFLOW).write_text("jobs: {}\n", encoding="utf-8")

    def names(specs, take_all=False):
        return [(repo.name, repo.slug) for repo in local_ci.resolve_repos(specs, take_all, clones, local_ci.WORKFLOW)]

    assert names(["one"]) == [("one", "someone/one")]
    assert names([str(two), "one", "one"]) == [("two", "someone/two"), ("one", "someone/one")]
    assert names([], take_all=True) == [("one", "someone/one"), ("two", "someone/two")]
    monkeypatch.chdir(one / "pkg")
    assert names([]) == [("one", "someone/one")]
    for specs, take_all, reason in ((["one"], True, "not both"), (["nowhere"], False, "no such folder"),
                                    ([str(clones)], False, "not a git repository")):
        with pytest.raises(local_ci.LocalCIError) as caught:
            local_ci.resolve_repos(specs, take_all, clones, local_ci.WORKFLOW)
        assert reason in str(caught.value)
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.resolve_repos([], True, tmp_path / "clones" / "one", local_ci.WORKFLOW)
    assert "no clone with" in str(caught.value)


def test_another_repository_is_taken_from_the_clone_next_door_and_must_be_the_right_one(tmp_path):
    clones = tmp_path / "clones"
    _make_repo(clones / "shared", {"a.txt": "a\n"}, origin="https://example.invalid/Someone/Shared.git")
    _make_repo(clones / "local-only", {"a.txt": "a\n"})
    assert local_ci.sibling_clone("someone/shared", clones).name == "shared"
    assert local_ci.sibling_clone("anyone/local-only", clones).slug == ""  # no origin: nothing to compare
    for repository, reason in (("someone/absent", "there is no clone at"), ("other/shared", "origin is")):
        with pytest.raises(local_ci.LocalCIError) as caught:
            local_ci.sibling_clone(repository, clones)
        assert reason in str(caught.value)


# ---------------------------------------------------------------- exporting code

@pytest.fixture
def edited(tmp_path) -> Path:
    """A repository with one commit, then: a tracked file edited, a new file staged, a file untracked."""
    repo = _make_repo(tmp_path / "src", {"tracked.txt": "committed\n", "sub/kept.txt": "kept\n",
                                         local_ci.WORKFLOW: "jobs: {}\n"})
    (repo / "tracked.txt").write_bytes(b"edited\n")
    (repo / "staged.txt").write_bytes(b"staged\n")
    _git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_bytes(b"untracked\n")
    return repo


def _tree(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*"))
            if path.is_file() and ".git" not in path.relative_to(folder).parts}


@pytest.mark.parametrize("source, tracked, staged", [
    ("index", b"committed\n", True), ("worktree", b"edited\n", True), ("HEAD", b"committed\n", False)])
def test_export_takes_the_asked_state_and_leaves_the_repository_alone(edited, tmp_path, source, tracked, staged):
    before = (_git(edited, "status", "--porcelain"), _git(edited, "rev-parse", "HEAD"), _tree(edited))
    dest = tmp_path / "out"
    what = local_ci.export_tree(edited, dest, source, False, tmp_path / "scratch")
    files = _tree(dest)
    assert files["tracked.txt"] == tracked and files["sub/kept.txt"] == b"kept\n"
    assert ("staged.txt" in files) is staged and "untracked.txt" not in files
    assert what.startswith({"index": "index (", "worktree": "working tree (", "HEAD": "HEAD ("}[source])
    assert ("staged changes" in what) is (source == "index")
    assert (_git(edited, "status", "--porcelain"), _git(edited, "rev-parse", "HEAD"), _tree(edited)) == before


def test_export_of_a_commit_an_unknown_one_and_the_line_endings_of_the_runner(edited, tmp_path):
    first = _git(edited, "rev-parse", "--short", "HEAD")
    _git(edited, "commit", "--quiet", "-m", "second")  # commits staged.txt
    old = tmp_path / "old"
    assert local_ci.export_tree(edited, old, first, False, tmp_path / "scratch") == first
    assert "staged.txt" not in _tree(old)
    with pytest.raises(local_ci.LocalCIError) as caught:
        local_ci.export_tree(edited, tmp_path / "none", "no-such-commit", False, tmp_path / "scratch")
    assert "is not a commit" in str(caught.value)
    windows = tmp_path / "windows"
    local_ci.export_tree(edited, windows, "HEAD", True, tmp_path / "scratch")
    assert _tree(windows)["sub/kept.txt"] == b"kept\r\n" and _tree(old)["sub/kept.txt"] == b"kept\n"


def test_an_exported_tree_becomes_a_repository_that_knows_its_files(edited, tmp_path):
    dest = tmp_path / "out"
    local_ci.export_tree(edited, dest, "index", False, tmp_path / "scratch")
    local_ci.make_repository(dest, False, "someone/app", tmp_path / "scratch")
    assert _git(dest, "ls-files").splitlines() == [local_ci.WORKFLOW, "staged.txt", "sub/kept.txt", "tracked.txt"]
    assert _git(dest, "status", "--porcelain") == ""
    assert _git(dest, "remote", "get-url", "origin") == "https://github.com/someone/app"
    assert _git(dest, "log", "--format=%s") == "local CI snapshot"


def test_the_workflow_is_read_from_the_same_state_as_the_code(edited):
    repo = local_ci.repo_at(edited)
    (edited / local_ci.WORKFLOW).write_text("jobs: {changed: 1}\n", encoding="utf-8")
    assert local_ci.read_workflow(repo, "index", local_ci.WORKFLOW) == "jobs: {}\n"
    assert local_ci.read_workflow(repo, "HEAD", local_ci.WORKFLOW) == "jobs: {}\n"
    assert local_ci.read_workflow(repo, "worktree", local_ci.WORKFLOW) == "jobs: {changed: 1}\n"
    for source, name in (("index", "missing.yml"), ("HEAD", "missing.yml"), ("worktree", "missing.yml")):
        with pytest.raises(local_ci.LocalCIError):
            local_ci.read_workflow(repo, source, name)


def test_notes_name_what_stays_out_of_the_run(edited):
    repo = local_ci.repo_at(edited)
    assert local_ci.tree_notes(repo, "index", True) == [
        "src: 1 unstaged change(s) and 1 untracked file(s) in the working tree are not part of this run"]
    assert local_ci.tree_notes(repo, "HEAD", True) == []


# ---------------------------------------------------------------- the environment of a step

def _leg(tmp_path: Path) -> local_ci.Leg:
    repo = local_ci.Repo(tmp_path / "clones" / "app", "app", "someone/app")
    return local_ci.Leg(repo, _job(), "3.12", tmp_path / "root" / "runs" / "r" / "app-py3-12", "app py3.12",
                        tmp_path / "root", "ab0")


def test_the_folders_a_step_works_in_have_short_names(tmp_path):
    leg, root = _leg(tmp_path), tmp_path / "root"
    assert (leg.workspace, leg.home, leg.runner_temp, leg.venv) == (
        root / "w" / "ab0" / "app", root / "h" / "ab0", root / "t" / "ab0", root / "v" / "ab0")
    assert leg.logs == leg.dir / "logs" and leg.folders["workspace"] == root / "w" / "ab0"
    assert [local_ci._base36(number) for number in (0, 9, 10, 35, 36, 36 ** 3 - 1)] == ["0", "9", "a", "z", "10", "zzz"]
    first = local_ci.run_token(root)
    assert len(first) == 3 and first.isalnum() and (root / "h" / (first + "-")).is_dir()  # reserved
    second = local_ci.run_token(root)  # a run started at the same moment gets another name
    assert second != first
    local_ci.remove_tree(root / "h" / (first + "-"))
    (root / "w" / (first + "0")).mkdir(parents=True)  # a folder that an earlier run left behind
    assert local_ci.run_token(root) not in (first, second)


def test_a_step_gets_an_environment_built_from_scratch(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCAL_CI_TEST_LEAK", "host-secret")
    monkeypatch.setenv("LOCAL_CI_TEST_PROXY", "http://proxy.invalid")
    leg = _leg(tmp_path)
    options = local_ci.Options(root=tmp_path / "root", clones=tmp_path / "clones")
    env = leg.base_env(options)
    assert "LOCAL_CI_TEST_LEAK" not in env and "LOCAL_CI_TEST_PROXY" not in env
    assert env["PATH"].split(os.pathsep)[0] == str(leg.venv_bin)
    assert (env["CI"], env["GITHUB_ACTIONS"], env["GITHUB_REPOSITORY"], env["GITHUB_JOB"]) == (
        "true", "true", "someone/app", "test")
    assert env["GITHUB_WORKSPACE"] == str(leg.workspace) and env["RUNNER_TEMP"] == str(leg.runner_temp)
    assert env["PIP_CACHE_DIR"] == str(tmp_path / "root" / "cache" / "pip")
    home = Path(env["HOME"])
    assert home == leg.home == tmp_path / "root" / "h" / "ab0"
    temp = Path(env["TEMP"] if ON_WINDOWS else env["TMPDIR"])
    assert temp.is_dir() and home in temp.parents
    if ON_WINDOWS:
        assert env["USERPROFILE"] == str(home) and env["HOMEDRIVE"] + env["HOMEPATH"] == str(home)
        assert Path(env["APPDATA"]).is_dir() and "SYSTEMROOT" in env
    passed = leg.base_env(local_ci.Options(root=tmp_path, clones=tmp_path, pass_env=("LOCAL_CI_TEST_PROXY", "NOPE")))
    assert passed["LOCAL_CI_TEST_PROXY"] == "http://proxy.invalid" and "NOPE" not in passed


# ---------------------------------------------------------------- reporting and tidying up

def test_passed_legs_are_tidied_failed_ones_are_kept(tmp_path):
    options = local_ci.Options(root=tmp_path, clones=tmp_path)

    def leg_with(status: str, token: str) -> local_ci.Leg:
        leg = _leg(tmp_path)
        leg.area, leg.token, leg.dir = tmp_path, token, tmp_path / "runs" / "r" / token
        for folder in (leg.workspace, leg.home, leg.runner_temp, leg.venv, leg.logs, leg.dir / "_steps"):
            folder.mkdir(parents=True)
        leg.results = [local_ci.StepResult("a", "ok"), local_ci.StepResult("b", status)]
        return leg

    def left(leg: local_ci.Leg) -> list[bool]:
        return [folder.exists() for folder in (*leg.folders.values(), leg.dir / "_steps", leg.logs)]

    good, bad, kept = leg_with("ok", "good"), leg_with("FAIL", "bad"), leg_with("ok", "kept")
    local_ci.clean_leg(good, options)
    local_ci.clean_leg(bad, options)
    local_ci.clean_leg(kept, local_ci.Options(root=tmp_path, clones=tmp_path, keep=True))
    assert left(good) == [False, False, False, False, False, True]  # only the logs stay
    assert left(bad) == [True] * 6 and left(kept) == [True] * 6
    assert good.ok and kept.ok and not bad.ok and not _leg(tmp_path).ok


def test_old_runs_are_pruned_and_foreign_folders_are_not(tmp_path):
    runs = tmp_path / "runs"
    for number, name in enumerate(("20260101-000001-1", "20260101-000002-1", "20260101-000003-1",
                                   "20260101-000004-1"), 1):
        (runs / name).mkdir(parents=True)
        (runs / name / local_ci.RUN_MARKER).write_text(json.dumps([f"aa{number}", "../outside"]), encoding="utf-8")
        for letter in "whtv":
            (tmp_path / letter / f"aa{number}").mkdir(parents=True)
    (runs / "20260101-000000-1").mkdir()  # an older run whose marker is empty: nothing of its own to drop
    (runs / "20260101-000000-1" / local_ci.RUN_MARKER).touch()
    (runs / "00-not-a-run").mkdir()
    (runs / "00-not-a-run" / "keep.txt").touch()
    (tmp_path / "outside").mkdir()
    local_ci.prune(tmp_path, 3, runs / "20260101-000004-1")
    assert sorted(p.name for p in runs.iterdir()) == ["00-not-a-run", "20260101-000002-1", "20260101-000003-1",
                                                      "20260101-000004-1"]
    assert [sorted(p.name for p in (tmp_path / letter).iterdir()) for letter in "whtv"] == [["aa2", "aa3", "aa4"]] * 4
    assert (tmp_path / "outside").is_dir()
    local_ci.prune(tmp_path / "no-such-root", 3, runs)


def test_the_report_is_one_table_with_grouped_notes_and_an_exit_code(tmp_path, capsys):
    first, second = _leg(tmp_path), _leg(tmp_path)
    first.python_full, second.python_full, second.label = "3.12.10", "3.13.17", "app py3.13"
    log = tmp_path / "tests.log"
    log.write_text("line one\nline two\n1 failed, 2 passed in 0.50s\n", encoding="utf-8")
    first.results = [local_ci.StepResult("Tests", "ok", 1.25, "3 passed in 0.40s")]
    second.results = [local_ci.StepResult("Tests", "FAIL", 2.0, "1 failed, 2 passed in 0.50s", log),
                      local_ci.StepResult("After", "skipped")]
    first.packages = second.packages = "ruff 2 (here 1)"
    first.notes, second.notes = ["shared: note"], ["shared: note"]
    assert local_ci.report([first, second], tmp_path, False) == 1
    out = capsys.readouterr().out
    assert "repository  python   step   result   time  detail" in out
    assert "app         3.12.10  Tests  ok       1.2s  3 passed in 0.40s" in out
    assert "app         3.13.17  After  skipped" in out
    assert out.count("shared: note") == 1
    assert "app py3.12, app py3.13: installed in other versions than the interpreter running this tool has: " \
           "ruff 2 (here 1)" in out
    assert "--- app py3.13: Tests (FAIL); the end of" in out and "line two" in out
    assert "1 of 2 leg(s) passed." in out
    second.results = [local_ci.StepResult("Tests", "ok", 2.0)]
    assert local_ci.report([first, second], tmp_path, False) == 0


# ---------------------------------------------------------------- whole runs

PROBE = '''
import json, os, sys
from pathlib import Path

here = Path.cwd()
facts = {
    "env": dict(os.environ), "cwd": str(here), "in_venv": sys.prefix != sys.base_prefix,
    "home": str(Path.home()),
    "untracked": (here / "untracked.txt").exists(),
    "staged": (here / "staged.txt").exists(),
    "tracked": (here / "tracked.txt").read_bytes().decode(),
    "shared": (here.parent / "shared" / "shared.py").exists(),
}
Path(sys.argv[1], "probe.json").write_text(json.dumps(facts), encoding="utf-8")
'''

APP = """
name: CI
on:
  push:
    branches: [main]
env:
  LEVEL: workflow
  SHARED: workflow
defaults:
  run:
    working-directory: app
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    env:
      SHARED: job
    strategy:
      fail-fast: false
      matrix:
        python-version: ["@VERSION@"]
    steps:
      - uses: actions/checkout@v7
        with:
          path: app
      - name: Fetch the shared package
        uses: actions/checkout@v7
        with:
          repository: someone/shared
          path: shared
          token: ${{ secrets.SHARED_READ }}
      - uses: actions/setup-python@v7
        with:
          python-version: ${{ matrix.python-version }}
      - name: Probe
        env:
          STEP_ONLY: py${{ matrix.python-version }}
          SHARED: step
        run: python probe.py "${{ runner.temp }}"
      - name: Git knows the tracked files
        run: git ls-files --error-unmatch probe.py
      - name: The probe wrote its file
        shell: bash
        run: test -s "$RUNNER_TEMP/probe.json"
"""

SIMPLE = """
on: push
jobs:
  test:
    runs-on: @RUNNER@
    strategy:
      matrix:
        python-version: ["@VERSION@"]
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: ${{ matrix.python-version }}
@STEPS@
"""


def _simple(steps: str, runner: str = "ubuntu-latest", version: str = VERSION) -> str:
    return (SIMPLE.replace("@RUNNER@", runner).replace("@VERSION@", version)
            .replace("@STEPS@", textwrap.indent(textwrap.dedent(steps).strip("\n"), "      ")))


class _Run:
    def __init__(self, argv: list[str]):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.code = local_ci.main(argv)
        self.out, self.err = out.getvalue(), err.getvalue()
        table = self.out.split("\nrepository ", 1)[-1]
        self.rows = [line for line in table.splitlines()[2:] if line.strip()]

    def row(self, repo: str, step: str) -> str:
        found = [line for line in self.rows if line.startswith(repo + " ") and f"  {step}  " in line + "  "]
        assert len(found) == 1, (repo, step, self.out, self.err)
        return found[0]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """Five small repositories next to each other and one run over all of them."""
    base = tmp_path_factory.mktemp("local-ci")
    clones, root = base / "clones", base / "ci-root"
    _make_repo(clones / "shared", {"shared.py": "VALUE = 1\n"}, origin="https://example.invalid/someone/shared.git")
    app = _make_repo(clones / "app", {local_ci.WORKFLOW: APP.replace("@VERSION@", VERSION), "probe.py": PROBE,
                                      "tracked.txt": "committed\n"})
    (app / "tracked.txt").write_bytes(b"edited\n")
    (app / "staged.txt").write_bytes(b"staged\n")
    _git(app, "add", "staged.txt")
    (app / "untracked.txt").write_bytes(b"untracked\n")
    _make_repo(clones / "broken", {local_ci.WORKFLOW: _simple("""
        - name: Fails
          run: python -c "import sys; print('boom'); sys.exit(3)"
        - name: Never runs
          run: python -c "print('unreachable')"
        """)})
    _make_repo(clones / "stuck", {local_ci.WORKFLOW: _simple("""
        - name: Hangs
          timeout-minutes: 0.03
          run: python -c "import time; time.sleep(120)"
        """)})
    _make_repo(clones / "future", {local_ci.WORKFLOW: _simple("- run: python -c 1\n", version="3.99")})
    _make_repo(clones / "winapp", {local_ci.WORKFLOW: _simple("""
        - name: Probe
          run: python probe.py "${{ runner.temp }}"
        """, runner="windows-latest"), "probe.py": PROBE, "tracked.txt": "committed\n"})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(local_ci, "VENV_ARGS", ("--without-pip",))
        patch.setenv("LOCAL_CI_PYTHON_" + VERSION.replace(".", "_"), sys.executable)
        patch.setenv("LOCAL_CI_TEST_LEAK", "host-secret")
        patch.delenv(local_ci.CLONES_ENV, raising=False)
        run = _Run(["run", "app", "broken", "stuck", "future", "winapp", "--clones", str(clones),
                    "--root", str(root), "--jobs", "5", "--keep"])
    run.clones, run.root = clones, root
    run.run_dir = next(folder for folder in (root / "runs").iterdir() if folder.is_dir())
    run.legs = {label.split()[0]: {name: Path(path) for name, path in folders.items()}
                for label, folders in json.loads((run.run_dir / "legs.json").read_text(encoding="utf-8")).items()}
    return run


def _probe(world, repo: str) -> dict:
    return json.loads((world.legs[repo]["runner_temp"] / "probe.json").read_text(encoding="utf-8"))


def _leg_dir(repo: str) -> str:
    return f"{repo}-py{VERSION.replace('.', '-')}"


def test_a_run_reports_every_step_of_every_leg(world):
    assert world.code == 1 and world.err == ""
    for step in ("Run actions/checkout@v7", "Fetch the shared package", "Run actions/setup-python@v7", "Probe",
                 "Git knows the tracked files", "The probe wrote its file"):
        assert " ok " in world.row("app", step)
    assert "app: index (" in world.row("app", "Run actions/checkout@v7")
    assert "shared: index (" in world.row("app", "Fetch the shared package")
    assert f"Python {'%d.%d.%d' % sys.version_info[:3]}, pip none" in world.row("app", "Run actions/setup-python@v7")
    passed = 2 if local_ci.find_powershell("pwsh") else 1  # app, and winapp where a PowerShell exists
    assert f"{passed} of 5 leg(s) passed." in world.out
    assert "app: 1 unstaged change(s) and 1 untracked file(s)" in world.out


def test_a_step_sees_only_the_exported_code_in_the_workflows_layout(world):
    facts = _probe(world, "app")
    workspace = world.legs["app"]["workspace"] / "app"
    assert workspace.parent.parent == world.root / "w"  # <root>/w/<token>/<repository>
    assert Path(facts["cwd"]) == workspace / "app"  # working-directory of the workflow
    assert facts["shared"] and facts["staged"] and not facts["untracked"]
    assert facts["tracked"] == "committed\n"  # the index, not the edited working tree; LF on a Linux runner
    assert facts["in_venv"]


def test_a_step_sees_the_workflows_environment_and_nothing_of_this_machine(world):
    facts = _probe(world, "app")
    env = {key.upper(): value for key, value in facts["env"].items()}
    assert "LOCAL_CI_TEST_LEAK" not in env
    assert (env["LEVEL"], env["SHARED"], env["STEP_ONLY"]) == ("workflow", "step", f"py{VERSION}")
    assert (env["CI"], env["GITHUB_ACTIONS"]) == ("true", "true")
    folders = world.legs["app"]
    assert Path(facts["home"]) == folders["home"] and Path(env["RUNNER_TEMP"]) == folders["runner_temp"]
    assert folders["home"].parent == world.root / "h" and folders["runner_temp"].parent == world.root / "t"


def test_a_failed_step_fails_the_leg_and_skips_the_rest(world):
    assert " FAIL " in world.row("broken", "Fails") and "exit code 3" in world.row("broken", "Fails")
    assert " skipped" in world.row("broken", "Never runs")
    assert "--- broken py" in world.out and "boom" in world.out and "unreachable" not in world.out


def test_a_step_over_its_time_limit_is_killed(world):
    assert " timeout " in world.row("stuck", "Hangs")
    assert "killed at the time limit" in world.row("stuck", "Hangs")


def test_a_missing_interpreter_fails_its_leg_only(world):
    row = world.row("future", "interpreter")
    assert " error " in row and "no Python 3.99 found" in row


def test_a_windows_runner_job_uses_powershell_and_crlf(world):
    if local_ci.find_powershell("pwsh") is None:
        assert "needs PowerShell" in world.row("winapp", "Probe")
        return
    assert " ok " in world.row("winapp", "Probe")
    assert _probe(world, "winapp")["tracked"] == "committed\r\n"


def test_logs_stay_and_a_plan_runs_nothing(world, monkeypatch, capsys):
    logs = world.run_dir / _leg_dir("broken") / "logs"
    assert "boom" in next(logs.glob("*fails*.log")).read_text(encoding="utf-8")
    monkeypatch.setenv("LOCAL_CI_PYTHON_" + VERSION.replace(".", "_"), sys.executable)
    before = sorted(p.name for p in (world.root / "runs").iterdir())
    assert local_ci.main(["run", "app", "--clones", str(world.clones), "--root", str(world.root), "--plan"]) == 0
    out = capsys.readouterr().out
    assert "1. checkout app (index) -> app" in out and "2. checkout someone/shared (index) -> shared" in out
    assert "[bash; in app; env LEVEL, SHARED, STEP_ONLY] Probe" in out
    assert sorted(p.name for p in (world.root / "runs").iterdir()) == before


@pytest.mark.parametrize("argv, reason", [
    (["run", "app", "--python", "3.99"], "is not in the workflow's matrix"),
    (["run", "app", "--python", "three"], "expected MAJOR.MINOR"),
    (["run", "app", "--source", "no-such-commit"], "no .github/workflows/ci.yml in no-such-commit"),
    (["run", "nowhere"], "no such folder"),
    (["run", "app", "--root", "@CLONES@/inside"], "which contains shared"),
    (["slow", "app", "--modes", "bogus"], "--modes: choose from"),
])
def test_a_run_that_cannot_start_says_why_and_exits_2(world, capsys, argv, reason):
    argv = [arg.replace("@CLONES@", str(world.clones)) for arg in argv]
    if "--root" not in argv:
        argv += ["--root", str(world.root)]
    assert local_ci.main([*argv, "--clones", str(world.clones)]) == 2
    assert reason in capsys.readouterr().err


TIMED_TESTS = '''
import threading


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


def test_has_nothing_to_do_with_time():
    assert True
'''


@pytest.fixture(scope="module")
def timed(tmp_path_factory):
    base = tmp_path_factory.mktemp("local-ci-slow")
    clones = base / "clones"
    interpreter = sys.executable.replace("\\", "/")
    _make_repo(clones / "timed", {"tests/test_timed.py": TIMED_TESTS, local_ci.WORKFLOW: _simple(f"""
        - name: Tests
          shell: bash
          run: '"{interpreter}" -m pytest tests -q -p no:cacheprovider'
        - name: After the tests
          shell: bash
          run: echo done
        """)})
    return clones, base / "ci-root"


def _slow(timed, monkeypatch, *args: str) -> _Run:
    clones, root = timed
    monkeypatch.setattr(local_ci, "VENV_ARGS", ("--without-pip",))
    monkeypatch.setenv("LOCAL_CI_PYTHON_" + VERSION.replace(".", "_"), sys.executable)
    return _Run(["slow", "timed", "--clones", str(clones), "--root", str(root), *args])


def test_the_slow_command_finds_the_timer_tests_and_shows_which_break(timed, monkeypatch):
    run = _slow(timed, monkeypatch, "--modes", "main,load", "--stall", "0.2", "--repeat", "2", "--burners", "1")
    assert run.code == 1, run.out + run.err
    main_row, load_row = run.row("timed", "Tests [slow: main]"), run.row("timed", "Tests [slow: load]")
    assert " FAIL " in main_row and "1 of 2 test(s) hold; fail: tests/test_timed.py::test_races_a_short_timer" in main_row
    assert "2 of 2 test(s) hold" in load_row or "1 of 2 test(s) hold" in load_row  # a real race: either way
    assert "After the tests" not in "\n".join(run.rows)
    assert "Tests that do not hold on a slow runner:" in run.out
    assert "test_has_nothing_to_do_with_time" not in run.out


def test_the_slow_command_takes_named_tests_and_reports_a_wrong_name(timed, monkeypatch):
    good = _slow(timed, monkeypatch, "--modes", "main", "--tests", "tests/test_timed.py::test_waits_for_the_timer")
    assert good.code == 0, good.out + good.err
    assert "1 of 1 test(s) hold" in good.row("timed", "Tests [slow: main]")
    assert "Every selected test holds in every mode." in good.out
    wrong = _slow(timed, monkeypatch, "--modes", "main", "--tests", "tests/test_timed.py::test_no_such")
    assert wrong.code == 1 and " error " in wrong.row("timed", "Tests [slow: main]")
    assert "none of the requested tests exist" in wrong.out and "no such test(s)" in wrong.out
