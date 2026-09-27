"""Shared modules for the 7 personal Telegram bots (single source of truth).

Contains tg_auth (auth-by-code + exponential brute-force backoff), tg_admin
(inline owner admin menu), tg_client (the shared Bot-API transport, with the
retry / 429 / timeout policy set per bot), tg_util (truncate / tag-safe HTML cut /
atomic JSON write), log_redact (token/secret scrubbing for bot.log), tg_chart
(lazy matplotlib PNG bar charts), self_restart (the detached restart trigger
and the POSIX restart marker), bot_runtime (crash logging, HTTP session,
environment, rotating log), polling (startup drain + the long-poll loop),
dispatch (per-chat serialized dispatch), scheduler (the background tick loop
and the throttle stamp), tg_files (multipart uploads,
getFile downloads, 429 retry_after), token_registry (short tokens for long
callback payloads), tg_paging (page math and the navigation row of inline
lists), kb_refresh (re-docking the bottom reply keyboard on start by
fingerprint), db (SQLite connect knobs, schema helpers, a key-value settings
table), jsonstore (tolerant JSON loading, atomic saving) and testing (the
fake transport, auth-store isolation, pool doubles, the network guard, the
attribute tripwire and the hard-exit guard the suites share). The deploy/
folder holds the shared Windows Scheduled-Task scripts driven by a machine
manifest. Each bot keeps a thin shim
(e.g. tg_auth.py / tg_admin.py) that aliases to these via sys.modules, so
`import tg_auth` resolves here and any test attribute-patching targets the real
implementation transparently.
"""
