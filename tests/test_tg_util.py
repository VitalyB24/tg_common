"""Tests for tg_common.tg_util: truncate / tag_safe_cut (shared outgoing-message
HTML-safe truncation used by all 7 bots' local _truncate), atomic_write_json and
callback_message_or_ack."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import (atomic_write_json, callback_message_or_ack,
                               tag_safe_cut, truncate)

LIMIT = 4000


# ---- existing behaviour (characterization) ----

def test_short_text_passthrough():
    s = "<b>hi</b>"
    assert truncate(s, LIMIT) == s


def test_long_text_trimmed_with_suffix():
    out = truncate("a" * (LIMIT + 500), LIMIT)
    assert len(out) <= LIMIT          # the cap is hard (flat text lands exactly on it)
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


# ---- T6: tag_safe_cut back-up branch (used standalone by stream splitters) --

def test_tag_safe_cut_backs_out_of_half_open_tag():
    assert tag_safe_cut("xxx<b", 5) == "xxx"    # cut inside '<b' → back to before '<'
    assert tag_safe_cut("a<b>c", 4) == "a<b>"   # cut right after '>' → untouched
    assert tag_safe_cut("<b", 1) == ""          # the whole prefix is a half-tag


# ---- T4: atomic_write_json atomicity contract ---------------------------------

def test_atomic_write_failed_serialisation_leaves_target_intact(tmp_path):
    """A non-serialisable object must raise AND leave the existing target
    byte-for-byte intact (a direct open(path, "w") would truncate it first) —
    this is the README's «surviving crashes» claim, observed."""
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    with pytest.raises(TypeError):
        atomic_write_json(str(target), {"x": object()})
    assert target.read_text(encoding="utf-8") == '{"old": true}'
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]   # no tmp orphans


def test_atomic_write_failed_replace_cleans_tmp_and_raises(tmp_path, monkeypatch):
    import tg_common.tg_util as tu
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")

    def broken_replace(src, dst):
        raise OSError("disk detached")

    monkeypatch.setattr(tu.os, "replace", broken_replace)
    with pytest.raises(OSError):
        atomic_write_json(str(target), {"new": 1})
    assert target.read_text(encoding="utf-8") == '{"old": true}'
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_atomic_write_success_replaces_and_leaves_no_tmp(tmp_path):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    atomic_write_json(str(target), {"new": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"new": 1}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


# ---- T5: callback_message_or_ack ----------------------------------------------

def test_callback_with_message_returns_it_without_ack():
    acks = []
    msg = {"chat": {"id": 1}, "message_id": 2}
    assert callback_message_or_ack({"id": "cb1", "message": msg}, acks.append) is msg
    assert acks == []


def test_callback_without_message_acks_by_id():
    acks = []
    assert callback_message_or_ack({"id": "cb1"}, acks.append) is None
    assert acks == ["cb1"]


def test_callback_non_dict_acks_empty():
    acks = []
    assert callback_message_or_ack(None, acks.append) is None
    assert callback_message_or_ack("junk", acks.append) is None
    assert acks == ["", ""]


def test_callback_dict_without_id_acks_empty():
    acks = []
    assert callback_message_or_ack({"data": "x"}, acks.append) is None
    assert acks == [""]
