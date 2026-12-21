"""tag_safe_flush_split and an HTML entity cut short by the end of the buffer:
a stream delta may stop in the middle of `&amp;`, and the stub - `&am` - must
ride into the carry and meet the rest of the entity in the next delta instead
of going out with the head. A whole entity and an ampersand of plain text stay
in the head, a stub with nothing but tags or blanks before it is shipped as it
is, and head + carry always give the buffer back."""
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_util import tag_safe_flush_split

ENTITY_START = re.compile(r"&(?:#(?:[0-9]*|[xX][0-9a-fA-F]*)|[a-zA-Z][a-zA-Z0-9]*)?\Z")


@pytest.mark.parametrize("stub", ["&", "&a", "&am", "&amp", "&l", "&quo", "&#", "&#3", "&#39", "&#x", "&#x2", "&#X27"],
                         ids=["amp_alone", "one_letter", "two_letters", "name_without_semicolon", "lt_begun",
                              "quot_begun", "hash", "one_digit", "number_without_semicolon", "hex_mark",
                              "one_hex_digit", "hex_without_semicolon"])
def test_an_entity_cut_short_by_the_end_of_the_buffer_rides_into_the_carry(stub):
    assert tag_safe_flush_split("5 is less than 7 " + stub) == ("5 is less than 7 ", stub)


def test_an_entity_stub_after_closed_tags_rides_into_the_carry():
    assert tag_safe_flush_split("<b>bold</b> and <i>it</i> &quo") == ("<b>bold</b> and <i>it</i> ", "&quo")


def test_the_carry_meets_the_rest_of_the_entity_in_the_next_delta():
    head, carry = tag_safe_flush_split("if a &l")
    assert (head, carry) == ("if a ", "&l")
    buf = carry + "t; b then"                                # what the caller does with the next delta
    assert tag_safe_flush_split(buf) == ("&lt; b then", "")


def test_a_buffer_that_is_nothing_but_a_stub_is_carried_whole():
    assert tag_safe_flush_split("&am") == ("", "&am")


def test_no_prefix_of_an_escaped_text_ends_its_head_inside_an_entity():
    text = "a &lt;b&gt; &amp; &quot;c&quot; &#39;d&#39; <b>x &amp; y</b> &#x27;e&#x27; tail"
    torn = []
    for k in range(1, len(text) + 1):
        head, carry = tag_safe_flush_split(text[:k])
        assert head + carry == text[:k]
        if head.strip() and ENTITY_START.search(head):
            torn.append(head[-8:])
    assert torn == []


# ---- what stays as it was -----------------------------------------------------------------

@pytest.mark.parametrize("buf", ["a &amp;", "it&#39;", "it&#x27;", "x &lt;b&gt;", "<b>a &amp;</b>", "&amp;"],
                         ids=["named", "decimal", "hex", "two_entities", "inside_closed_tags", "entity_alone"])
def test_a_whole_entity_at_the_end_of_the_buffer_stays_in_the_head(buf):
    assert tag_safe_flush_split(buf) == (buf, "")


@pytest.mark.parametrize("buf", ["fish & chips", "fish & ", "R&D dept", "AT&T.", "a &; b", "100 &#12345678", "x &#xyz",
                                 "a &1", "see <b>R&D</b>", "tom &-jerry"],
                         ids=["between_words", "before_a_space", "inside_a_word", "before_a_full_stop",
                              "before_a_semicolon", "eight_digits", "not_hex_digits", "before_a_digit",
                              "before_a_closing_tag", "before_a_dash"])
def test_an_ampersand_of_plain_text_stays_in_the_head(buf):
    assert tag_safe_flush_split(buf) == (buf, "")


@pytest.mark.parametrize("buf", ["<b></b>&am", "\n&am", "  &#3", "<i> </i>\n&quo"],
                         ids=["closed_tags_only", "line_break_only", "spaces_only", "tags_and_blanks"])
def test_a_stub_with_no_text_before_it_is_shipped_as_it_is(buf):
    assert tag_safe_flush_split(buf) == (buf, "")


def test_a_stub_before_a_half_streamed_tag_is_plain_text_and_stays():
    assert tag_safe_flush_split("price &am<b") == ("price &am", "<b")


def test_a_stub_behind_an_open_tag_is_carried_with_the_tag_as_before():
    assert tag_safe_flush_split("done <b>tail &am") == ("done ", "<b>tail &am")


@pytest.mark.parametrize("buf", [
    "", "plain", "a &am", "a &amp; b", "<b>x</b> &#3", "x <a href=\"u?a=1&amp;b=2\">l</a> &", "<b>open &am", "&", "&#x",
    "тест &quo", "a <", "a &am<", "&amp;&amp;&am",
], ids=["empty", "plain", "stub", "whole_entity", "stub_after_tags", "entity_in_an_attribute", "open_tag", "amp_only",
        "hex_mark_only", "cyrillic", "half_tag", "stub_then_half_tag", "entities_then_stub"])
def test_head_and_carry_give_the_buffer_back(buf):
    head, carry = tag_safe_flush_split(buf)
    assert head + carry == buf
