# tg_common

Русская версия: [README.ru.md](README.ru.md)

The shared runtime package behind a fleet of personal Telegram bots.
Pure Python (3.12 or newer), stdlib-first; one hard dependency (`requests`), one lazy one
(`matplotlib`, imported only inside the chart call).

## Modules

| Module | Purpose |
|---|---|
| `tg_auth` | 3-way authorization: ENV whitelist + one-time `/auth <code>` with persisted grants; `/whoami`, `/revoke`; anti-brute-force backoff |
| `tg_admin` | The owner's inline `adm:*` menu: who's connected, revoke a guest, restart, optional update hooks |
| `tg_client` | HTTP transport for the Bot API: pooled `requests.Session`, retries, message truncation |
| `log_redact` | Logging formatter that scrubs bot tokens and secrets out of log lines |
| `tg_chart` | PNG bar charts for chat delivery (matplotlib, lazily imported) |
| `self_restart` | Self-restart building blocks for both platforms: the Windows command builder (WMI `Win32_Process.Create`) + the POSIX restart-marker write/consume for supervised runs (systemd `Restart=always`) |
| `tg_util` | Small shared helpers: tag-aware truncation, atomic JSON writes, token generation |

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
no packaging, no submodules.

## Rules for consumers

- This repo is the **single source of truth**. A consumer never forks it and
  never edits the file its shim points at; fixes land here first.
- Consumers pull, they don't fork: once a change lands here, `git pull` the
  sibling clone on the target machine and restart whatever uses it.
- CI on the consumer side should check this repository out into its workspace,
  so its checks always run against the package's own repository rather than a copy.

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
