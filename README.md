# tg_common

[![CI](https://github.com/VitalyB24/tg_common/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/VitalyB24/tg_common/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Русская версия: [README.ru.md](README.ru.md)

The shared runtime package behind a fleet of personal Telegram bots.
Pure Python (3.12 or newer), stdlib-first; one hard dependency (`requests`), one lazy one
(`matplotlib`, imported only inside the chart call).

## Modules

Grouped by what a bot reaches for. Every module is importable on its own
(`from tg_common.<module> import ...`); nothing loads the rest. The deploy
scripts for Windows Scheduled Tasks are described in
[Deploy scripts (Windows)](#deploy-scripts-windows) below.

### Runtime and the poll loop

| Module | Purpose |
|---|---|
| `bot_runtime` | What `bot.py` needs before the first update: crash logging for a console-less service and the thread pool that logs its workers' exceptions (`LoggingPool`), the keep-alive Bot-API session, environment loading (`<PREFIX>_TG_TOKEN` / `_CHAT_ID` / `_AUTH_CODE`), the rotating log file with the redacting formatter, the bot's own username from `getMe` with a fallback (`resolve_bot_username`) |
| `polling` | The getUpdates loop: offset and backoff helpers, the startup drain, `run_long_poll` with exponential backoff, the `409` floor and per-update isolation; how a poll is fetched and dispatched is passed in |
| `dispatch` | Per-chat serialization: a lock per chat registered only for authorized chats, and the serialized dispatch of one private-chat update |
| `scheduler` | The two idioms around periodic work: `run_ticker`, a named daemon thread that calls, logs a failure and pauses on a stop event; `Throttle`, "at most once per interval" as a stamp under a lock. What a tick does stays with the bot |
| `self_restart` | Self-restart building blocks for both platforms: the Windows command builder (WMI `Win32_Process.Create`) + the POSIX restart-marker write/consume for supervised runs (systemd `Restart=always`) |
| `log_redact` | Logging formatter that scrubs bot tokens and secrets out of log lines; `mask_value` builds the scrubber for a secret known by value - the `/auth` code, masked as typed and as `%r` spells it |

### Telegram

| Module | Purpose |
|---|---|
| `tg_client` | HTTP transport for the Bot API: the `tg()` POST with transient retries (fixed or exponential backoff), an optional wait-and-retry on a 429, a per-call timeout and attempt budget, a non-raising mode for callers that judge replies by `ok`; on top: send, edit with a send fallback when the target is gone (`message to edit not found`, `message can't be edited`, `MESSAGE_ID_INVALID`), delete that tells whether the message is gone (`delete_message`: deleted now or absent already), answer-callback, the best-effort chat action (`send_chat_action`), and getChat as a display name (`resolve_chat_name`: first name, last name, @username, the `title` of a group); `error_description` gives the Bot API's own description of a refused call out of the raised error (the `description` of the JSON body, else the raw text) |
| `tg_files` | Multipart uploads (`sendDocument`, `sendPhoto`, …) with caption limits and transient retries, downloads via `getFile`, the `retry_after` of a 429 |
| `tg_auth` | 3-way authorization: ENV whitelist + one-time `/auth <code>` with persisted grants (on Windows the read of the grant file at start is retried while another process holds the file for a moment); `/whoami`, `/revoke`; anti-brute-force backoff |
| `tg_admin` | The owner's inline `adm:*` menu: who's connected, revoke a guest, restart, optional update hooks |
| `token_registry` | Short opaque tokens for callback payloads over the 64-byte limit: collision-retry minting, peek / pop / discard, an optional oldest-first cap, a pluggable token factory |

### Interface

| Module | Purpose |
|---|---|
| `tg_paging` | Page math for inline lists (plain and favourites-first) and the navigation row in the shapes the bots draw (wrap-around, edge buttons, arrows, chevrons, custom labels); the callback format stays the caller's |
| `kb_refresh` | Re-docking the bottom reply keyboard on start: a fingerprint per chat in a JSON file, a push only to the chats whose keyboard changed; the deploy scripts reset the owners' entries |
| `tg_util` | Small shared helpers: tag-aware truncation; the long-message splitter `split_for_tg` (cuts at a section separator, a paragraph, a line or a space, else tag-safely at the limit; every chunk is valid HTML on its own) and `send_long`, which sends the chunks with the keyboard on the last one; `tag_safe_flush_split`, the tag-safe boundary of a streamed buffer; `sent_msg_id`, the message id out of a sendMessage reply that may be `{"ok": false}`; atomic text and JSON writes (`atomic_write_text` / `atomic_write_json`: temp file, fsync, `os.replace`; on Windows a replace refused while another process holds the file is retried for up to 0.62 s), HTML escaping with a `None` policy, the ▰▱ fill bar, the ━ separator, the emoji-prefix strip for reply-keyboard labels, Russian plurals, `DD.MM.YYYY` dates and the Russian weekday / month tables |
| `tg_chart` | PNG bar charts for chat delivery (matplotlib, lazily imported) |

### Persistence

| Module | Purpose |
|---|---|
| `db` | SQLite for the bots that keep a database: `connect` with explicit PRAGMA knobs, a transaction-plus-close context, "add the column if it is missing", a key-value settings table with the bot's own policy for missing keys |
| `jsonstore` | JSON state files next to a bot: a loader that treats a missing file as the first start and a broken one as "start from the default", and a locked store with a lazy cache and atomic saves; on Windows a read or a save refused while another process holds the file for a moment is retried before the loader falls back or the save fails |

### Test scaffolding

| Module | Purpose |
|---|---|
| `testing` | What the bots' test suites share: the fake transport that records outgoing calls, the fake HTTP session and reply for the transport tests (`FakeSession` / `FakeResponse` / `install_fake_session`; the reply serves a streamed download too: headers and `iter_content`), the HTTPError of a call the Bot API refused (`bot_api_error`: one body behind `response.text` and `response.json()`), the update builders `cb_update` / `msg_update`, the auth store pointed at a temp file (`isolate_auth`; the conftest recipe in the module docstring makes it an autouse fixture), thread-pool doubles, accessors over the recorded calls (`texts`, `edits`, `acks`, the toasts `ack_texts`) and over an inline keyboard (`kb_buttons` / `kb_callbacks` / `kb_texts`), the overlap probe for lock tests (`OverlapProbe`: do two calls ever run the guarded step at once - decided by events, without a sleep in the test), the network guard (no test leaves the process, the in-process socketpair asyncio needs aside; the report masks bot tokens the way the logs do), the attribute tripwire (a swapped-in object whose first use - attribute, call, path, string, `with`, iteration - fails with a hint, even when the code under test swallows the error), the hard-exit guard (`os._exit` fails the run instead of ending it silently) and the guard-probe runner with its report check (`run_guard_probe` / `assert_guard_report`: a child pytest proves the guards' teardown verdicts from outside) |

### Tools

| Module | Purpose |
|---|---|
| `tools/check_proxy_discipline` | The static check behind every bot's `tools/check_proxy_discipline.py`: in a module split out of `bot.py`, a function that reaches for a bare global (neither local, nor bound at the module's top level, nor a builtin - a missed call-time `import bot` / proxy prefix, or a write-only `global X`) is a violation. Two layouts share the analysis: `flat` (the top-level modules of a bot, star-import modules skipped with a note) and `package` (the controller modules of a package, by pattern or by the `_bot_proxy` marker). Also a CLI: `python -m tg_common.tools.check_proxy_discipline --root DIR [--layout package --package NAME --pattern GLOB]` |
| `tools/local_ci` | Repeats a repository's CI workflow on the developer's machine before a push: reads the repository's own `.github/workflows/ci.yml` on every run (the steps, their order, shells and environment variables; a construct it cannot reproduce stops the run instead of being skipped), exports the code from git - the index by default, never the working tree - into a workspace laid out as the workflow lays it out, builds a fresh virtual environment, an empty home folder and an environment from scratch for each Python version, runs the steps and prints one table: repository, Python version, step. Commands `run`, `slow` and `timers`; `python tools/local_ci.py --help` |
| `tools/local_ci_slow` | The pytest plugin behind `local_ci.py slow`: it stalls the test's own thread between its lines, makes the other threads late, makes the clocks tick 64 times a second or repeats the test, so that a test racing a short timer fails every time here instead of now and then on CI |
| `tools/local_ci_timers` | The scanner behind `local_ci.py timers`: lists the places in test files that depend on real time (a fixed sleep under a second, a wait or a delay under 0.2 s, an assert on measured time) and the tests they belong to |

## How the bots consume it

Each bot carries one-file **shim modules** (`tg_auth.py`, `tg_admin.py`, …) that
walk **up** the directory tree until they find a folder containing `tg_common/`,
put that folder on `sys.path`, and alias themselves to the shared
implementation. So deployment is just placement:

```
bots/                   ← any parent folder: ~/bots, /srv/bots, C:\bots, …
├── tg_common/          ← clone of this repo (the folder name must stay tg_common)
├── some-bot/
└── another-bot/
```

Clone this repo as a **sibling of the bot folders** and every bot picks it up —
no packaging, no submodules. A bot module that `bot.py` imports before its own
shim line (a render or views module) reaches the package the same way: it
imports any shim first (`import tg_auth  # noqa: F401`), which puts the folder
on `sys.path` before the first `from tg_common... import`.

### The checker forwarder

A bot does not copy the proxy-discipline checker: its
`tools/check_proxy_discipline.py` is a forwarder that finds `tg_common`
(already importable, or a sibling of the bot folder or of the current
directory) and calls `run` with the bot's layout. CI keeps calling the bot's
own file, and a fix to the checker lands here once:

```python
"""Forwarder: the checker lives in tg_common/tools (single source of truth)."""
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_tg_common() -> bool:
    try:
        import tg_common  # noqa: F401  (PYTHONPATH / already importable)
        return True
    except ImportError:
        pass
    for start in (REPO_ROOT, Path(os.getcwd()).resolve()):
        for cand in (start, *start.parents):
            if (cand / "tg_common" / "__init__.py").is_file():
                sys.path.insert(0, str(cand))
                return True
    return False


if not _find_tg_common():
    print("check_proxy_discipline: tg_common not found (sibling folder or PYTHONPATH)")
    sys.exit(2)

from tg_common.tools.check_proxy_discipline import flat_modules, run  # noqa: E402

sys.exit(run(REPO_ROOT, flat_modules(REPO_ROOT), layout="flat",
             hint="missing call-time 'import bot' / bot. prefix?"))
```

A bot with a package layout ends with `package_modules(REPO_ROOT, "<package>",
PATTERNS)` (its own pattern list), `layout="package"` and
`hint="missing bot./tasks. proxy prefix?"` instead. A test that copies the
bot's `tools/` into a sandbox runs the forwarder with `PYTHONPATH` set to the
folder holding `tg_common`, since the walk-up from the sandbox finds nothing.

## Rules for consumers

- This repo is the **single source of truth**. A consumer never forks it and
  never edits the file its shim points at; fixes land here first.
- Consumers pull, they don't fork: once a change lands here, `git pull` the
  sibling clone on the target machine and restart whatever uses it.
- CI on the consumer side should check this repository out into its workspace,
  so its checks always run against the package's own repository rather than a copy.

## Deploy scripts (Windows)

`deploy/` holds the Scheduled-Task scripts the bots used to carry one copy each:
`install-task.ps1`, `uninstall-task.ps1`, `restart-task.ps1` (elevates itself,
one UAC prompt, restarts several bots in one go, reports the code each bot is
restarted on: the checkout ids of the bot folder and of the shared packages, or
the newest source file for a folder that is not a checkout; `-Redock`
re-attaches the owners' bottom keyboard), `self-restart.ps1` (the detached restart a bot
triggers from its admin menu, with an idle wait on the bot's busy flag),
`run-foreground.ps1` and `list-users.ps1`. Every script takes `-Bot <name>`
and reads the bot's task name, folder, environment variable names and notice
texts from a manifest: `bots.json` in the folder above `tg_common` (or the
path in `TG_BOTS_MANIFEST`). `deploy/bots.example.json` shows the shape; the
real manifest is machine-specific and lives outside the repository. The
optional `keep_processes` key lists scripts of the bot folder that run as
processes of their own - a side job that has to outlive a restart: such a
process is left running when the bot is stopped and is not taken for the
started bot. A script is named by its path below the bot folder
(`tools\side_job.py`); a name that is only a part of that path does not
count. The deploy scripts are ASCII-only, Windows PowerShell 5.1 compatible;
anything shown to a user comes from the manifest.

## Development

```
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q
python -m ruff check .
```

The tests cover the edge cases that earlier audits turned up: auth comparing
encoded bytes so a non-ASCII code cannot break the check, tokens redacted from
tracebacks, JSON written atomically so a crash leaves no half-file, and charts
rendered on a machine with no display.

### The CI run, on this machine

`tools/local_ci.py` repeats a repository's CI workflow locally, before
anything is pushed - for this package and for every repository that keeps a
clone of it next door. It reads the repository's own
`.github/workflows/ci.yml` on every run, takes the code from the git index
(what the next commit will contain, without untracked files), lays the
workspace out the way the workflow does, and for each Python version of the
matrix builds a fresh environment with the newest packages the requirement
files allow; then it runs the workflow's steps with the workflow's
environment variables and prints one table: repository, Python version, step.

```
python tools/local_ci.py run
python tools/local_ci.py run --all
python tools/local_ci.py run --python 3.12
python tools/local_ci.py run --source HEAD
python tools/local_ci.py slow
python tools/local_ci.py timers
```

`run` alone takes every step of this repository on both Python versions;
`--all` takes every clone next to this one that has a workflow, `--python`
keeps one version, `--source HEAD` tests the last commit instead of the
index. `slow` runs the timer-dependent tests on a simulated slow CI machine,
`timers` lists those tests.

It needs PyYAML (in `requirements-dev.txt`), an interpreter of each matrix
version (`--python 3.12=PATH`, a `LOCAL_CI_PYTHON_3_12` variable, a copy
under `<root>/python/`, the `py` launcher or `python3.12` on PATH) and a root
folder outside the repositories for its environments (`LOCAL_CI_ROOT`). An
interpreter named with `--python` or the variable is used or refused: one
that is missing or of another version stops the run and is never replaced
by the next place in that list. The
root must not sit below a folder that holds the clones: code that looks for a
neighbouring package by walking up the tree would find the real clone there
even when a workflow forgot to check it out. CI for this package runs on
Ubuntu: a local run on Windows checks the Python versions, the fresh packages
and the committed file set, but not what depends on the operating system.

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).

## Author

Vitali Butkevich — [LinkedIn](https://www.linkedin.com/in/vitalybutkevich)
