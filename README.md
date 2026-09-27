# tg_common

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
| `bot_runtime` | What `bot.py` needs before the first update: crash logging for a console-less service, the keep-alive Bot-API session, environment loading (`<PREFIX>_TG_TOKEN` / `_CHAT_ID` / `_AUTH_CODE`), the rotating log file with the redacting formatter |
| `polling` | The getUpdates loop: offset and backoff helpers, the startup drain, `run_long_poll` with exponential backoff, the `409` floor and per-update isolation; how a poll is fetched and dispatched is passed in |
| `dispatch` | Per-chat serialization: a lock per chat registered only for authorized chats, and the serialized dispatch of one private-chat update |
| `scheduler` | The two idioms around periodic work: `run_ticker`, a named daemon thread that calls, logs a failure and pauses on a stop event; `Throttle`, "at most once per interval" as a stamp under a lock. What a tick does stays with the bot |
| `self_restart` | Self-restart building blocks for both platforms: the Windows command builder (WMI `Win32_Process.Create`) + the POSIX restart-marker write/consume for supervised runs (systemd `Restart=always`) |
| `log_redact` | Logging formatter that scrubs bot tokens and secrets out of log lines |

### Telegram

| Module | Purpose |
|---|---|
| `tg_client` | HTTP transport for the Bot API: the `tg()` POST with transient retries (fixed or exponential backoff), an optional wait-and-retry on a 429, a per-call timeout and attempt budget, a non-raising mode for callers that judge replies by `ok`; send / edit with a send fallback / answer-callback / getChat on top |
| `tg_files` | Multipart uploads (`sendDocument`, `sendPhoto`, …) with caption limits and transient retries, downloads via `getFile`, the `retry_after` of a 429 |
| `tg_auth` | 3-way authorization: ENV whitelist + one-time `/auth <code>` with persisted grants; `/whoami`, `/revoke`; anti-brute-force backoff |
| `tg_admin` | The owner's inline `adm:*` menu: who's connected, revoke a guest, restart, optional update hooks |
| `token_registry` | Short opaque tokens for callback payloads over the 64-byte limit: collision-retry minting, peek / pop / discard, an optional oldest-first cap, a pluggable token factory |

### Interface

| Module | Purpose |
|---|---|
| `tg_paging` | Page math for inline lists (plain and favourites-first) and the navigation row in the shapes the bots draw (wrap-around, edge buttons, arrows, chevrons, custom labels); the callback format stays the caller's |
| `kb_refresh` | Re-docking the bottom reply keyboard on start: a fingerprint per chat in a JSON file, a push only to the chats whose keyboard changed; the deploy scripts reset the owners' entries |
| `tg_util` | Small shared helpers: tag-aware truncation, atomic JSON writes, HTML escaping with a `None` policy, the ▰▱ fill bar, the ━ separator, the emoji-prefix strip for reply-keyboard labels, Russian plurals, `DD.MM.YYYY` dates and the Russian weekday / month tables |
| `tg_chart` | PNG bar charts for chat delivery (matplotlib, lazily imported) |

### Persistence

| Module | Purpose |
|---|---|
| `db` | SQLite for the bots that keep a database: `connect` with explicit PRAGMA knobs, a transaction-plus-close context, "add the column if it is missing", a key-value settings table with the bot's own policy for missing keys |
| `jsonstore` | JSON state files next to a bot: a loader that treats a missing file as the first start and a broken one as "start from the default", and a locked store with a lazy cache and atomic saves |

### Test scaffolding

| Module | Purpose |
|---|---|
| `testing` | What the bots' test suites share: the fake transport that records outgoing calls, the auth store pointed at a temp file, thread-pool doubles, accessors over the recorded calls, the network guard (no test leaves the process, the in-process socketpair asyncio needs aside; the report masks bot tokens the way the logs do), the attribute tripwire (a swapped-in object whose first use - attribute, call, path, string, `with`, iteration - fails with a hint, even when the code under test swallows the error) and the hard-exit guard (`os._exit` fails the run instead of ending it silently) |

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
real manifest is machine-specific and lives outside the repository. Scripts
are ASCII-only, Windows PowerShell 5.1 compatible; anything shown to a user
comes from the manifest.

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

## License

Apache-2.0 — see [LICENSE](LICENSE).

## Author

Vitali Butkevich — [LinkedIn](https://www.linkedin.com/in/vitalybutkevich)
