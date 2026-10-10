"""Tests for the long-message path of tg_common.tg_util: tag_safe_flush_split
(the tag-safe boundary of a streamed buffer), split_for_tg (the chunk splitter
the bots share: the boundary tiers, the HTML invariants, termination),
send_long (the keyboard on the last chunk) and sent_msg_id."""
import os
import random
import re
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import (SEP, close_open_tags, send_long, sent_msg_id, split_for_tg,
                               tag_safe_flush_split)

_TAG = re.compile(r"</?[a-zA-Z][\w-]*(?:\s[^>]*)?>")


def _text_only(s: str) -> str:
    """What the reader sees, tags and whitespace aside: the invariant a split
    keeps (whitespace at a cut is trimmed, a healed span adds a tag pair)."""
    return re.sub(r"\s+", "", _TAG.sub("", s))


def _balanced(s: str) -> bool:
    return close_open_tags(s) == s


def _split(text, limit, *, sep=None, timeout=10.0):
    """split_for_tg on a daemon thread: a split that spins (an iteration that
    consumes nothing) fails the test instead of hanging the session."""
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("chunks", split_for_tg(text, limit, sep=sep)),
                         daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "split_for_tg did not terminate"
    return out["chunks"]


def _check(text, limit, *, sep=None):
    """The invariants of every split of a text over the limit; returns the chunks."""
    chunks = _split(text, limit, sep=sep)
    assert all(len(c) <= limit for c in chunks), [len(c) for c in chunks]
    assert all(c for c in chunks), chunks
    assert all(_balanced(c) for c in chunks), [c for c in chunks if not _balanced(c)]
    assert _text_only("".join(chunks)) == _text_only(text)
    return chunks


# ---- tag_safe_flush_split -------------------------------------------------------

def test_flush_split_no_open_tag_keeps_all():
    assert tag_safe_flush_split("plain <b>bold</b> done") == ("plain <b>bold</b> done", "")


def test_flush_split_open_tag_without_close_carries_tail():
    assert tag_safe_flush_split("done <b>tail") == ("done ", "<b>tail")


def test_flush_split_only_the_unclosed_tag_carries():
    assert tag_safe_flush_split("a <b>x</b> b <code>unfinished") == ("a <b>x</b> b ", "<code>unfinished")


def test_flush_split_carries_from_the_earliest_open_tag_of_a_nest():
    assert tag_safe_flush_split("x <b>y <i>z</i> w") == ("x ", "<b>y <i>z</i> w")


def test_flush_split_half_streamed_lt_carries():
    assert tag_safe_flush_split("text <") == ("text ", "<")
    assert tag_safe_flush_split("text <b") == ("text ", "<b")


@pytest.mark.parametrize("buf", ["", "intro <i>partial text that keeps going", "<b>", "a</b>b",
                                 '<a href="x">l</a> <b>t', "<b><i>x</i>"])
def test_flush_split_reconstructs_the_buffer_with_a_balanced_head(buf):
    head, carry = tag_safe_flush_split(buf)
    assert head + carry == buf
    assert _balanced(head)


# ---- split_for_tg: the boundary tiers -----------------------------------------------

def test_short_text_is_one_untouched_chunk():
    assert split_for_tg("hello", 10) == ["hello"]
    assert split_for_tg("", 10) == [""]
    assert split_for_tg(" <b>x</b> \n", 11) == [" <b>x</b> \n"]
    assert split_for_tg("x" * 10, 10) == ["x" * 10]


def test_limit_below_one_is_rejected():
    with pytest.raises(ValueError):
        split_for_tg("x", 0)


def test_paragraph_break_beats_line_break_beats_space():
    para = "a" * 70 + "\n\n" + "b" * 5 + "\n" + "c" * 5 + " " + "d" * 50
    assert _check(para, 100)[0] == "a" * 70
    line = "a" * 70 + "\n" + "b" * 5 + " " + "c" * 50
    assert _check(line, 100)[0] == "a" * 70
    space = "a" * 70 + " " + "b" * 50
    assert _check(space, 100)[0] == "a" * 70


def test_an_early_boundary_is_passed_over_for_a_later_tier():
    # the only paragraph break sits before two thirds of the window: the line break wins
    text = "a" * 10 + "\n\n" + "b" * 60 + "\n" + "c" * 60
    assert _check(text, 100)[0] == "a" * 10 + "\n\n" + "b" * 60


def test_whitespace_at_a_cut_is_trimmed_on_both_sides():
    text = "a" * 70 + "   \n\n   " + "b" * 50
    assert _check(text, 100) == ["a" * 70, "b" * 50]


def test_lines_survive_whole_and_in_order():
    text = "\n".join(f"line {i}" for i in range(100))
    chunks = _check(text, 200)
    assert len(chunks) >= 2
    assert [line for c in chunks for line in c.split("\n")] == text.split("\n")


def test_no_whitespace_hard_cuts_at_the_limit():
    assert _check("x" * 1000, 200) == ["x" * 200] * 5


def test_hard_cut_keeps_a_tag_whole():
    text = "x" * 195 + "<b>bold</b>" + "y" * 300
    chunks = _check(text, 200)
    assert chunks[0] == "x" * 195
    assert chunks[1].startswith("<b>bold</b>")


@pytest.mark.parametrize("text", ["<" + "A" * 5000, "x" * 100 + "<" + "A" * 5000])
def test_leading_orphan_lt_terminates_and_loses_nothing(text):
    """tag_safe_cut answers "" for a window that opens with an orphan '<' and
    has no '>' within the limit; the splitter must still move on (a flat cut),
    not spin, and the '<' must not vanish."""
    chunks = _check(text, 4000)
    assert "".join(chunks) == text


# ---- split_for_tg: every chunk valid HTML ---------------------------------------------

def test_soft_cut_does_not_tear_a_span():
    """<b> opens before the paragraph break and closes after it: the span rides
    into the next chunk whole instead of an orphan open plus an orphan close."""
    text = "a" * 30 + "<b>" + "b" * 14 + "\n\n" + "</b>" + "c" * 80
    chunks = _check(text, 60)
    assert chunks[0] == "a" * 30
    assert chunks[1].startswith("<b>" + "b" * 14)


def test_a_span_longer_than_the_limit_is_closed_and_reopened():
    text = "<b>" + "x" * 500 + "</b>"
    chunks = _check(text, 200)
    assert len(chunks) == 3
    assert all(c.startswith("<b>") and c.endswith("</b>") for c in chunks)
    assert "".join(c[3:-4] for c in chunks) == "x" * 500


def test_nested_spans_close_inner_first_and_reopen_in_order():
    text = "<b><i>" + "y" * 500 + "</i></b>"
    for c in _check(text, 100):
        assert c.startswith("<b><i>") and c.endswith("</i></b>")


def test_a_link_reopens_with_its_attributes():
    text = '<a href="http://x/y">' + "z" * 300 + "</a>"
    chunks = _check(text, 120)
    assert len(chunks) >= 3
    assert all(c.startswith('<a href="http://x/y">') and c.endswith("</a>") for c in chunks)


def test_a_space_inside_a_tag_is_no_boundary():
    """The last space of the window sits inside <a href="…">: the cut moves to
    the space before the link instead, so the link stays whole and the chunk
    ends at a real word boundary."""
    text = "<b>" + "w" * 70 + " " + "v" * 5 + '<a href="http://x">l</a>' + "z" * 50 + "</b>"
    chunks = _check(text, 100)
    assert chunks[0] == "<b>" + "w" * 70 + "</b>"
    assert chunks[1].startswith("<b>" + "v" * 5 + '<a href="http://x">l</a>')


def test_each_chunk_is_stable_under_a_second_split():
    text = ("<b>Title</b>\n" + "word " * 300 + "\n\n") * 5
    chunks = _check(text, 300)
    assert len(chunks) > 1
    assert all(split_for_tg(c, 300) == [c] for c in chunks)


def test_random_well_formed_html_keeps_the_invariants():
    """Nested spans, links, paragraphs, separator lines and escaped angle
    brackets in random order, at several limits: every chunk within the limit,
    non-empty and balanced, no text lost (the seed makes the cases fixed)."""
    rnd = random.Random(20261010)
    atoms = ["word", "x", "zz", " ", " ", "\n", "\n\n", "&lt;", "&gt;", "\n" + SEP + "\n"]
    for _ in range(300):
        out, stack = [], []
        for _ in range(rnd.randint(1, 250)):
            r = rnd.random()
            if r < 0.1 and len(stack) < 2 and "a" not in stack:
                tag = rnd.choice(["b", "i", "code", 'a href="http://x/y"'])
                out.append(f"<{tag}>")
                stack.append(tag.split()[0])
            elif r < 0.2 and stack:
                out.append(f"</{stack.pop()}>")
            else:
                out.append(rnd.choice(atoms))
        out.extend(f"</{t}>" for t in reversed(stack))
        _check("".join(out), rnd.choice([100, 200, 500]), sep=rnd.choice([None, SEP]))


# ---- split_for_tg: the separator tier --------------------------------------------------

def test_sep_tier_starts_every_following_chunk_with_the_separator():
    secs = [f"S{i} " + "w" * 290 for i in range(6)]
    text = f"\n{SEP}\n".join(secs)
    chunks = _check(text, 1000, sep=SEP)
    assert len(chunks) == 2
    assert chunks[0].startswith("S0 ") and not chunks[0].endswith(SEP)
    assert all(c.startswith(SEP + "\n") for c in chunks[1:])
    assert [line for c in chunks for line in c.split("\n")] == text.split("\n")


def test_sep_tier_accepts_a_boundary_past_a_third_of_the_window():
    # the separator sits before two thirds of the window (a paragraph tier would
    # pass it over) but past a third: the sections stay whole
    text = "a" * 400 + f"\n{SEP}\n" + "b" * 900 + "\n\n" + "c" * 10
    chunks = _check(text, 1000, sep=SEP)
    assert chunks == ["a" * 400, SEP + "\n" + "b" * 900 + "\n\n" + "c" * 10]


def test_sep_too_early_falls_back_to_the_paragraph_tiers():
    text = "a" * 100 + f"\n{SEP}\n" + "b" * 600 + "\n\n" + "c" * 500
    assert _check(text, 1000, sep=SEP) == ["a" * 100 + f"\n{SEP}\n" + "b" * 600, "c" * 500]


def test_a_section_longer_than_the_limit_is_cut_inside():
    text = "<b>head</b>" + f"\n{SEP}\n" + "w" * 2500 + f"\n{SEP}\n" + "tail"
    chunks = _check(text, 1000, sep=SEP)
    assert [len(c) for c in chunks] == [1000, 1000, 549]
    assert chunks[-1].endswith(f"\n{SEP}\ntail")


def test_without_sep_the_separator_line_is_an_ordinary_line():
    secs = [f"S{i} " + "w" * 290 for i in range(6)]
    text = f"\n{SEP}\n".join(secs)
    chunks = _check(text, 1000)
    assert not any(c.startswith(SEP) for c in chunks[1:])
    assert all(c.endswith(SEP) for c in chunks[:-1])


# ---- send_long --------------------------------------------------------------------

def _recorder():
    calls = []

    def send(chat_id, text, reply_markup=None, **kw):
        calls.append((chat_id, text, reply_markup, kw))
        return {"ok": True, "result": {"message_id": len(calls)}}
    return send, calls


def test_send_long_single_chunk_is_one_call_with_the_keyboard():
    send, calls = _recorder()
    kb = {"inline_keyboard": []}
    out = send_long(send, 5, "short", limit=100, reply_markup=kb)
    assert calls == [(5, "short", kb, {})]
    assert out == [{"ok": True, "result": {"message_id": 1}}]


def test_send_long_keyboard_on_the_last_chunk_only_and_kwargs_forwarded():
    send, calls = _recorder()
    kb = {"inline_keyboard": []}
    text = "a" * 10 + "\n\n" + "b" * 10 + "\n\n" + "c" * 10
    out = send_long(send, 5, text, limit=12, reply_markup=kb, timeout=3)
    assert [(c[1], c[2], c[3]) for c in calls] == [("a" * 10, None, {"timeout": 3}),
                                                   ("b" * 10, None, {"timeout": 3}),
                                                   ("c" * 10, kb, {"timeout": 3})]
    assert [r["result"]["message_id"] for r in out] == [1, 2, 3]


def test_send_long_passes_sep_through():
    send, calls = _recorder()
    secs = ["s1 " + "w" * 20, "s2 " + "w" * 20, "s3 " + "w" * 20]
    send_long(send, 5, f"\n{SEP}\n".join(secs), limit=60, sep=SEP)
    assert [c[1] for c in calls] == [secs[0], SEP + "\n" + secs[1], SEP + "\n" + secs[2]]
    assert [c[2] for c in calls] == [None, None, None]


# ---- sent_msg_id -------------------------------------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ({"ok": True, "result": {"message_id": 5}}, 5),
    ({"ok": False, "error_code": 429, "description": "Too Many Requests"}, None),
    ({"ok": True, "result": {}}, None),
    ({"ok": True, "result": None}, None),
    ({"ok": True}, None),
    ({"ok": True, "result": "junk"}, None),
    (None, None),
    ("junk", None),
    ({}, None),
])
def test_sent_msg_id_tolerates_every_failed_reply(reply, expected):
    assert sent_msg_id(reply) == expected
