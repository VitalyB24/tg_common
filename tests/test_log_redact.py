"""Tests for the shared tg_common.log_redact (single-source log redaction)."""
import logging
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.log_redact import make_redactor, RedactingFormatter, install_redaction

TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
URL = f"https://api.telegram.org/bot{TOKEN}/sendMessage"

# A *foreign* bot's token (not TOKEN, not in URL form) — e.g. a user pasted
# another bot's token into a message that the bot then logged. Real TG tokens are
# <8-12 digit id>:<32-40 char secret> (length varies). Masked by the generic pattern.
FOREIGN1 = "1234567890:ZZHAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
FOREIGN2 = "987654321:ZZ-other_Token000000000000000000000"
# Canonical-length token: 11-digit id + 34-char secret — the shapes the old exact
# {35} / \d{8,10} pattern silently MISSED (the audit hole this fix closes). The
# redactor matches on shape alone, so the secret need not carry the real "AA"
# prefix — and must not: any AA-prefixed 34-char string here, even a synthetic
# one, trips GitHub's secret scanning on every edit of this line.
FOREIGN_34 = "13579246801:ZZHccccccccccccccccccccccccccccccc"


def test_redactor_masks_token_url():
    r = make_redactor(TOKEN)
    out = r(f"POST {URL} failed")
    assert TOKEN not in out
    assert "/bot<redacted>" in out


def test_redactor_masks_url_even_without_known_token():
    r = make_redactor(None)  # token unknown — still mask the URL form
    out = r(f"connection to {URL} refused")
    assert "AAE" not in out
    assert "/bot<redacted>" in out


def test_redactor_masks_bare_token():
    r = make_redactor(TOKEN)
    assert TOKEN not in r(f"bare leak {TOKEN} here")


def test_redactor_applies_extra():
    r = make_redactor(TOKEN, extra=lambda s: s.replace("hunter2", "***"))
    out = r("pg password hunter2")
    assert "hunter2" not in out and "***" in out


def test_redactor_accepts_non_str():
    r = make_redactor(TOKEN)
    assert r(RuntimeError(f"boom {URL}")) and TOKEN not in r(RuntimeError(URL))


def test_formatter_redacts_message_and_exc_info():
    r = make_redactor(TOKEN)
    fmt = RedactingFormatter("%(message)s", redact=r)
    rec = logging.LogRecord("t", logging.ERROR, __file__, 1, f"hit {URL}", None, None)
    assert TOKEN not in fmt.format(rec)


def test_install_redaction_is_idempotent_and_covers_handlers():
    lg = logging.getLogger("test_install_redaction")
    lg.handlers.clear()
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(message)s"))  # plain at first
    lg.addHandler(h)
    install_redaction(fmt="%(message)s", token=TOKEN, logger=lg)
    assert isinstance(h.formatter, RedactingFormatter)
    # Re-run (simulating a _setup_logging re-call) — must STILL be redacting.
    install_redaction(fmt="%(message)s", token=TOKEN, logger=lg)
    assert isinstance(h.formatter, RedactingFormatter)
    assert TOKEN not in h.formatter.format(
        logging.LogRecord("t", logging.INFO, __file__, 1, URL, None, None))


# --- Generic foreign-token redaction (the security hole this fix closes) -------
# make_redactor masks only the bot's OWN token (URL form + bare) + extra. A *bare
# foreign* token (another bot's token a user pasted into a message the bot logged)
# slipped through. Mask ANY token-shaped string: <8-10 digit id>:<35-char secret>.

def test_redactor_masks_foreign_bare_token():
    """(a) A foreign bare token (not our TOKEN, not URL form) is masked even when
    the redactor was built with a *different* / no own-token."""
    r = make_redactor(TOKEN)
    out = r(f"user sent me {FOREIGN1} and also {FOREIGN2}")
    assert FOREIGN1 not in out and FOREIGN2 not in out
    assert "<redacted-token>" in out


def test_redactor_masks_foreign_token_without_own_token():
    """Foreign token masked even when the redactor knows no own token at all."""
    r = make_redactor(None)
    assert FOREIGN1 not in r(f"leak {FOREIGN1}")


def test_formatter_masks_foreign_bare_token():
    """The choke-point formatter masks a foreign bare token in the formatted
    record even when the per-bot redact() it was given does NOT (mirrors a
    consumer subclass whose own _redact lacks the generic pattern — the base
    formatter must still scrub it).

    T7 (audit r11): the redact here must be REALLY drifted — URL form only, no
    generic token pass — so that only the formatter's own outer
    _mask_any_token() can possibly mask FOREIGN1 (make_redactor(None) already
    masks bare tokens itself and pinned nothing)."""
    def drifted(s):
        return re.sub(r"/bot\d+:[A-Za-z0-9_-]+", "/bot<redacted>", str(s))
    fmt = RedactingFormatter("%(message)s", redact=drifted)
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1,
                            "incoming: %s", (FOREIGN1,), None)
    out = fmt.format(rec)
    assert FOREIGN1 not in out and "<redacted-token>" in out


def test_foreign_redaction_preserves_own_token_and_url_masking():
    """(b) Regression guard: own bare token + URL form are STILL masked when the
    generic pattern is in play (own token is 36-char-secret here, so the two code
    paths are independent and must not stomp each other)."""
    r = make_redactor(TOKEN)
    out = r(f"own {TOKEN} via {URL} plus foreign {FOREIGN1}")
    assert TOKEN not in out          # own bare token masked (literal replace)
    assert "/bot<redacted>" in out   # URL form masked (_BOT_URL_RE)
    assert FOREIGN1 not in out       # foreign token masked (generic pattern)


def test_generic_pattern_does_not_touch_non_token_text():
    """(c) Ordinary colon+digit strings that are NOT tokens are left intact."""
    r = make_redactor(TOKEN)
    for benign in ("time 12:34:56", "id:12345", "2026-06-13 10:11:12",
                   "ratio 1234567890:1234567890", "shorthash 123456789:abcdef"):
        assert r(benign) == benign, benign


def test_extra_secrets_still_applied_with_generic_pattern():
    """(d) extra (bot-specific scrubber, e.g. PG password) is still applied."""
    r = make_redactor(TOKEN, extra=lambda s: s.replace("hunter2", "***"))
    out = r(f"pg pw hunter2 and token {FOREIGN1}")
    assert "hunter2" not in out and "***" in out
    assert FOREIGN1 not in out


def test_foreign_redaction_is_idempotent():
    """Masking twice (make_redactor's redact + formatter both apply it) must not
    re-mangle the placeholder."""
    r = make_redactor(TOKEN)
    once = r(f"x {FOREIGN1} y")
    assert r(once) == once


def test_formatter_redacts_rendered_traceback():
    """T8: the exc_info traceback is the module's raison d'être (a requests
    exception repr embeds the token URL) — pin that the rendered traceback is
    present in the output AND redacted."""
    r = make_redactor(TOKEN)
    fmt = RedactingFormatter("%(message)s", redact=r)
    try:
        raise RuntimeError(f"boom {URL}")
    except RuntimeError:
        ei = sys.exc_info()
    rec = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", None, ei)
    out = fmt.format(rec)
    assert "RuntimeError" in out and "test_log_redact" in out   # traceback rendered
    assert TOKEN not in out
    assert "/bot<redacted>" in out


# --- S2: a broken `extra` scrubber must not black out logging ------------------

def test_broken_extra_does_not_black_out_logging():
    """S2: an `extra` scrubber that raises used to make format() raise for EVERY
    record — the handler delivered nothing (bot.log goes dark) while stdlib
    handleError spilled the raw msg/args to stderr. The base redaction (URL +
    token masking) runs BEFORE extra, so falling back to that text loses only
    the extra scrub, never the line and never the base masking."""
    import io

    def boom(s):
        raise RuntimeError("scrubber broke")

    lg = logging.getLogger("test_broken_extra")
    lg.propagate = False
    lg.handlers.clear()
    stream = io.StringIO()
    lg.addHandler(logging.StreamHandler(stream))
    install_redaction(fmt="%(message)s", token=TOKEN, extra=boom, logger=lg)
    lg.warning("hit %s", URL)
    out = stream.getvalue()
    assert "api.telegram.org" in out          # the line REACHED the handler
    assert TOKEN not in out                   # base masking still applied
    assert "/bot<redacted>" in out


def test_broken_extra_warns_once(caplog):
    """The broken-scrubber condition is reported loudly — but only once per
    redactor, not per log line (a hot log path must not double itself)."""
    def boom(s):
        raise RuntimeError("scrubber broke")

    r = make_redactor(TOKEN, extra=boom)
    with caplog.at_level(logging.WARNING, logger="tg-logredact"):
        assert "/bot<redacted>" in r(f"first {URL}")
        r("second")
    warns = [rec for rec in caplog.records if "extra scrubber" in rec.getMessage()]
    assert len(warns) == 1


# --- S5: install_redaction on a handlerless logger must say so ----------------

def test_install_redaction_warns_when_no_handlers(caplog):
    """S5: with zero handlers install_redaction wraps nothing — a silent no-op
    that leaves later-attached handlers plain (token reaches the log in clear).
    It must warn instead of no-opping silently."""
    lg = logging.getLogger("test_install_no_handlers")
    lg.handlers.clear()
    with caplog.at_level(logging.WARNING, logger="tg-logredact"):
        install_redaction(fmt="%(message)s", token=TOKEN, logger=lg)
    assert any("no handlers" in rec.getMessage() for rec in caplog.records)


def test_install_redaction_no_warning_with_handlers(caplog):
    lg = logging.getLogger("test_install_with_handler")
    lg.handlers.clear()
    lg.addHandler(logging.StreamHandler())
    with caplog.at_level(logging.WARNING, logger="tg-logredact"):
        install_redaction(fmt="%(message)s", token=TOKEN, logger=lg)
    assert not any("no handlers" in rec.getMessage() for rec in caplog.records)


def test_redactor_masks_realistic_34char_and_11digit_token():
    """Audit-fix regression: real TG tokens have variable-length secrets (the
    canonical BotFather token is 34 chars) and modern bot ids exceed 10 digits.
    The old exact `{35}` / `\\d{8,10}` pattern double-missed FOREIGN_34, leaking it
    into bot.log. Both the redactor and the choke-point formatter must mask it."""
    assert FOREIGN_34 not in make_redactor(TOKEN)(f"user pasted {FOREIGN_34} oops")
    assert FOREIGN_34 not in make_redactor(None)(f"leak {FOREIGN_34}")
    fmt = RedactingFormatter("%(message)s", redact=make_redactor(None))
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1, "got %s",
                            (FOREIGN_34,), None)
    out = fmt.format(rec)
    assert FOREIGN_34 not in out and "<redacted-token>" in out


def test_make_redactor_custom_mask_for_url_and_own_token():
    from tg_common.log_redact import make_redactor
    token = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    redact = make_redactor(token, mask="<TG_TOKEN>")
    out = redact(f"pool /bot{token}/getUpdates and bare {token}")
    assert "ZZEaaaa" not in out
    assert "/bot<TG_TOKEN>/getUpdates" in out
    assert "bare <TG_TOKEN>" in out
