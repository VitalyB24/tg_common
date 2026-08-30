"""Tests for tg_common.tg_util.truncate / tag_safe_cut (shared outgoing-message
HTML-safe truncation used by all 7 bots' local _truncate)."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import tag_safe_cut, truncate

LIMIT = 4000


# ---- existing behaviour (characterization) ----

def test_short_text_passthrough():
    s = "<b>hi</b>"
    assert truncate(s, LIMIT) == s


def test_long_text_trimmed_with_suffix():
    out = truncate("a" * (LIMIT + 500), LIMIT)
    assert len(out) < LIMIT + 500
    assert "обрезано" in out


def test_orphan_lt_backed_up():
    # Cut lands inside "<b>" -> the orphan '<' must be backed out.
    text = "x" * (LIMIT - 20 - 1) + "<b>safe</b>" + "y" * 100
    out = truncate(text, LIMIT)
    assert out.rfind(">") >= out.rfind("<")     # no orphan '<'


# ---- NEW: truncate closes tags the cut left open (fails on old code) ----

def test_truncate_closes_open_tag():
    """A cut AFTER a complete <b> but BEFORE its </b> must close the tag, else TG
    rejects the unclosed entity with HTTP 400. Old truncate left <b> open."""
    out = truncate("<b>" + "x" * (LIMIT + 200) + "</b>", LIMIT)
    assert out.count("<b>") == out.count("</b>") == 1


def test_truncate_closes_nested_tags_in_reverse():
    out = truncate("<b><i>" + "y" * (LIMIT + 200) + "</i></b>", LIMIT)
    assert out.count("<b>") == out.count("</b>") == 1
    assert out.count("<i>") == out.count("</i>") == 1
    assert out.index("</i>") < out.index("</b>")    # inner closes before outer


def test_truncate_handles_anchor_tag():
    out = truncate('<a href="http://x/y">' + "z" * (LIMIT + 200) + "</a>", LIMIT)
    assert out.count("</a>") == 1


# ---- NEW (G5, audit 2026-06-10 r2): the cap is a hard cap ----

def test_truncate_never_exceeds_limit_with_nested_tags():
    """Closers appended by close_open_tags must count against the cap. The old
    code reserved a flat 20 chars, so ~10 tags open at the cut point overshot
    `limit` — past TG's hard 4096 ceiling when limit=4000+96-headroom."""
    nested = "<b><i><u><s><a><b><i><u><s><a>" + "z" * 300
    out = truncate("x" * 150 + nested, 200)
    assert len(out) <= 200


def test_truncate_tiny_limit_no_negative_slice():
    """limit=15 made the old slice negative (limit-20 == -5) — cutting from the
    END of the text and returning far MORE than the limit."""
    out = truncate("abcdefghij" * 10, 15)
    assert len(out) <= 15


# ---- regression guard: tag_safe_cut stays mid-stream-safe (must NOT auto-close) ----

def test_tag_safe_cut_does_not_auto_close():
    """tag_safe_cut is also used to SPLIT a stream into chunks: an open
    tag must ride into the NEXT chunk intact, so this primitive must NOT inject a
    closing tag. Only the terminal truncate() closes tags."""
    out = tag_safe_cut("<b>hello world", 100)
    assert out == "<b>hello world"
    assert "</b>" not in out
