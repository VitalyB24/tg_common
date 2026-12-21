"""Tests for the seams of `tg_util.split_for_tg`: what a cut leaves at the end
of one chunk and at the start of the next.

A piece that holds no text - whitespace, or tags around nothing - is not a
message Telegram takes, so it is never emitted: neither as the tail (where
`send_long` would hang the keyboard on it) nor in the middle. Inside `pre` and
`code` the indentation of the line after a cut is content and survives the
seam. A chunk shortened to make room for its closing tags ends at a line
break, failing that at a space, and only without either in the middle of a
word."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import close_open_tags, send_long, split_for_tg

_TAG = re.compile(r"</?[a-zA-Z][\w-]*(?:\s[^>]*)?>")
LINES15 = "\n".join(f"item {i:05d}" for i in range(15))           # 164 characters
INDENTED = "\n\n\n    indented tail " + "z" * 60


def _text(chunk: str) -> str:
    """The chunk as the reader sees it: tags aside."""
    return _TAG.sub("", chunk)


def _sound(chunks, limit) -> bool:
    """Every chunk within the limit and valid HTML on its own."""
    return all(len(c) <= limit and close_open_tags(c) == c for c in chunks)


def _code(functions: int = 400) -> str:
    """A code block: four short lines per function, indented by four and by eight."""
    lines: list[str] = []
    for i in range(functions):
        lines += [f"def f{i}(x):", "    if x &gt; 0:", f"        return x + {i}", "    return 0"]
    return "<pre>" + "\n".join(lines) + "</pre>"


# ---- a piece without text is not a chunk -----------------------------------------------

@pytest.mark.parametrize("tag", ["pre", "b", "code"])
def test_a_tail_of_bare_tags_is_not_a_chunk(tag):
    limit = 4000
    body = "a" * (limit + 1 - len(f"<{tag}>\n</{tag}>"))
    text = f"<{tag}>{body}\n</{tag}>"                  # one character over the limit
    assert len(text) == limit + 1
    assert split_for_tg(text, limit) == [f"<{tag}>{body}</{tag}>"]


def test_send_long_docks_the_keyboard_on_the_last_chunk_that_has_text():
    text = "<pre>" + "a" * 3989 + "\n</pre>"
    sent = []
    send_long(lambda chat_id, chunk, reply_markup=None: sent.append((chunk, reply_markup)),
              7, text, limit=4000, reply_markup={"keyboard": []})
    assert [(_text(chunk).strip() != "", markup is not None) for chunk, markup in sent] == [(True, True)]


def test_bare_tags_ahead_of_a_long_span_are_not_a_chunk_of_their_own():
    text = "<i></i>\n\n<b>" + "x " * 150 + "</b>"
    chunks = split_for_tg(text, 200)
    assert all(_text(c).strip() for c in chunks), chunks[0]
    assert _sound(chunks, 200)
    assert " ".join(_text(c) for c in chunks).split() == _text(text).split()


# ---- the indentation inside preformatted text ------------------------------------------

@pytest.mark.parametrize("tag", ["pre", "code"])
def test_blank_lines_at_a_seam_inside_preformatted_text_go_and_the_indentation_stays(tag):
    text = f"<{tag}>" + LINES15 + INDENTED + f"</{tag}>"
    assert split_for_tg(text, 200) == [f"<{tag}>" + LINES15 + f"</{tag}>",
                                       f"<{tag}>    indented tail " + "z" * 60 + f"</{tag}>"]


def test_a_code_block_keeps_every_space_of_its_indentation():
    text = _code()
    chunks = split_for_tg(text, 4000)
    assert len(chunks) > 1 and _sound(chunks, 4000)
    assert sum(c.count(" ") for c in chunks) == text.count(" ")


def test_outside_preformatted_text_whitespace_at_a_cut_is_still_trimmed():
    assert split_for_tg(LINES15 + INDENTED, 200) == [LINES15, "indented tail " + "z" * 60]
    assert split_for_tg("<b>" + LINES15 + INDENTED + "</b>", 200) == [
        "<b>" + LINES15 + "</b>", "<b>indented tail " + "z" * 60 + "</b>"]


# ---- a chunk shortened to make room for its closing tags ---------------------------------

def test_a_chunk_shortened_for_its_closing_tags_ends_at_a_line_break():
    # lines of ten: the last whole line ends three characters short of the room "</pre>" needs
    text = "<pre>" + "\n".join(f"item {i:05d}" for i in range(1000)) + "</pre>"
    chunks = split_for_tg(text, 4000)
    assert len(chunks) > 1 and _sound(chunks, 4000)
    assert [line for c in chunks for line in _text(c).split("\n")] == _text(text).split("\n")


def test_without_a_line_break_near_the_shortened_chunk_ends_at_a_space():
    text = "<b>" + "word " * 100 + "</b>"
    chunks = split_for_tg(text, 200)
    assert len(chunks) > 1 and _sound(chunks, 200)
    assert " ".join(_text(c) for c in chunks).split() == ["word"] * 100


def test_without_any_boundary_near_the_shortened_chunk_is_cut_hard():
    text = "<pre>" + "a" * 3990 + "</pre>"
    assert split_for_tg(text, 4000) == ["<pre>" + "a" * 3989 + "</pre>", "<pre>a</pre>"]
