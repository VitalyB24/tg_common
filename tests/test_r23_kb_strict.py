"""The strict mode of the keyboard accessors of tg_common.testing. A check "for
every button" passes over an empty list, so a keyboard that is not there goes
unseen. With `strict=True` a markup without inline buttons, and a button
without the field asked for, fail the test; the default stays lenient."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import kb_buttons, kb_callbacks, kb_texts

KB = {"inline_keyboard": [[{"text": "Да", "callback_data": "yes"}, {"text": "Нет", "callback_data": "no"}],
                          [{"text": "Назад", "callback_data": "back"}]]}

ACCESSORS = pytest.mark.parametrize("accessor", [kb_buttons, kb_callbacks, kb_texts],
                                    ids=["buttons", "callbacks", "texts"])


@ACCESSORS
@pytest.mark.parametrize("markup", [
    None, {}, {"keyboard": [[{"text": "menu"}]]}, {"remove_keyboard": True}, '{"remove_keyboard": true}',
], ids=["none", "empty_dict", "reply_keyboard", "removal", "removal_as_json"])
def test_strict_fails_on_a_markup_without_an_inline_keyboard(accessor, markup):
    with pytest.raises(AssertionError, match="the markup has no inline keyboard"):
        accessor(markup, strict=True)


@ACCESSORS
@pytest.mark.parametrize("markup", [
    {"inline_keyboard": []}, {"inline_keyboard": [[]]}, {"inline_keyboard": [[], []]},
], ids=["no_rows", "one_empty_row", "two_empty_rows"])
def test_strict_fails_on_an_inline_keyboard_without_a_button(accessor, markup):
    with pytest.raises(AssertionError, match="the inline keyboard has no buttons"):
        accessor(markup, strict=True)


def test_strict_callbacks_fail_on_a_button_without_callback_data():
    kb = {"inline_keyboard": [[{"text": "Да", "callback_data": "yes"},
                               {"text": "Сайт", "url": "https://example.org"}]]}
    with pytest.raises(AssertionError, match="inline buttons without callback_data") as caught:
        kb_callbacks(kb, strict=True)
    assert "Сайт" in str(caught.value) and "yes" not in str(caught.value)      # the message shows that button only
    assert kb_texts(kb, strict=True) == ["Да", "Сайт"]                          # the labels are all there
    assert kb_callbacks(kb) == ["yes"]                                          # the default still skips it


def test_strict_texts_fail_on_a_button_without_text():
    kb = {"inline_keyboard": [[{"text": "Да", "callback_data": "yes"}, {"callback_data": "bare"}]]}
    with pytest.raises(AssertionError, match="inline buttons without text") as caught:
        kb_texts(kb, strict=True)
    assert "bare" in str(caught.value) and "yes" not in str(caught.value)
    assert kb_callbacks(kb, strict=True) == ["yes", "bare"]
    assert kb_texts(kb) == ["Да", ""]                                           # the default still gives ""


@pytest.mark.parametrize("markup", [KB, json.dumps(KB)], ids=["dict", "json"])
def test_strict_gives_the_same_lists_as_the_default_on_a_full_keyboard(markup):
    rows = KB["inline_keyboard"]
    assert kb_buttons(markup, strict=True) == [rows[0][0], rows[0][1], rows[1][0]] == kb_buttons(markup)
    assert kb_callbacks(markup, strict=True) == ["yes", "no", "back"] == kb_callbacks(markup)
    assert kb_texts(markup, strict=True) == ["Да", "Нет", "Назад"] == kb_texts(markup)


def test_strict_is_off_unless_asked_for():
    assert kb_buttons(None) == [] and kb_callbacks({}) == [] and kb_texts({"remove_keyboard": True}) == []
    assert kb_buttons(None, strict=False) == [] and kb_callbacks({}, strict=False) == []
    assert kb_texts({"inline_keyboard": [[{"callback_data": "x"}]]}, strict=False) == [""]
