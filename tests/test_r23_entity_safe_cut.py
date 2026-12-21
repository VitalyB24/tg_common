"""Tests for a cut that lands inside an HTML entity.

Outgoing text is HTML-escaped, so it is dense with `&amp;`, `&lt;`, `&gt;`,
`&quot;` and `&#x27;`. `tg_util.tag_safe_cut` backs up to before the `&` when
the cut would split such an entity - the way it backs up out of a half-written
tag - so neither `truncate` nor a hard cut of `split_for_tg` leaves a stub
like `&am` in front of the suffix or at the end of a chunk. A bare `&` of
plain text is not an entity and stays where it is."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import split_for_tg, tag_safe_cut, truncate

SUFFIX = "\n…(обрезано)"
_STUB = re.compile(r"&#?[0-9A-Za-z]*\Z")           # an entity that never reached its ';'


@pytest.mark.parametrize("entity", ["&amp;", "&lt;", "&gt;", "&quot;", "&#x27;", "&#39;", "&#128512;"],
                         ids=["amp", "lt", "gt", "quot", "hex", "dec", "astral"])
def test_a_cut_inside_an_entity_backs_up_to_before_it(entity):
    s = "ab" + entity + "cd"
    for n in range(3, 2 + len(entity)):                          # every cut strictly inside the entity
        assert tag_safe_cut(s, n) == "ab", n
    assert tag_safe_cut(s, 2) == "ab"                            # just before it
    assert tag_safe_cut(s, 2 + len(entity)) == "ab" + entity     # just after it


@pytest.mark.parametrize("s, n, kept", [("AT&T rocks", 4, "AT&T"), ("a & b; c", 3, "a &"),
                                        ("q=1&r=2;", 5, "q=1&r"), ("fish &amp", 99, "fish &amp")],
                         ids=["word", "spaced", "query", "nothing-follows"])
def test_an_ampersand_that_starts_no_entity_stays_where_it_is(s, n, kept):
    assert tag_safe_cut(s, n) == kept


@pytest.mark.parametrize("s, n", [("&amp;abc", 3), ("<b>&amp;abc</b>", 6), (" \n&amp;abc", 5)],
                         ids=["bare", "after-a-tag", "after-whitespace"])
def test_a_cut_that_would_leave_no_text_keeps_the_stub(s, n):
    assert tag_safe_cut(s, n) == s[:n]


def test_a_cut_inside_a_tag_still_backs_up_to_before_the_tag():
    s = 'see <a href="https://example.test/?a=1&amp;b=2">link</a>'
    for n in range(5, s.index(">") + 1):
        assert tag_safe_cut(s, n) == "see ", n


def test_truncate_leaves_no_entity_stub_before_the_suffix():
    text = "&amp;" * 2000
    for limit in range(4000, 4005):
        out = truncate(text, limit)
        assert len(out) <= limit and out.endswith(SUFFIX)
        assert re.fullmatch(r"(?:&amp;)+", out[:-len(SUFFIX)]), (limit, out[-len(SUFFIX) - 7:-len(SUFFIX)])


def test_truncate_keeps_the_entities_of_escaped_code_whole():
    text = "<pre>" + "if a &lt; b &amp;&amp; c &gt; d: print(&quot;x&quot;)\n" * 200 + "</pre>"
    for limit in range(900, 960):
        out = truncate(text, limit)
        assert len(out) <= limit and out.endswith("</pre>" + SUFFIX)
        body = out[:-len("</pre>" + SUFFIX)]
        assert not _STUB.search(body), (limit, body[-12:])


def test_a_hard_cut_of_the_splitter_keeps_entities_whole():
    text = "&lt;x&gt;" * 1500
    chunks = split_for_tg(text, 4000)
    assert "".join(chunks) == text and all(len(c) <= 4000 for c in chunks)
    assert all(re.fullmatch(r"(?:&lt;|&gt;|x)+", c) for c in chunks), [c[-6:] for c in chunks]
