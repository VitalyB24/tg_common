"""Tests for the shared tg_common.log_redact (single-source log redaction)."""
import logging
import os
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
# {35} / \d{8,10} pattern silently MISSED (the audit hole this fix closes).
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
    record even when the per-bot redact() it was given does NOT (mirrors the
    consumer subclasses whose own _redact lacks the generic
    pattern — the base formatter must still scrub it)."""
    # redact() here only handles a URL form, like a drifted per-bot _redact.
    only_url = make_redactor(None)
    fmt = RedactingFormatter("%(message)s", redact=only_url)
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
