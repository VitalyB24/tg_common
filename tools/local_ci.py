"""Run a repository's CI workflow on this machine, the way the hosted runner does.

A suite that is green in the everyday checkout can still fail on CI: the runner
uses other interpreter versions, installs the newest packages the requirement
ranges allow into an empty environment, has none of the optional packages or
environment variables of a development machine, and sees only committed files.
This tool recreates those conditions locally, before anything is pushed:

  * the steps, their order, environment variables and shells are read from the
    repository's own workflow file on every run, so they cannot drift from it;
    a construct the tool cannot reproduce stops the run instead of being
    skipped;
  * the code is exported from git (by default the index: what the next commit
    will contain) and never taken from the working tree, so an untracked file
    is missing here exactly as it would be on the runner. The working tree is
    neither changed nor switched;
  * every (repository, Python version) pair - a "leg" - gets a fresh virtual
    environment, an empty home folder, its own temp folders and an environment
    built from scratch, under a root folder outside the repositories;
  * the result is one table: repository, Python version, step.

Commands:
  run     the workflow's steps as they are
  slow    the test step again, for timer-dependent tests, on a simulated slow
          runner (local_ci_slow.py)
  timers  list the tests that depend on real time (local_ci_timers.py)

Repositories are given as paths or as folder names next to this package's
clone; with none given the repository of the current directory is used, and
``--all`` takes every clone next to this package that has a workflow file.

Where things live (nothing is hard-coded to a machine):
  root folder   --root, else the LOCAL_CI_ROOT variable, else <drive>/local-ci
                (/var/tmp/local-ci elsewhere). Holds runs/ (logs), cache/,
                the short-named working folders of the legs (w/, h/, t/, v/:
                workspace, home, temp, environment) and, optionally,
                python/<version>/ with interpreters to use. A passed leg's
                working folders are removed, a failed leg's are kept until
                the run is pruned.
  interpreters  --python 3.12=PATH, else LOCAL_CI_PYTHON_3_12, else
                <root>/python/3.12*, else the ``py`` launcher or python3.12 on
                PATH, else the interpreter running this tool.
                A named interpreter (the first two) that is missing or of
                another version stops the run: it is never replaced.
  other clones  repositories a workflow checks out besides its own are taken
                from the folder that holds this package's clone (--clones or
                LOCAL_CI_CLONES to override), never from the network.

The root must not sit below a folder that contains those other clones: code
that looks for a sibling package by walking up the tree would find the real
clone there even when the workflow forgot to check it out, and the local run
would pass where the hosted one fails. The tool refuses such a root.
It also refuses a root in or below the folder that holds the tested clone,
whatever the workflow checks out: the clones next door are within reach of
such a walk from there just the same.

Needs Python 3.12+ and PyYAML for itself; git, and bash or PowerShell for the
steps. Exit codes: 0 - every step of every leg passed; 1 - something failed;
2 - the run could not start (bad arguments, an unsupported workflow, a missing
clone).
"""
from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import functools
import importlib.metadata
import json
import locale
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:  # imported as tg_common.tools.local_ci
    from . import local_ci_timers
except ImportError:  # run as a plain script: this folder is on sys.path
    import local_ci_timers

WORKFLOW = ".github/workflows/ci.yml"
ROOT_ENV = "LOCAL_CI_ROOT"
CLONES_ENV = "LOCAL_CI_CLONES"
BASH_ENV = "LOCAL_CI_BASH"
PYTHON_ENV_PREFIX = "LOCAL_CI_PYTHON_"
RUN_MARKER = ".local-ci-run"
SLOW_PLUGIN = "local_ci_slow"
DEFAULT_JOB_TIMEOUT_MIN = 360.0  # the hosted runner's own ceiling for a job
KEEP_RUNS = 5
RESERVATION_DAYS = 7  # how long the name a run reserved keeps prune() away from the run's folders
LOG_TAIL_LINES = 30
IS_WINDOWS = os.name == "nt"
VENV_ARGS: tuple[str, ...] = ()  # the tests of this tool add --without-pip here

EXPRESSION = re.compile(r"\$\{\{\s*(.*?)\s*\}\}")
KNOWN_EXPRESSIONS = ("matrix.python-version", "runner.temp", "runner.os", "github.workspace")
PYTEST_COMMAND = re.compile(r"(?:\bpython[\d.]*(?:\.exe)?[\"']?\s+-m\s+pytest\b|(?:^|[;&|(])\s*pytest(?:\s|$))", re.M)
PYTEST_SUMMARY = re.compile(
    r"(\d+ (?:passed|failed|errors?|skipped|deselected|xfailed|xpassed)\b[^\r\n]*? in [\d.]+s(?: \([\d:]+\))?)")

_TOP_KEYS = {"name", "run-name", "on", True, "defaults", "env", "jobs", "permissions", "concurrency"}
_JOB_KEYS = {"name", "runs-on", "strategy", "steps", "defaults", "env", "timeout-minutes", "permissions",
             "concurrency"}
_STEP_KEYS = {"name", "id", "uses", "with", "run", "env", "shell", "working-directory", "timeout-minutes"}
_CHECKOUT_KEYS = {"repository", "path", "token", "fetch-depth", "persist-credentials"}
_SETUP_KEYS = {"python-version", "cache", "cache-dependency-path", "check-latest", "allow-prereleases",
               "architecture"}
_SHELLS = {"bash", "pwsh", "powershell"}

_WINDOWS_KEEP = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "OS", "NUMBER_OF_PROCESSORS",
                 "PROCESSOR_ARCHITECTURE", "PROCESSOR_IDENTIFIER", "PROCESSOR_LEVEL", "PROCESSOR_REVISION",
                 "PROGRAMDATA", "ALLUSERSPROFILE", "PUBLIC", "PROGRAMFILES", "PROGRAMFILES(X86)",
                 "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "COMMONPROGRAMW6432",
                 "COMPUTERNAME", "USERNAME", "USERDOMAIN")
# LD_LIBRARY_PATH: an interpreter built as a shared library (the hosted runner's own) starts only with it.
_POSIX_KEEP = ("USER", "LOGNAME", "SHELL", "TZ", "LD_LIBRARY_PATH")
_POSIX_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

_PS_PREFIX = "$ErrorActionPreference = 'stop'\n"
_PS_SUFFIX = "\nif ((Test-Path -LiteralPath variable:\\LASTEXITCODE)) { exit $LASTEXITCODE }\n"

_PRINT_LOCK = threading.Lock()
_RUNNING: set[subprocess.Popen] = set()
_RUNNING_LOCK = threading.Lock()
_ABORT = threading.Event()


class LocalCIError(Exception):
    """A problem the user has to fix before a run can start or a step can run."""


# --------------------------------------------------------------------------- workflow

@dataclasses.dataclass(frozen=True)
class Step:
    number: int  # 1-based position in the job
    name: str
    kind: str  # "checkout", "setup-python" or "run"
    run: str = ""
    shell: str = ""  # run steps: "bash", "pwsh" or "powershell"
    shell_explicit: bool = False  # the workflow names the shell (the runner then adds other flags)
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    workdir: str = ""  # relative to the workspace
    repository: str = ""  # checkout: "owner/name" of another repository, "" for this one
    path: str = ""  # checkout: folder inside the workspace, "" for the workspace itself
    python_version: str = ""  # setup-python
    timeout_min: float | None = None


@dataclasses.dataclass(frozen=True)
class Job:
    job_id: str
    runs_on: str
    os_family: str  # "windows" or "linux"
    versions: tuple[str, ...]
    steps: tuple[Step, ...]
    timeout_min: float


def _yaml():
    try:
        import yaml
    except ImportError as exc:
        raise LocalCIError("PyYAML is needed to read the workflow file: python -m pip install PyYAML") from exc
    return yaml


def _mapping(value, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise LocalCIError(f"{what}: expected a mapping, got {type(value).__name__}")
    return value


def _only(mapping: dict, allowed: set, what: str) -> None:
    extra = sorted(str(key) for key in mapping if key not in allowed)
    if extra:
        raise LocalCIError(f"{what}: unsupported key(s) {', '.join(extra)} - the local run cannot reproduce them")


def _env_map(value, what: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, raw in _mapping(value, what).items():
        if isinstance(raw, bool):
            raw = "true" if raw else "false"
        out[str(key)] = "" if raw is None else str(raw)
    return out


def _check_expressions(text: str, what: str, *, secrets_ok: bool = False) -> None:
    for expression in EXPRESSION.findall(text):
        if expression in KNOWN_EXPRESSIONS:
            continue
        if secrets_ok and re.fullmatch(r"secrets\.\w+", expression):
            continue
        raise LocalCIError(f"{what}: expression ${{{{ {expression} }}}} is not supported "
                           f"(known: {', '.join(KNOWN_EXPRESSIONS)})")


def expand(text: str, values: dict[str, str]) -> str:
    return EXPRESSION.sub(lambda match: values[match.group(1)], text)


def _relative(path: str, what: str) -> str:
    # Judged the same way on every system: a leading slash or a drive letter is not a relative path.
    parts = path.replace("\\", "/").split("/")
    if path and (not parts[0] or parts[0].endswith(":") or ".." in parts):
        raise LocalCIError(f"{what}: {path!r} must be a relative path inside the workspace")
    return path


def _run_defaults(value, what: str) -> dict[str, str]:
    defaults = _mapping(value, what)
    _only(defaults, {"run"}, what)
    run = _mapping(defaults.get("run"), f"{what}: run")
    _only(run, {"working-directory", "shell"}, f"{what}: run")
    return {str(key): str(val) for key, val in run.items()}


def _os_family(runs_on, what: str) -> str:
    if not isinstance(runs_on, str):
        raise LocalCIError(f"{what}: runs-on must be a single runner label")
    label = runs_on.lower()
    if label.startswith("windows"):
        return "windows"
    if label.startswith("ubuntu"):
        return "linux"
    raise LocalCIError(f"{what}: runs-on {runs_on!r} is not supported (windows-* and ubuntu-* are)")


def _parse_step(number: int, raw, job_env: dict[str, str], run_defaults: dict[str, str],
                default_shell: str, what: str) -> Step:
    raw = _mapping(raw, what)
    _only(raw, _STEP_KEYS, what)
    uses = raw.get("uses")
    timeout = raw.get("timeout-minutes")
    timeout_min = float(timeout) if timeout is not None else None
    if uses is not None:
        if "run" in raw:
            raise LocalCIError(f"{what}: a step has either uses or run, not both")
        name = str(raw.get("name") or f"Run {uses}")
        action = str(uses).split("@", 1)[0].lower()
        params = _mapping(raw.get("with"), f"{what}: with")
        if action == "actions/checkout":
            _only(params, _CHECKOUT_KEYS, f"{what}: with")
            _check_expressions(str(params.get("token") or ""), f"{what}: token", secrets_ok=True)
            repository = str(params.get("repository") or "")
            path = _relative(str(params.get("path") or ""), f"{what}: path")
            _check_expressions(repository + path, what)
            return Step(number, name, "checkout", repository=repository, path=path, timeout_min=timeout_min)
        if action == "actions/setup-python":
            _only(params, _SETUP_KEYS, f"{what}: with")
            version = str(params.get("python-version") or "")
            if not version:
                raise LocalCIError(f"{what}: actions/setup-python without python-version")
            _check_expressions(version, f"{what}: python-version")
            return Step(number, name, "setup-python", python_version=version, timeout_min=timeout_min)
        raise LocalCIError(f"{what}: action {uses!r} is not supported - only actions/checkout and "
                           "actions/setup-python can be reproduced locally")
    if "run" not in raw:
        raise LocalCIError(f"{what}: neither uses nor run")
    if "with" in raw:
        raise LocalCIError(f"{what}: with belongs to a uses step")
    script = str(raw["run"])
    name = str(raw.get("name") or f"Run {script.strip().splitlines()[0] if script.strip() else ''}")
    shell = raw.get("shell") or run_defaults.get("shell")
    explicit = shell is not None
    shell = str(shell or default_shell).lower()
    if shell not in _SHELLS:
        raise LocalCIError(f"{what}: shell {shell!r} is not supported ({', '.join(sorted(_SHELLS))} are)")
    env = {**job_env, **_env_map(raw.get("env"), f"{what}: env")}
    workdir = _relative(str(raw.get("working-directory") or run_defaults.get("working-directory") or ""),
                        f"{what}: working-directory")
    for text in (script, workdir, name, *env.values()):
        _check_expressions(text, what)
    return Step(number, name, "run", run=script, shell=shell, shell_explicit=explicit, env=env,
                workdir=workdir, timeout_min=timeout_min)


def _parse_job(job_id: str, body, workflow_env: dict[str, str], workflow_run: dict[str, str], what: str) -> Job:
    body = _mapping(body, what)
    _only(body, _JOB_KEYS, what)
    family = _os_family(body.get("runs-on"), what)
    strategy = _mapping(body.get("strategy"), f"{what}: strategy")
    _only(strategy, {"matrix", "fail-fast", "max-parallel"}, f"{what}: strategy")
    matrix = _mapping(strategy.get("matrix"), f"{what}: matrix")
    _only(matrix, {"python-version"}, f"{what}: matrix")
    listed = matrix.get("python-version") or []
    if not isinstance(listed, list):
        raise LocalCIError(f"{what}: matrix python-version must be a list")
    versions = tuple(str(version) for version in listed)
    job_env = {**workflow_env, **_env_map(body.get("env"), f"{what}: env")}
    run_defaults = {**workflow_run, **_run_defaults(body.get("defaults"), f"{what}: defaults")}
    raw_steps = body.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise LocalCIError(f"{what}: no steps")
    default_shell = "pwsh" if family == "windows" else "bash"
    steps = tuple(_parse_step(number, raw, job_env, run_defaults, default_shell, f"{what}: step {number}")
                  for number, raw in enumerate(raw_steps, 1))
    kinds = [step.kind for step in steps]
    if "setup-python" not in kinds:
        raise LocalCIError(f"{what}: no actions/setup-python step - the local run cannot tell which Python to use")
    if "run" in kinds[:kinds.index("setup-python")]:
        raise LocalCIError(f"{what}: a run step before actions/setup-python is not supported")
    if not any(step.kind == "checkout" and not step.repository for step in steps):
        raise LocalCIError(f"{what}: no actions/checkout of the repository itself")
    wanted = {step.python_version for step in steps if step.kind == "setup-python"}
    if EXPRESSION.search("".join(wanted)):
        if not versions:
            raise LocalCIError(f"{what}: python-version comes from the matrix, but the matrix lists none")
    elif len(wanted) == 1 and not versions:
        versions = tuple(wanted)
    else:
        raise LocalCIError(f"{what}: python-version must be either the matrix value or one literal version")
    timeout = body.get("timeout-minutes")
    return Job(job_id, str(body["runs-on"]), family, versions, steps,
               float(timeout) if timeout is not None else DEFAULT_JOB_TIMEOUT_MIN)


def parse_workflow(text: str, source: str) -> list[Job]:
    """The jobs of a workflow file. Raises LocalCIError for anything the local run cannot reproduce."""
    yaml = _yaml()
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise LocalCIError(f"{source}: not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise LocalCIError(f"{source}: not a workflow")
    _only(data, _TOP_KEYS, source)
    workflow_env = _env_map(data.get("env"), f"{source}: env")
    workflow_run = _run_defaults(data.get("defaults"), f"{source}: defaults")
    jobs = _mapping(data.get("jobs"), f"{source}: jobs")
    if not jobs:
        raise LocalCIError(f"{source}: no jobs")
    return [_parse_job(str(job_id), body, workflow_env, workflow_run, f"{source}: job {job_id}")
            for job_id, body in jobs.items()]


def is_test_step(step: Step) -> bool:
    return step.kind == "run" and bool(PYTEST_COMMAND.search(step.run))


# --------------------------------------------------------------------------- git

@dataclasses.dataclass(frozen=True)
class Repo:
    path: Path
    name: str  # the clone's folder name
    slug: str  # "owner/name" from the origin URL, "" without one


def git(repo: Path, *args: str, env: dict[str, str] | None = None, check: bool = True) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=env, stdin=subprocess.DEVNULL)
    if check and proc.returncode != 0:
        raise LocalCIError(f"git {' '.join(args)} failed in {repo}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def repo_at(path: Path) -> Repo:
    if not path.is_dir():
        raise LocalCIError(f"{path}: no such folder")
    top = git(path, "rev-parse", "--show-toplevel", check=False)
    if not top:
        raise LocalCIError(f"{path}: not a git repository")
    root = Path(top).resolve()
    url = git(root, "remote", "get-url", "origin", check=False)
    match = re.search(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$", url)
    return Repo(root, root.name, f"{match.group(1)}/{match.group(2)}" if match else "")


def clones_dir(arg: str | None) -> Path:
    value = arg or os.environ.get(CLONES_ENV)
    return Path(value).resolve() if value else Path(__file__).resolve().parents[2]


def resolve_repos(specs: list[str], take_all: bool, clones: Path, workflow: str) -> list[Repo]:
    if take_all:
        if specs:
            raise LocalCIError("give repositories or --all, not both")
        found = [repo_at(child) for child in sorted(clones.iterdir())
                 if (child / workflow).is_file() and (child / ".git").exists()]
        if not found:
            raise LocalCIError(f"{clones}: no clone with {workflow}")
        return found
    if not specs:
        return [repo_at(Path.cwd())]
    repos: list[Repo] = []
    for spec in specs:
        candidate = Path(spec)
        if not candidate.is_dir():
            candidate = clones / spec
        repo = repo_at(candidate.resolve())
        if repo not in repos:
            repos.append(repo)
    return repos


def sibling_clone(repository: str, clones: Path) -> Repo:
    name = repository.rsplit("/", 1)[-1]
    path = clones / name
    if not (path / ".git").exists():
        raise LocalCIError(f"the workflow checks out {repository}, but there is no clone at {path} "
                           f"(--clones or {CLONES_ENV} names the folder that holds the clones)")
    repo = repo_at(path)
    if repo.slug and repo.slug.lower() != repository.lower():
        raise LocalCIError(f"{path}: origin is {repo.slug}, the workflow wants {repository}")
    return repo


def read_workflow(repo: Repo, source: str, workflow: str) -> str:
    if source == "worktree":
        path = repo.path / workflow
        if not path.is_file():
            raise LocalCIError(f"{repo.name}: no {workflow}")
        return path.read_text(encoding="utf-8")
    commit = _origin_ref(repo.path) if source == "origin" else source
    spec = f":{workflow}" if source == "index" else f"{commit}:{workflow}"
    proc = subprocess.run(["git", "-C", str(repo.path), "show", spec], capture_output=True, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise LocalCIError(f"{repo.name}: no {workflow} in {source}")
    return proc.stdout.decode("utf-8")


def _origin_ref(repo: Path) -> str:
    return git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False) or "origin/main"


def export_tree(repo: Path, dest: Path, source: str, autocrlf: bool, scratch: Path) -> str:
    """Write the tracked files of ``source`` (index, worktree, origin or a commit) into ``dest`` and
    describe what was taken. Reads the repository only: no checkout, no switch, the index stays as is."""
    dest.mkdir(parents=True, exist_ok=True)
    scratch.mkdir(parents=True, exist_ok=True)
    env = None
    head = git(repo, "rev-parse", "--short", "HEAD", check=False) or "no commits"
    if source == "index":
        staged = subprocess.run(["git", "-C", str(repo), "diff", "--cached", "--quiet"],
                                stdin=subprocess.DEVNULL).returncode != 0
        what = f"index ({head}{' + staged changes' if staged else ''})"
    else:
        env = {**os.environ, "GIT_INDEX_FILE": str(scratch / f"index-{len(list(scratch.iterdir()))}")}
        if source == "worktree":
            real = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index"))
            if real.is_file():
                shutil.copyfile(real, env["GIT_INDEX_FILE"])
            git(repo, "add", "--update", env=env)
            what = f"working tree ({head} + local changes to tracked files)"
        else:
            commit = _origin_ref(repo) if source == "origin" else source
            resolved = git(repo, "rev-parse", "--short", f"{commit}^{{commit}}", check=False)
            if not resolved:
                raise LocalCIError(f"{repo}: {commit} is not a commit")
            git(repo, "read-tree", resolved, env=env)
            what = f"{commit} ({resolved})" if commit != resolved else resolved
    git(repo, "-c", f"core.autocrlf={'true' if autocrlf else 'false'}", "checkout-index", "--all", "--force",
        f"--prefix={dest.as_posix().rstrip('/')}/", env=env)
    return what


def make_repository(dest: Path, autocrlf: bool, slug: str, scratch: Path) -> None:
    """Turn an exported tree into a git repository with one commit, which is what actions/checkout
    leaves behind: a step or a test that asks git for the tracked files gets an answer here too."""
    blank = scratch / "gitconfig"
    blank.touch()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(blank), "GIT_CONFIG_NOSYSTEM": "1"}
    env.pop("GIT_INDEX_FILE", None)
    git(dest, "init", "--quiet", "--initial-branch=main", env=env)
    git(dest, "config", "core.autocrlf", "true" if autocrlf else "false", env=env)
    if slug:
        git(dest, "remote", "add", "origin", f"https://github.com/{slug}", env=env)
    git(dest, "add", "--all", "--force", env=env)
    git(dest, "-c", "user.name=local-ci", "-c", "user.email=local-ci@localhost", "commit", "--quiet",
        "--no-verify", "--allow-empty", "-m", "local CI snapshot", env=env)


def tree_notes(repo: Repo, source: str, primary: bool) -> list[str]:
    """What a reader of the result should know about the state that was exported."""
    notes: list[str] = []
    if source == "index":
        modified = len(git(repo.path, "diff", "--name-only", check=False).splitlines())
        untracked = len(git(repo.path, "ls-files", "--others", "--exclude-standard", check=False).splitlines())
        if modified or untracked:
            notes.append(f"{repo.name}: {modified} unstaged change(s) and {untracked} untracked file(s) in the "
                         "working tree are not part of this run")
    if not primary and source != "origin":
        ref = _origin_ref(repo.path)
        counts = git(repo.path, "rev-list", "--left-right", "--count", f"{ref}...HEAD", check=False).split()
        if len(counts) == 2 and counts != ["0", "0"]:
            notes.append(f"{repo.name}: the local clone is {counts[1]} commit(s) ahead of and {counts[0]} behind "
                         f"{ref}; the hosted run takes {ref}, so push or pull this clone first")
    return notes


# --------------------------------------------------------------------------- interpreters and shells

def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text))


def _probe_python(exe: str | Path, version: str) -> str | None:
    try:
        proc = subprocess.run([str(exe), "-I", "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                              capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    full = proc.stdout.strip()
    return full if proc.returncode == 0 and (full == version or full.startswith(version + ".")) else None


def _named_python(path: str, version: str, source: str) -> tuple[Path, str]:
    """The interpreter the caller named for ``version`` and its full version. One that is missing
    or of another version is refused, never replaced by an interpreter found elsewhere."""
    full = _probe_python(path, version) if Path(path).is_file() else None
    if full is None:
        what = f"not a working Python {version}" if Path(path).is_file() else "not a file"
        raise LocalCIError(f"{source}: {path} is {what}; a named interpreter is never replaced by another one")
    return Path(path), full


def find_python(version: str, root: Path, explicit: dict[str, str]) -> tuple[Path, str] | None:
    """An interpreter of ``version`` ("3.12") and its full version, or None. One the caller named -
    ``--python VERSION=PATH``, else the LOCAL_CI_PYTHON_ variable of the version - is the answer or
    a LocalCIError: it is not passed over for the next place to look."""
    candidates: list[str | Path] = []
    if version in explicit:
        return _named_python(explicit[version], version, f"--python {version}")
    named = os.environ.get(PYTHON_ENV_PREFIX + version.replace(".", "_"))
    if named:
        return _named_python(named, version, PYTHON_ENV_PREFIX + version.replace(".", "_"))
    store = root / "python"
    if store.is_dir():
        for folder in sorted((d for d in store.iterdir() if d.is_dir() and d.name.startswith(version)),
                             key=lambda d: _version_key(d.name), reverse=True):
            candidates += [folder / "tools" / "python.exe", folder / "python.exe",
                           folder / "bin" / "python3", folder / "bin" / "python"]
    if IS_WINDOWS and shutil.which("py"):
        try:
            located = subprocess.run(["py", f"-{version}", "-c", "import sys; print(sys.executable)"],
                                     capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            if located.returncode == 0 and located.stdout.strip():
                candidates.append(located.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            pass
    on_path = shutil.which(f"python{version}")
    if on_path:
        candidates.append(on_path)
    candidates.append(sys.executable)
    for candidate in candidates:
        if Path(candidate).is_file():
            full = _probe_python(candidate, version)
            if full:
                return Path(candidate), full
    return None


@functools.cache
def find_bash() -> str | None:
    override = os.environ.get(BASH_ENV)
    if override:
        return override
    if not IS_WINDOWS:
        return shutil.which("bash")
    # Git's own bash, as on the hosted Windows runner - never the WSL launcher that "bash" on PATH may be.
    git_exe = shutil.which("git")
    if git_exe:
        for parent in list(Path(git_exe).resolve().parents)[:3]:
            candidate = parent / "bin" / "bash.exe"
            if candidate.is_file():
                return str(candidate)
    return None


@functools.cache
def find_powershell(shell: str) -> tuple[str, str] | None:
    """(executable, note) for a pwsh / powershell step. The hosted runner's default on Windows is
    PowerShell 7 (pwsh); where only Windows PowerShell is installed the step runs under it and says so."""
    if shell == "pwsh":
        exe = shutil.which("pwsh")
        if exe:
            return exe, ""
    if IS_WINDOWS:
        exe = shutil.which("powershell")
        if exe:
            return exe, ("" if shell == "powershell"
                         else "pwsh is not installed: its steps ran under Windows PowerShell")
    return None


# --------------------------------------------------------------------------- legs

@dataclasses.dataclass
class StepResult:
    name: str
    status: str  # "ok", "FAIL", "timeout", "skipped" or "error"
    seconds: float = 0.0
    detail: str = ""
    log: Path | None = None


@dataclasses.dataclass
class Variant:
    """One extra way to run the test step (the slow-runner modes)."""
    name: str
    addopts: list[str]
    pinned: bool = False
    report: Path | None = None


@dataclasses.dataclass
class Options:
    root: Path
    clones: Path
    source: str = "index"
    siblings: str = "index"
    keep: bool = False
    verbose: bool = False
    pass_env: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()  # slow: node ids to run instead of the scanned ones
    variants: tuple[Variant, ...] = ()  # slow: empty for a plain run
    cpu: int = 0
    burners: int = 3


@dataclasses.dataclass
class Leg:
    repo: Repo
    job: Job
    version: str
    dir: Path  # logs and scratch files, inside the run folder
    label: str
    area: Path  # the root: the leg's working folders are <area>/<letter>/<token>
    token: str
    cpu: int = 0  # slow command, load mode: the processor core this leg shares with busy processes
    python: Path | None = None
    python_full: str = ""
    results: list[StepResult] = dataclasses.field(default_factory=list)
    notes: list[str] = dataclasses.field(default_factory=list)
    packages: str = ""  # packages installed in other versions than the interpreter running this tool has
    slow: dict[str, dict] = dataclasses.field(default_factory=dict)  # variant name -> plugin report
    unselected: bool = False  # slow command: no test of this leg was chosen, so nothing was slowed down

    # The folders a step works in have short names on purpose: paths come out about as long as on the
    # hosted runner, so a test that puts paths into a size-limited message, or code close to the
    # Windows path limit, behaves here as it does there.
    @property
    def workspace(self) -> Path:
        return self.area / "w" / self.token / self.repo.name

    @property
    def runner_temp(self) -> Path:
        return self.area / "t" / self.token

    @property
    def home(self) -> Path:
        return self.area / "h" / self.token

    @property
    def venv(self) -> Path:
        return self.area / "v" / self.token

    @property
    def folders(self) -> dict[str, Path]:
        return {"workspace": self.workspace.parent, "home": self.home, "runner_temp": self.runner_temp,
                "venv": self.venv}

    @property
    def venv_bin(self) -> Path:
        return self.venv / ("Scripts" if IS_WINDOWS else "bin")

    @property
    def venv_python(self) -> Path:
        return self.venv_bin / ("python.exe" if IS_WINDOWS else "python")

    @property
    def logs(self) -> Path:
        return self.dir / "logs"

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(result.status in ("ok", "skipped") for result in self.results) \
            and any(result.status == "ok" for result in self.results)

    def expressions(self) -> dict[str, str]:
        return {"matrix.python-version": self.version, "runner.temp": str(self.runner_temp),
                "runner.os": "Windows" if IS_WINDOWS else "Linux", "github.workspace": str(self.workspace)}

    def base_env(self, options: Options, *, bash: bool = False) -> dict[str, str]:
        """The environment of a step before the workflow's own variables: built from scratch, so that
        nothing set on this machine (tokens, tool settings, the real home folder) reaches the step."""
        env: dict[str, str] = {}
        host = os.environ
        for name in (_WINDOWS_KEEP if IS_WINDOWS else _POSIX_KEEP):
            if name in host:
                env[name] = host[name]
        for name in options.pass_env:
            if name in host:
                env[name] = host[name]
        home = self.home
        if IS_WINDOWS:
            system_root = host.get("SYSTEMROOT", r"C:\Windows")
            path = [str(self.venv_bin), rf"{system_root}\System32", system_root, rf"{system_root}\System32\Wbem",
                    rf"{system_root}\System32\WindowsPowerShell\v1.0"]
            git_exe = shutil.which("git")
            if git_exe:
                path.append(str(Path(git_exe).parent))
            bash_exe = find_bash() if bash else None
            if bash_exe:  # the unix tools a bash step expects, as on the hosted Windows runner
                git_root = Path(bash_exe).parent.parent
                path += [str(git_root / "usr" / "bin"), str(git_root / "mingw64" / "bin")]
            temp = home / "AppData" / "Local" / "Temp"
            env.update({"PATH": os.pathsep.join(path), "USERPROFILE": str(home), "HOME": str(home),
                        "HOMEDRIVE": home.drive, "HOMEPATH": str(home)[len(home.drive):],
                        "APPDATA": str(home / "AppData" / "Roaming"), "LOCALAPPDATA": str(home / "AppData" / "Local"),
                        "TEMP": str(temp), "TMP": str(temp)})
        else:
            temp = home / "tmp"
            env.update({"PATH": f"{self.venv_bin}:{_POSIX_PATH}", "HOME": str(home), "TMPDIR": str(temp),
                        "LANG": "C.UTF-8"})
        temp.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            (home / "AppData" / "Roaming").mkdir(parents=True, exist_ok=True)
        env.update({"CI": "true", "GITHUB_ACTIONS": "true", "GITHUB_WORKSPACE": str(self.workspace),
                    "GITHUB_REPOSITORY": self.repo.slug or self.repo.name, "GITHUB_JOB": self.job.job_id,
                    "RUNNER_TEMP": str(self.runner_temp), "RUNNER_OS": "Windows" if IS_WINDOWS else "Linux",
                    "PIP_CACHE_DIR": str(options.root / "cache" / "pip"), "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                    "PIP_NO_INPUT": "1"})
        return env


def say(leg: Leg | None, text: str) -> None:
    with _PRINT_LOCK:
        print(f"[{leg.label}] {text}" if leg else text, flush=True)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()[:40] or "step"


def _kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL)
    else:
        import signal
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def execute(cmd: list[str], cwd: Path, env: dict[str, str], log: Path, timeout: float,
            echo: Leg | None = None) -> tuple[int, float, bool]:
    """Run ``cmd`` with its output appended to ``log``. Returns (exit code, seconds, timed out)."""
    started = time.monotonic()
    kwargs = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS
              else {"start_new_session": True})
    timed_out = threading.Event()
    with log.open("ab") as sink:
        try:
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, **kwargs)
        except OSError as exc:
            sink.write(f"could not start {cmd[0]}: {exc}\n".encode())
            return 127, 0.0, False
        with _RUNNING_LOCK:
            _RUNNING.add(proc)

        def expire() -> None:
            timed_out.set()
            _kill_tree(proc)

        timer = threading.Timer(max(timeout, 1.0), expire)
        timer.daemon = True
        timer.start()
        try:
            for line in proc.stdout:
                sink.write(line)
                if echo is not None:
                    say(echo, "  | " + line.decode("utf-8", "replace").rstrip())
            proc.wait()
        finally:
            timer.cancel()
            _kill_tree(proc)
            with _RUNNING_LOCK:
                _RUNNING.discard(proc)
    return proc.returncode, time.monotonic() - started, timed_out.is_set()


def _log_text(log: Path | None) -> str:
    if log is None or not log.is_file():
        return ""
    raw = log.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:  # a step that printed in the console's own encoding
        return raw.decode(locale.getpreferredencoding(False), "replace")


def shell_command(leg: Leg, step: Step, script: str, tag: str) -> tuple[list[str], str]:
    """The command line that runs a step's script the way the runner's shell would, and a note."""
    folder = leg.dir / "_steps"
    folder.mkdir(parents=True, exist_ok=True)
    if step.shell == "bash":
        bash = find_bash()
        if not bash:
            raise LocalCIError(f"this step needs bash (on Windows: Git for Windows, or {BASH_ENV}=path)")
        path = folder / f"{step.number:02d}{tag}.sh"
        path.write_text(script.replace("\r\n", "\n") + "\n", encoding="utf-8", newline="\n")
        flags = ["--noprofile", "--norc", "-e", "-o", "pipefail"] if step.shell_explicit else ["-e"]
        return [bash, *flags, path.as_posix()], ""
    found = find_powershell(step.shell)
    if not found:
        raise LocalCIError("this step needs PowerShell, which is not installed here")
    exe, note = found
    path = folder / f"{step.number:02d}{tag}.ps1"
    path.write_text(_PS_PREFIX + script + _PS_SUFFIX, encoding="utf-8-sig")
    return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(path)], note


def do_checkout(leg: Leg, step: Step, options: Options) -> StepResult:
    started = time.monotonic()
    primary = not step.repository
    repo = leg.repo if primary else sibling_clone(step.repository, options.clones)
    source = options.source if primary else options.siblings
    dest = leg.workspace / step.path if step.path else leg.workspace
    autocrlf = leg.job.os_family == "windows"  # the hosted Windows runner checks text files out with CRLF
    what = export_tree(repo.path, dest, source, autocrlf, leg.dir / "_git")
    make_repository(dest, autocrlf, repo.slug, leg.dir / "_git")
    for note in tree_notes(repo, source, primary):
        if note not in leg.notes:
            leg.notes.append(note)
    return StepResult(step.name, "ok", time.monotonic() - started, f"{repo.name}: {what}")


def do_setup_python(leg: Leg, step: Step, options: Options) -> StepResult:
    started = time.monotonic()
    log = leg.logs / f"{step.number:02d}-setup-python.log"
    env = leg.base_env(options)
    code, _seconds, _late = execute([str(leg.python), "-m", "venv", *VENV_ARGS, str(leg.venv)], leg.dir, env, log, 600)
    if code != 0:
        return StepResult(step.name, "FAIL", time.monotonic() - started, "could not create the environment", log)
    pip = subprocess.run([str(leg.venv_python), "-m", "pip", "--version"], capture_output=True, text=True, env=env,
                         stdin=subprocess.DEVNULL)
    pip_version = pip.stdout.split()[1] if pip.returncode == 0 and len(pip.stdout.split()) > 1 else "none"
    return StepResult(step.name, "ok", time.monotonic() - started,
                      f"Python {leg.python_full}, pip {pip_version}, fresh environment", log)


def do_run(leg: Leg, step: Step, options: Options, deadline: float, variant: Variant | None = None) -> StepResult:
    label = f"{step.name} [slow: {variant.name}]" if variant else step.name
    tag = f"-{variant.name}" if variant else ""
    values = leg.expressions()
    env = leg.base_env(options, bash=step.shell == "bash")
    for key, value in step.env.items():
        env[key] = expand(value, values)
    cwd = leg.workspace / step.workdir if step.workdir else leg.workspace
    if not cwd.is_dir():
        return StepResult(label, "FAIL", 0.0, f"working directory {step.workdir!r} does not exist")
    try:
        cmd, note = shell_command(leg, step, expand(step.run, values), tag)
    except LocalCIError as exc:
        return StepResult(label, "error", 0.0, str(exc))
    if note and note not in leg.notes:
        leg.notes.append(note)
    if variant:
        plugin_dir = leg.dir / "_plugin"
        plugin_dir.mkdir(exist_ok=True)
        shutil.copyfile(Path(__file__).with_name(SLOW_PLUGIN + ".py"), plugin_dir / (SLOW_PLUGIN + ".py"))
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(plugin_dir), env.get("PYTHONPATH", "")]))
        env["PYTEST_ADDOPTS"] = " ".join(filter(None, [env.get("PYTEST_ADDOPTS", ""), shlex.join(variant.addopts)]))
        if variant.pinned:
            cmd = [sys.executable, str(Path(__file__).resolve()), "_pinned", "--cpu", str(leg.cpu),
                   "--burners", str(options.burners), "--", *cmd]
    log = leg.logs / f"{step.number:02d}-{_slug(label)}.log"
    limit = deadline - time.monotonic()
    if step.timeout_min is not None:
        limit = min(limit, step.timeout_min * 60)
    code, seconds, late = execute(cmd, cwd, env, log, limit, leg if options.verbose else None)
    text = _log_text(log)
    summaries = PYTEST_SUMMARY.findall(text[-4000:])
    detail = summaries[-1] if summaries else ""
    if late:
        return StepResult(label, "timeout", seconds, detail or "killed at the time limit", log)
    if code != 0:
        return StepResult(label, "FAIL", seconds, detail or f"exit code {code}", log)
    return StepResult(label, "ok", seconds, detail, log)


def _slow_selection(leg: Leg, step: Step, options: Options) -> list[str]:
    """Node ids for the slow-runner modes: the given ones, else every test the scanner ties to real time."""
    if options.tests:
        return list(options.tests)
    checkout = next(s for s in leg.job.steps if s.kind == "checkout" and not s.repository)
    base = leg.workspace / checkout.path if checkout.path else leg.workspace
    cwd = leg.workspace / step.workdir if step.workdir else leg.workspace
    _findings, node_ids = local_ci_timers.scan_tree(base)
    prefix = os.path.relpath(base, cwd).replace(os.sep, "/")
    return [node if prefix == "." else f"{prefix}/{node}" for node in node_ids]


def run_leg(leg: Leg, options: Options) -> Leg:
    deadline = time.monotonic() + leg.job.timeout_min * 60
    leg.logs.mkdir(parents=True, exist_ok=True)
    leg.runner_temp.mkdir(parents=True, exist_ok=True)
    host = "windows" if IS_WINDOWS else "linux"
    if leg.job.os_family != host:
        leg.notes.append(f"{leg.repo.name}: the workflow runs on {leg.job.runs_on}, this run was on "
                         f"{host.capitalize()} - a result can differ where the code or its packages depend on "
                         "the operating system")
    failed = False
    for step in leg.job.steps:
        if failed or _ABORT.is_set():
            leg.results.append(StepResult(step.name, "skipped"))
            continue
        if options.variants and is_test_step(step):
            _run_variants(leg, step, options, deadline)
            break
        try:
            if step.kind == "checkout":
                result = do_checkout(leg, step, options)
            elif step.kind == "setup-python":
                result = do_setup_python(leg, step, options)
            else:
                result = do_run(leg, step, options, deadline)
        except LocalCIError as exc:
            result = StepResult(step.name, "error", 0.0, str(exc))
        if result.status == "error":  # no log to show, and the table cuts the text short
            leg.notes.append(f"{leg.label}, {result.name}: {result.detail}")
        leg.results.append(result)
        failed = result.status != "ok"
        say(leg, f"{result.status:7s} {result.name} ({result.seconds:.1f}s) {result.detail}".rstrip())
    else:
        if options.variants and not failed:
            leg.results.append(StepResult("tests", "error", 0.0, "the workflow has no pytest step to slow down"))
    _packages_note(leg, options)
    return leg


def _unslowed(mode: str, info: dict) -> str:
    """Why a test that passed was not slowed in full, or "": its stall budget ran out, or - in the
    modes that add stalls - not one stall was added to it."""
    if info["outcome"] != "passed":
        return ""
    if info.get("budget_exhausted"):
        return "out of budget"
    return "without a stall" if mode in ("main", "background") and info.get("stalls") == 0 else ""


def _run_variants(leg: Leg, step: Step, options: Options, deadline: float) -> None:
    selection = _slow_selection(leg, step, options)
    if not selection:
        leg.unselected = True
        leg.results.append(StepResult(f"{step.name} [slow]", "skipped", 0.0, "no timer-dependent tests found"))
        say(leg, "skipped slow modes: no timer-dependent tests found")
        return
    only = leg.dir / "slow-only.txt"
    only.write_text("\n".join(selection) + "\n", encoding="utf-8")
    for variant in options.variants:
        if _ABORT.is_set():
            break
        report = leg.logs / f"slow-{variant.name}.json"
        run = dataclasses.replace(variant, report=report, addopts=[
            "-p", SLOW_PLUGIN, *variant.addopts, f"--slow-only={only.as_posix()}",
            f"--slow-report={report.as_posix()}"])
        result = do_run(leg, step, options, deadline, run)
        if report.is_file():
            leg.slow[variant.name] = json.loads(report.read_text(encoding="utf-8"))
            tests = leg.slow[variant.name].get("tests", {})
            bad = sorted(node for node, info in tests.items() if info["outcome"] not in ("passed", "skipped"))
            result.detail = f"{len(tests) - len(bad)} of {len(tests)} test(s) hold" + \
                (f"; fail: {bad[0]}" + (f" and {len(bad) - 1} more" if len(bad) > 1 else "") if bad else "")
            weak = [_unslowed(variant.name, info) for info in tests.values()]
            result.detail += "".join(f"; {weak.count(why)} {why}" for why in sorted(set(weak)) if why)
            data = leg.slow[variant.name]
            repeat = int(data.get("repeat") or 1) if data.get("mode") in ("clock", "repeat") else 1
            short = sorted(node for node, info in tests.items() if 0 < info.get("runs", repeat) < repeat)
            if short:
                leg.notes.append(f"{leg.label}, {variant.name}: {len(short)} test(s) ran fewer than {repeat} times "
                                 f"({short[0]}" + (f" and {len(short) - 1} more" if len(short) > 1 else "") + ")")
            missing = leg.slow[variant.name].get("unmatched") or []
            if missing:
                note = f"{leg.label}: no such test(s): {', '.join(missing[:5])}"
                if note not in leg.notes:
                    leg.notes.append(note)
                if not tests:
                    result.status, result.detail = "error", "none of the requested tests exist"
        elif result.status == "ok":
            result.status, result.detail = "error", "the slow-runner plugin wrote no report"
        leg.results.append(result)
        say(leg, f"{result.status:7s} {result.name} ({result.seconds:.1f}s) {result.detail}".rstrip())


def _packages_note(leg: Leg, options: Options) -> None:
    """Save the leg's package list and name the packages whose version differs from the ones the
    interpreter running this tool has - usually the everyday development environment."""
    if not leg.venv_python.is_file():
        return
    proc = subprocess.run([str(leg.venv_python), "-m", "pip", "list", "--format=json"], capture_output=True,
                          text=True, env=leg.base_env(options), stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        return
    (leg.logs / "packages.json").write_text(proc.stdout, encoding="utf-8")

    def normal(name: str) -> str:
        return re.sub(r"[-_.]+", "-", name).lower()

    here = {normal(dist.metadata["Name"] or ""): dist.version for dist in importlib.metadata.distributions()}
    differ = [f"{item['name']} {item['version']} (here {here[normal(item['name'])]})"
              for item in json.loads(proc.stdout)
              if normal(item["name"]) in here and here[normal(item["name"])] != item["version"]
              and normal(item["name"]) != "pip"]
    leg.packages = ", ".join(differ[:20]) + (f" and {len(differ) - 20} more" if len(differ) > 20 else "")


# --------------------------------------------------------------------------- planning and reporting

def default_root(clones: Path) -> Path:
    value = os.environ.get(ROOT_ENV)
    if value:
        return Path(value)
    return Path(clones.anchor) / "local-ci" if IS_WINDOWS else Path("/var/tmp/local-ci")


def check_root(root: Path, repos: list[Repo], sibling_names: set[str]) -> Path:
    root = root.resolve()
    for repo in repos:
        if root == repo.path or repo.path in root.parents:
            raise LocalCIError(f"the root {root} is inside the repository {repo.path}; choose a folder outside "
                               f"the repositories (--root or {ROOT_ENV})")
    probe = next(parent for parent in (root, *root.parents) if parent.is_dir())
    if git(probe, "rev-parse", "--is-inside-work-tree", check=False) == "true":
        raise LocalCIError(f"the root {root} is inside a git working tree; choose a folder outside the repositories")
    for parent in (root, *root.parents):
        for name in sorted(sibling_names):
            if (parent / name).exists():
                raise LocalCIError(
                    f"the root {root} sits below {parent}, which contains {name}: code that looks for {name} by "
                    f"walking up the tree would find that copy even if the workflow forgot to check it out. "
                    f"Choose a root elsewhere (--root or {ROOT_ENV}).")
    for repo in repos:
        if root == repo.path.parent or repo.path.parent in root.parents:
            raise LocalCIError(
                f"the root {root} sits in or below {repo.path.parent}, which holds the clone of {repo.name}: code "
                f"that looks for a package next door by walking up the tree would find a clone there even if the "
                f"workflow never checks it out. Choose a root elsewhere (--root or {ROOT_ENV}).")
    return root


def parse_python_args(values: list[str]) -> tuple[list[str], dict[str, str]]:
    wanted: list[str] = []
    explicit: dict[str, str] = {}
    for value in values:
        version, _, path = value.partition("=")
        if not re.fullmatch(r"\d+\.\d+", version):
            raise LocalCIError(f"--python {value!r}: expected MAJOR.MINOR or MAJOR.MINOR=PATH")
        if version not in wanted:
            wanted.append(version)
        if path:
            explicit[version] = path
    return wanted, explicit


def _base36(number: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    text = ""
    while True:
        number, rest = divmod(number, 36)
        text = digits[rest] + text
        if not number:
            return text


def run_token(root: Path) -> str:
    """A short name no other run under ``root`` uses; a leg's folders are named from it. The name is
    reserved by creating a folder, which only one of two runs started at the same moment can do."""
    number = int(time.time()) % 36 ** 3
    (root / "h").mkdir(parents=True, exist_ok=True)
    while True:
        token = _base36(number).rjust(3, "0")
        if not any(True for letter in "whtv" if (root / letter).is_dir()
                   for _taken in (root / letter).glob(token + "*")):
            try:
                (root / "h" / (token + "-")).mkdir()
                return token
            except FileExistsError:
                pass
        number = (number + 1) % 36 ** 3


def plan_legs(repos: list[Repo], options: Options, workflow: str, wanted: list[str], explicit: dict[str, str],
              run_dir: Path) -> list[Leg]:
    """One leg per repository, job and Python version. The legs get their folder names when the run starts."""
    legs: list[Leg] = []
    for repo in repos:
        jobs = parse_workflow(read_workflow(repo, options.source, workflow), f"{repo.name}/{workflow}")
        for job in jobs:
            unknown = [version for version in wanted if version not in job.versions]
            if unknown:
                raise LocalCIError(f"{repo.name}: Python {', '.join(unknown)} is not in the workflow's matrix "
                                   f"({', '.join(job.versions)})")
            for version in (wanted or job.versions):
                label = f"{repo.name} py{version}" + (f" {job.job_id}" if len(jobs) > 1 else "")
                leg = Leg(repo, job, version, run_dir / _slug(label), label, options.root.resolve(),
                          "plan" + _base36(len(legs)))
                found = find_python(version, options.root, explicit)
                if found:
                    leg.python, leg.python_full = found
                legs.append(leg)
    return legs


def sibling_names(legs: list[Leg]) -> set[str]:
    names: set[str] = set()
    for leg in legs:
        for step in leg.job.steps:
            if step.kind == "checkout" and step.repository:
                names.add(step.repository.rsplit("/", 1)[-1])
                if step.path:
                    names.add(Path(step.path).name)
    return names


def print_plan(legs: list[Leg], options: Options) -> None:
    for leg in legs:
        python = f"{leg.python} ({leg.python_full})" if leg.python else "NOT FOUND"
        print(f"\n{leg.label}: runs-on {leg.job.runs_on}; here {'Windows' if IS_WINDOWS else 'Linux'}; "
              f"Python {python}; time limit {leg.job.timeout_min:g} min")
        print(f"  workspace {leg.workspace}")
        for step in leg.job.steps:
            if step.kind == "checkout":
                source = options.siblings if step.repository else options.source
                print(f"  {step.number}. checkout {step.repository or leg.repo.name} ({source}) -> "
                      f"{step.path or '.'}")
            elif step.kind == "setup-python":
                print(f"  {step.number}. fresh virtual environment, Python {leg.version}")
            else:
                script = expand(step.run, leg.expressions()).strip().replace("\n", "\n       ")
                env = f"; env {', '.join(sorted(step.env))}" if step.env else ""
                print(f"  {step.number}. [{step.shell}; in {step.workdir or '.'}{env}] {step.name}\n       {script}")


def print_table(rows: list[list[str]], headers: list[str]) -> None:
    widths = [max(len(str(row[index])) for row in [headers, *rows]) for index in range(len(headers))]
    line = "  ".join(header.ljust(width) for header, width in zip(headers, widths)).rstrip()
    print(line)
    print("  ".join("-" * width for width in widths))
    for row in rows:
        print("  ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip())


def report(legs: list[Leg], run_dir: Path, slow: bool) -> int:
    print()
    rows = [[leg.repo.name, leg.python_full or leg.version, result.name, result.status,
             f"{result.seconds:.1f}s" if result.seconds else "", result.detail[:100]]
            for leg in legs for result in leg.results]
    print_table(rows, ["repository", "python", "step", "result", "time", "detail"])
    if slow:
        _report_slow(legs)
    notes: list[str] = []
    for leg in legs:
        for note in leg.notes:
            if note not in notes:
                notes.append(note)
    fresher: dict[str, list[str]] = {}
    for leg in legs:
        if leg.packages:
            fresher.setdefault(leg.packages, []).append(leg.label)
    for packages, labels in fresher.items():
        notes.append(f"{', '.join(labels)}: installed in other versions than the interpreter running this tool "
                     f"has: {packages}")
    if notes:
        print("\nNotes:")
        for note in notes:
            print(f"  - {note}")
    for leg in legs:
        for result in leg.results:
            if result.status in ("FAIL", "timeout", "error") and result.log:
                tail = _log_text(result.log).splitlines()[-LOG_TAIL_LINES:]
                print(f"\n--- {leg.label}: {result.name} ({result.status}); the end of {result.log}")
                print("\n".join(tail))
    bad = [leg for leg in legs if not leg.ok]
    for leg in bad:
        if leg.workspace.is_dir():
            print(f"\n{leg.label}: kept for a closer look - workspace {leg.workspace}, environment {leg.venv}")
    print(f"\n{len(legs) - len(bad)} of {len(legs)} leg(s) passed. Logs: {run_dir}")
    return 1 if bad else 0


def _report_slow(legs: list[Leg]) -> None:
    idle = sorted({leg.repo.name for leg in legs if leg.unselected})
    if idle:
        print(f"\nNo timer-dependent tests were selected in {', '.join(idle)}: nothing was slowed down there.")
    modes = sorted({mode for leg in legs for mode in leg.slow})
    partly: list[list[str]] = []
    rows: list[list[str]] = []
    for leg in legs:
        tests = sorted({node for data in leg.slow.values() for node in data.get("tests", {})})
        for node in tests:
            cells = []
            for mode in modes:
                info = leg.slow.get(mode, {}).get("tests", {}).get(node)
                if info is None:
                    cells.append("-")
                elif info["outcome"] in ("passed", "skipped"):
                    why = _unslowed(mode, info)
                    cells.append(("ok, " + why if why else "ok") if info["outcome"] == "passed" else "skip")
                else:
                    runs = info.get("runs", 1)
                    cells.append("FAIL" if runs <= 1 else f"FAIL {info.get('failed_runs', runs)}/{runs}")
            if any(cell.startswith("FAIL") for cell in cells):
                rows.append([leg.repo.name, leg.python_full or leg.version, node, *cells])
            elif any(cell.startswith("ok, ") for cell in cells):
                partly.append([leg.repo.name, leg.python_full or leg.version, node, *cells])
    if partly:
        print("\nTests that passed without the whole slowdown (out of budget: the stall budget ran out before the "
              "test ended; without a stall: the mode added no stall to it):")
        print_table(partly, ["repository", "python", "test", *modes])
        if not rows:
            return
    if rows or not idle:
        print("\nTests that do not hold on a slow runner:" if rows else "\nEvery selected test holds in every mode.")
    elif any(leg.slow for leg in legs):
        print("\nThe tests selected in the other repositories hold in every mode.")
    if rows:
        print_table(rows, ["repository", "python", "test", *modes])


def _reserved(root: Path) -> list[str]:
    """The names of the runs that are still going under ``root``: run_token() makes h/<name>- and
    the end of the run removes it. A run that was killed leaves its name behind for good, so a
    reservation older than RESERVATION_DAYS no longer counts."""
    cutoff = time.time() - RESERVATION_DAYS * 86400
    try:
        return [d.name[:-1] for d in (root / "h").iterdir()
                if d.name.endswith("-") and len(d.name) > 1 and d.stat().st_mtime > cutoff]
    except OSError:
        return []


def prune(root: Path, keep: int, current: Path) -> None:
    """Drop the oldest runs - their logs and whatever working folders they kept - beyond ``keep``.
    A run that still holds the name it reserved is going on: its folders stay."""
    runs = root / "runs"
    if not runs.is_dir():
        return
    old = sorted((d for d in runs.iterdir() if d.is_dir() and (d / RUN_MARKER).is_file() and d != current),
                 key=lambda d: d.name)
    live = _reserved(root)
    for folder in old[:max(len(old) - keep + 1, 0)]:
        try:
            tokens = json.loads((folder / RUN_MARKER).read_text(encoding="utf-8") or "[]")
        except (OSError, ValueError):
            tokens = []
        if any(isinstance(token, str) and token.startswith(name) for token in tokens for name in live):
            continue
        for token in tokens:
            if isinstance(token, str) and re.fullmatch(r"[0-9a-z]{2,12}", token):
                for letter in "whtv":
                    remove_tree(root / letter / token)
        remove_tree(folder)


def remove_tree(path: Path) -> None:
    def retry(function, target, _exc) -> None:
        try:
            os.chmod(target, 0o700)
            function(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(path, onexc=retry)


def clean_leg(leg: Leg, options: Options) -> None:
    if options.keep or not leg.ok:
        return
    for folder in leg.folders.values():
        remove_tree(folder)
    for name in ("_git", "_steps", "_plugin"):
        remove_tree(leg.dir / name)


# --------------------------------------------------------------------------- commands

def _options(args: argparse.Namespace) -> tuple[Options, list[Repo]]:
    clones = clones_dir(args.clones)
    repos = resolve_repos(args.repos, args.all, clones, args.workflow)
    root = Path(args.root) if args.root else default_root(clones)
    return Options(root=root, clones=clones, source=args.source, siblings=args.siblings, keep=args.keep,
                   verbose=args.verbose, pass_env=tuple(args.pass_env)), repos


def _execute(args: argparse.Namespace, options: Options, repos: list[Repo]) -> int:
    wanted, explicit = parse_python_args(args.python)
    options.root = options.root.resolve()
    run_dir = options.root / "runs" / (time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}")
    legs = plan_legs(repos, options, args.workflow, wanted, explicit, run_dir)
    check_root(options.root, repos, sibling_names(legs))
    if args.plan:
        print_plan(legs, options)
        return 0
    token = run_token(options.root)
    cores = os.cpu_count() or 1
    for number, leg in enumerate(legs):
        leg.token = token + _base36(number)
        leg.cpu = (options.cpu - number) % cores  # legs that run side by side do not share a busy core
    try:
        return _run_legs(args, options, legs, run_dir)
    finally:
        remove_tree(options.root / "h" / (token + "-"))


def _run_legs(args: argparse.Namespace, options: Options, legs: list[Leg], run_dir: Path) -> int:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / RUN_MARKER).write_text(json.dumps([leg.token for leg in legs]), encoding="utf-8")
    (run_dir / "legs.json").write_text(json.dumps({leg.label: {name: str(path) for name, path in leg.folders.items()}
                                                   for leg in legs}, indent=1), encoding="utf-8")
    runnable: list[Leg] = []
    for leg in legs:
        if leg.python is None:
            leg.results.append(StepResult(
                "interpreter", "error", 0.0,
                f"no Python {leg.version} found: put one under {options.root / 'python'} or pass "
                f"--python {leg.version}=PATH"))
        else:
            runnable.append(leg)
    print(f"{len(legs)} leg(s), {args.jobs} at a time; run folder {run_dir}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(args.jobs, 1)) as pool:
        futures = [pool.submit(run_leg, leg, options) for leg in runnable]
        try:
            for future in concurrent.futures.as_completed(futures):
                future.result()
        except KeyboardInterrupt:
            # Stop inside the pool block: leaving it waits for the legs, so they must be winding down.
            _ABORT.set()
            with _RUNNING_LOCK:
                running = list(_RUNNING)
            for proc in running:
                _kill_tree(proc)
            print("\ninterrupted", flush=True)
    code = report(legs, run_dir, bool(options.variants))
    for leg in legs:
        clean_leg(leg, options)
    prune(options.root, KEEP_RUNS, run_dir)
    return 130 if _ABORT.is_set() else code


def cmd_run(args: argparse.Namespace) -> int:
    options, repos = _options(args)
    return _execute(args, options, repos)


def cmd_slow(args: argparse.Namespace) -> int:
    options, repos = _options(args)
    modes = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    known = {"main": ["--slow-runner=main", f"--slow-stall={args.stall}", f"--slow-budget={args.budget}"],
             "background": ["--slow-runner=background", f"--slow-stall={args.background_stall}",
                            f"--slow-budget={args.budget}"],
             "clock": ["--slow-runner=clock", f"--slow-repeat={args.repeat}"],
             "repeat": ["--slow-runner=repeat", f"--slow-repeat={args.repeat}"],
             "load": ["--slow-runner=repeat", f"--slow-repeat={args.repeat}"]}
    unknown = [mode for mode in modes if mode not in known]
    if unknown or not modes:
        raise LocalCIError(f"--modes: choose from {', '.join(known)}")
    options.variants = tuple(Variant(mode, known[mode], pinned=mode == "load") for mode in modes)
    options.tests = tuple(args.tests)
    options.cpu = args.cpu if args.cpu is not None else max((os.cpu_count() or 1) - 1, 0)
    options.burners = args.burners
    return _execute(args, options, repos)


def cmd_timers(args: argparse.Namespace) -> int:
    clones = clones_dir(args.clones)
    repos = resolve_repos(args.repos, args.all, clones, args.workflow)
    everything: list[dict] = []
    rows: list[list[str]] = []
    for repo in repos:
        findings, node_ids = local_ci_timers.scan_tree(repo.path, tracked_only=True)
        for finding in findings:
            everything.append({"repository": repo.name, **dataclasses.asdict(finding)})
            rows.append([repo.name, f"{finding.file}:{finding.line}", finding.function, finding.kind,
                         f"{finding.value:g}", finding.code[:70]])
        print(f"{repo.name}: {len(findings)} place(s), {len(node_ids)} test(s)", file=sys.stderr)
    if args.json:
        Path(args.json).write_text(json.dumps(everything, ensure_ascii=False, indent=1), encoding="utf-8")
    if rows:
        print_table(rows, ["repository", "place", "function", "kind", "seconds", "code"])
    return 0


def cmd_pinned(args: argparse.Namespace) -> int:
    """Run a command on one CPU core shared with busy processes: real contention for the processor
    without loading the rest of the machine. Used by the slow command's "load" mode."""
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise LocalCIError("_pinned: no command")
    cpu = min(max(args.cpu, 0), 63)
    if IS_WINDOWS:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetProcessAffinityMask.argtypes = (ctypes.c_void_p, ctypes.c_size_t)
        kernel32.SetProcessAffinityMask(kernel32.GetCurrentProcess(), 1 << cpu)
    elif hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, {cpu})
    burners = [subprocess.Popen([sys.executable, "-I", "-c", "while True: pass"], stdin=subprocess.DEVNULL)
               for _ in range(max(args.burners, 0))]
    try:
        return subprocess.call(command, stdin=subprocess.DEVNULL)
    finally:
        for burner in burners:
            burner.kill()


def _common(parser: argparse.ArgumentParser, *, running: bool) -> None:
    parser.add_argument("repos", nargs="*", help="repository paths, or folder names next to this package's clone")
    parser.add_argument("--all", action="store_true", help="every clone next to this package that has the workflow")
    parser.add_argument("--clones", help=f"the folder that holds the clones (else {CLONES_ENV}, else the parent "
                                         "of this package's clone)")
    parser.add_argument("--workflow", default=WORKFLOW, help=f"workflow file inside the repository ({WORKFLOW})")
    if not running:
        return
    parser.add_argument("--python", action="append", default=[], metavar="VERSION[=PATH]",
                        help="run only these versions of the matrix; =PATH names the interpreter to use")
    parser.add_argument("--source", default="index",
                        help="what to test: index (default - what the next commit will contain), worktree "
                             "(tracked files as they are on disk) or any commit")
    parser.add_argument("--siblings", default="index",
                        help="the state of the other clones the workflow checks out: index (default), worktree, "
                             "origin (their default branch as last fetched) or a commit")
    parser.add_argument("--root", help=f"folder for the runs (else {ROOT_ENV}, else <drive>/local-ci)")
    parser.add_argument("--jobs", type=int, default=2, help="legs to run at the same time (2)")
    parser.add_argument("--keep", action="store_true", help="keep the environment and workspace of passed legs too")
    parser.add_argument("--plan", action="store_true", help="print what would run and stop")
    parser.add_argument("--verbose", action="store_true", help="show the output of the steps as they run")
    parser.add_argument("--pass-env", action="append", default=[], metavar="NAME",
                        help="let this variable of the current environment through to the steps (e.g. a proxy)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local_ci.py", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="run the workflow's steps the way the hosted runner does")
    _common(run, running=True)
    run.set_defaults(handler=cmd_run)
    slow = commands.add_parser("slow", help="run the timer-dependent tests on a simulated slow runner")
    _common(slow, running=True)
    slow.add_argument("--tests", action="append", default=[], metavar="NODEID",
                      help="run these tests instead of the ones the timers command finds")
    slow.add_argument("--modes", default="main,background,clock,load",
                      help="comma-separated: main (the test's thread stalls between its own lines), background "
                           "(the other threads are late), clock (coarse clocks, repeated), load (repeated on one "
                           "busy CPU core); also repeat (repeated, nothing else changed)")
    slow.add_argument("--stall", type=float, default=0.25, help="main mode: seconds per stall (0.25)")
    slow.add_argument("--background-stall", type=float, default=1.0, help="background mode: seconds per stall (1)")
    slow.add_argument("--budget", type=float, default=10.0, help="most seconds of stalls per test (10)")
    slow.add_argument("--repeat", type=int, default=20, help="clock, repeat and load modes: runs per test (20)")
    slow.add_argument("--burners", type=int, default=3, help="load mode: busy processes on the shared core (3)")
    slow.add_argument("--cpu", type=int, help="load mode: the core the first leg shares; the next legs take the "
                                              "cores before it (the last core)")
    slow.set_defaults(handler=cmd_slow)
    timers = commands.add_parser("timers", help="list the tests that depend on real time")
    _common(timers, running=False)
    timers.add_argument("--json", help="also write the list to this file")
    timers.set_defaults(handler=cmd_timers)
    pinned = commands.add_parser("_pinned")
    pinned.add_argument("--cpu", type=int, default=0)
    pinned.add_argument("--burners", type=int, default=3)
    pinned.add_argument("command", nargs=argparse.REMAINDER)
    pinned.set_defaults(handler=cmd_pinned)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except LocalCIError as exc:
        print(f"local_ci: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
