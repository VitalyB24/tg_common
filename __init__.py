"""Shared modules for the 7 personal Telegram bots (single source of truth).

Contains tg_auth (auth-by-code + exponential brute-force backoff), tg_admin
(inline owner admin menu), tg_client (shared Bot-API transport for the bots
whose layer is genuinely identical), tg_util (truncate / tag-safe HTML cut /
atomic JSON write), log_redact (token/secret scrubbing for bot.log), tg_chart
(lazy matplotlib PNG bar charts) and self_restart (idle-gated elevated restart
helper). Each bot keeps a thin shim
(e.g. tg_auth.py / tg_admin.py) that aliases to these via sys.modules, so
`import tg_auth` resolves here and any test attribute-patching targets the real
implementation transparently.
"""
