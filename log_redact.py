"""Shared log-redaction for the personal Telegram bots (single source of truth).

A Telegram API URL embeds the bot token in cleartext
(https://api.telegram.org/bot<token>/<method>); a requests/urllib3 exception puts
that URL into its repr and traceback, so a plain ``log.exception(...)`` leaks the
token straight into bot.log (which is zipped to cloud backup). Installing
``RedactingFormatter`` on every root handler is the single choke point that masks
it — plus the bare token and any bot-specific secret via an ``extra`` scrubber
(e.g. a Postgres password or API-key masker).

Replaces the five copy-pasted (and drifted) ``_RedactingFormatter`` classes that
used to live in each bot's ``bot.py``. Usage, at import time AFTER the logging
handlers are configured::

    from tg_logredact import install_redaction            # thin per-bot shim
    _redact = install_redaction(fmt=LOG_FMT, token=TG_TOKEN)              # token only
    _redact = install_redaction(fmt=LOG_FMT, token=TG_TOKEN, extra=redact_secrets)
    _redact = install_redaction(fmt=LOG_FMT, token=TG_TOKEN,              # + the /auth code
                                extra=mask_value(lambda: AUTH_CODE))

``mask_value`` builds such an ``extra`` for one secret known by value (the
/auth code): it masks the value as typed and as ``%r`` spells it.
``install_redaction`` returns the composed ``redact(s) -> str`` so existing
per-call-site ``_redact(...)`` uses keep working from one source. It is idempotent
and safe to call again — every call RE-installs the redacting formatter, so a
re-run of a bot's ``_setup_logging`` can never silently regress to a plain
formatter (the footgun this module was written to remove).
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence

log = logging.getLogger("tg-logredact")

# Telegram API URL form: /bot<digits>:<token-chars>. Masked even when the live
# token string is unknown to the redactor (e.g. a rotated/secondary token).
_BOT_URL_RE = re.compile(r"/bot\d+:[A-Za-z0-9_-]+")

# Generic shape of ANY Telegram bot token: a bot id (8-12 digits — modern ids
# exceed 10), a colon, then a 32-40 char secret. BotFather secret length VARIES —
# the example token in Telegram's own Bot API docs has a 34-char secret, so an
# exact {35} (and \d{8,10}) silently missed real-world tokens. Masks
# a *foreign* bare token (e.g. a user pasted another bot's token into a message
# this bot then logged) — the leak _BOT_URL_RE (URL only) and the own-token
# literal-replace both miss. The \b anchors + an 8+ digit id and a 32+ char
# base64url run keep it from matching ordinary "12:34:56" / "id:12345" / ratios.
_BOT_TOKEN_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{32,40}\b")
_TOKEN_MASK = "<redacted-token>"

Redactor = Callable[[object], str]


def _mask_any_token(text: str) -> str:
    """Mask every TG-bot-token-shaped substring. Idempotent: the placeholder is
    not token-shaped, so re-running (redact() AND the formatter both call this)
    is a no-op on already-masked text."""
    return _BOT_TOKEN_RE.sub(_TOKEN_MASK, text)


def make_redactor(token: str | None = None,
                  extra: Callable[[str], str] | Sequence[Callable[[str], str]] | None = None,
                  *, mask: str = "<redacted>") -> Redactor:
    """Return ``redact(s) -> str``: masks the TG token URL form, the bare own
    token (if given) AND any foreign bot-token-shaped string, then applies
    ``extra`` - a bot-specific secret scrubber, or a list / tuple of them, run
    in the order given. A raising scrubber is skipped (warned once per scrubber
    and redactor): the text keeps the base masking and what the other scrubbers
    did, and the ones after it still run — it must never take the
    whole log line down with it. ``mask`` is the placeholder written in place
    of the URL token and the own token (a consumer may pin its own)."""
    if extra is None:
        scrubbers: tuple[Callable[[str], str], ...] = ()
    elif callable(extra):
        scrubbers = (extra,)
    else:
        scrubbers = tuple(extra)
    warned: set[int] = set()

    def redact(s: object) -> str:
        text = _BOT_URL_RE.sub(f"/bot{mask}", str(s))
        if token:
            text = text.replace(token, mask)
        text = _mask_any_token(text)
        for n, scrub in enumerate(scrubbers):
            try:
                text = scrub(text)
            except Exception as e:
                # Raising out of the formatter loses EVERY record (handleError
                # spills raw msg/args to stderr instead). The base masking has
                # already run — degrading to it is the cheap direction.
                if n not in warned:
                    warned.add(n)  # set BEFORE logging → no recursion
                    log.warning("redact: extra scrubber raised %s — falling "
                                "back to base redaction (fix the extra "
                                "callable)", type(e).__name__)
        return text
    return redact


def mask_value(get_value: Callable[[], object], *, mask: str = "***") -> Callable[[str], str]:
    """Return ``scrub(text) -> str`` that masks one secret value - the bot's
    /auth code - wherever it stands in a log line. A handler's ``"/auth ***"``
    prefix mask covers the exact command only; a code typed any other way
    (bare, ``auth <code>``, inside a sentence, in the repr of a whole update,
    in a traceback) is caught here by value: as typed and in both spellings
    ``%r`` gives a string - with a quote of the value left as it is and with
    it escaped. Plug it into the redactor::

        _redact = make_redactor(TG_TOKEN, extra=mask_value(lambda: AUTH_CODE))

    ``get_value`` is called on every use, so a value that is bound, patched or
    rotated later is honoured; its result is taken as text and stripped, and an
    empty one masks nothing. An error raised by ``get_value`` is not caught
    here: under ``make_redactor`` it degrades to the base masking with one
    warning, like any raising ``extra``."""
    def scrub(text: str) -> str:
        value = str(get_value() or "").strip()
        if not value:
            return text
        # repr() of the value alone and repr() of a text that holds both kinds
        # of quote: the two ways %r can spell the characters of the value.
        spellings = {value, repr(value)[1:-1], repr("\"'" + value)[4:-1]}
        for spelling in sorted(spellings, key=len, reverse=True):
            text = text.replace(spelling, mask)
        return text
    return scrub


class RedactingFormatter(logging.Formatter):
    """``logging.Formatter`` that runs the fully-formatted record — message, args
    AND the exc_info traceback — through ``redact``, then masks any leftover
    foreign bot-token-shaped string. The single choke point covering every
    handler so no token/secret reaches the log file.

    The trailing :func:`_mask_any_token` pass is what makes this the *universal*
    choke point: a consumer that injects a drifted per-bot ``redact`` (some
    mask only the URL form plus their own token) still gets foreign bare tokens
    scrubbed here without changing its subclass."""

    def __init__(self, fmt: str | None = None, *, redact: Redactor,
                 datefmt: str | None = None) -> None:
        super().__init__(fmt, datefmt)
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        return _mask_any_token(self._redact(super().format(record)))


def install_redaction(*, fmt: str, token: str | None = None,
                      extra: Callable[[str], str] | None = None,
                      logger: logging.Logger | None = None) -> Redactor:
    """Set a ``RedactingFormatter`` on every handler of ``logger`` (root by
    default) and return the composed redactor. Idempotent: re-running it (or a
    bot's ``_setup_logging``) always re-installs the redacting formatter."""
    redact = make_redactor(token, extra)
    lg = logger or logging.getLogger()
    if not lg.handlers:
        # Wrapping zero handlers is a silent no-op: a handler attached later
        # logs PLAIN. Warn (via lastResort this lands on stderr) — noisy beats
        # a cleartext token in bot.log.
        log.warning("install_redaction: no handlers on %r — nothing wrapped; "
                    "call AFTER logging setup", lg.name)
    for h in lg.handlers:
        h.setFormatter(RedactingFormatter(fmt, redact=redact))
    return redact
