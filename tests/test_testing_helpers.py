"""Tests for the tg_common.testing helpers that took the place of the suites'
local copies: the HTTPError of a call the Bot API refused (`bot_api_error`), the
streamed side of `FakeResponse` (headers, `iter_content`), the buttons of an
inline keyboard (`kb_buttons` / `kb_callbacks` / `kb_texts`) and the toasts of
the recorded answerCallbackQuery calls (`ack_texts`)."""
import json
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import (FAKE_TOKEN, FakeResponse, FakeSession, ack_texts, acks,
                               bot_api_error, kb_buttons, kb_callbacks, kb_texts)
from tg_common.tg_client import TgClient
from tg_common.tg_files import reply_markup_form, retry_after_secs


# ---- bot_api_error ---------------------------------------------------------------

def test_bot_api_error_carries_one_body_in_text_and_in_json():
    e = bot_api_error("Bad Request: message is not modified")
    body = {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
    assert isinstance(e, requests.HTTPError)
    assert e.response.status_code == 400
    assert e.response.json() == body
    assert json.loads(e.response.text) == body
    assert "message is not modified" in e.response.text
    assert e.response.content == e.response.text.encode("utf-8")


def test_bot_api_error_takes_the_status_and_the_parameters_of_a_429():
    e = bot_api_error("Too Many Requests: retry after 7", status=429, parameters={"retry_after": 7})
    body = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 7",
            "parameters": {"retry_after": 7}}
    assert e.response.status_code == 429
    assert e.response.json() == body and json.loads(e.response.text) == body
    assert retry_after_secs(e.response.json(), default=1.0, cap=30.0) == 7
    assert retry_after_secs(e.response.text, default=1.0, cap=30.0) == 7


def test_bot_api_error_without_parameters_has_no_such_field():
    reply = bot_api_error("Forbidden: bot was blocked by the user", status=403).response
    assert reply.status_code == 403 and "parameters" not in reply.json()


def test_bot_api_error_is_a_5xx_too_and_refuses_a_status_that_is_no_error():
    assert bot_api_error("Bad Gateway", status=502).response.status_code == 502
    for status in (200, 304, 399):
        with pytest.raises(ValueError):
            bot_api_error("not an error", status=status)


def test_bot_api_error_keeps_the_description_out_of_the_exception_text():
    """requests puts the status line into str(e), the API's description stays in
    the body: code that looked for a marker in str(e) must not pass on the double."""
    e = bot_api_error("Bad Request: message to edit not found")
    assert "message to edit not found" not in str(e)
    assert "400" in str(e)


def test_bot_api_error_is_the_error_its_own_reply_raises():
    e = bot_api_error("Bad Request: chat not found")
    assert type(e.response) is FakeResponse
    with pytest.raises(requests.HTTPError) as raised:
        e.response.raise_for_status()
    assert raised.value.response is e.response and str(raised.value) == str(e)


def test_bot_api_error_reads_a_non_ascii_description_as_typed():
    e = bot_api_error("Bad Request: чат не найден")
    assert "чат не найден" in e.response.text
    assert e.response.json()["description"] == "Bad Request: чат не найден"


def test_bot_api_error_does_not_keep_the_callers_parameters_dict():
    parameters = {"retry_after": 3}
    e = bot_api_error("Too Many Requests: retry after 3", status=429, parameters=parameters)
    e.response.json()["parameters"]["retry_after"] = 99
    assert parameters == {"retry_after": 3}


class _Log:
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("debug", "info", "warning", "error", "exception"):
            return lambda msg, *a, **k: self.records.append((level, (msg % a) if a else msg))
        raise AttributeError(level)


def _bot(tg):
    """A bot module double whose transport is `tg` and whose send is recorded."""
    sends: list = []
    bot = types.SimpleNamespace(TG_TOKEN=FAKE_TOKEN, _truncate=lambda t: t, _redact=str, tg=tg,
                                log=_Log())
    bot.send_message = (lambda chat_id, text, **kw:
                        sends.append((chat_id, text, kw)) or {"ok": True, "result": {"message_id": 9}})
    return bot, sends


def _raising(error):
    def tg(method, **kw):
        raise error
    return tg


def test_bot_api_error_drives_the_shared_edit_like_the_refusal_it_stands_for():
    bot, sends = _bot(_raising(bot_api_error(
        "Bad Request: message is not modified: specified new message content and reply markup "
        "are exactly the same as a current content and reply markup of the message")))
    assert TgClient(lambda: bot).edit_message(1, 2, "x") is None
    assert sends == [] and bot.log.records == []

    bot, sends = _bot(_raising(bot_api_error("Bad Request: message to edit not found")))
    assert TgClient(lambda: bot).edit_message(1, 2, "x")["result"]["message_id"] == 9
    assert sends == [(1, "x", {"reply_markup": None})]


# ---- FakeResponse: the streamed side ------------------------------------------------

def test_fake_response_takes_headers_and_reads_them_in_any_case():
    r = FakeResponse(200, headers={"Content-Length": "20"})
    assert r.headers["Content-Length"] == "20"
    assert r.headers.get("content-length") == "20"       # as the headers of a requests reply
    assert r.headers.get("Content-Type") is None
    assert FakeResponse().headers == {}


def test_fake_response_headers_are_a_copy_of_what_was_given():
    given = {"Content-Type": "text/html"}
    r = FakeResponse(headers=given)
    r.headers["X-Extra"] = "1"
    assert given == {"Content-Type": "text/html"}
    assert r.headers["x-extra"] == "1"


def test_iter_content_hands_the_body_out_in_chunks_of_the_asked_size():
    r = FakeResponse(content=b"abcdefgh")
    assert list(r.iter_content(3)) == [b"abc", b"def", b"gh"]
    assert list(r.iter_content(chunk_size=65536)) == [b"abcdefgh"]
    assert list(r.iter_content()) == [b"abcdefgh"]          # no size: the whole body at once
    assert list(r.iter_content(8)) == [b"abcdefgh"]


def test_iter_content_of_an_empty_body_yields_nothing_and_text_is_the_body_by_default():
    assert list(FakeResponse().iter_content(8192)) == []
    assert list(FakeResponse(text="страница").iter_content()) == ["страница".encode("utf-8")]


def test_a_streamed_download_reads_the_fake_like_a_requests_reply():
    """The shape of a capped download: `with session.get(url, stream=True) as r`,
    the advertised length out of the headers, then the body chunk by chunk."""
    session = FakeSession(FakeResponse(content=b"x" * 10, headers={"Content-Length": "10"}))
    with session.get("https://example.invalid/file", stream=True, timeout=5) as r:
        r.raise_for_status()
        assert int(r.headers["Content-Length"]) == 10
        chunks = list(r.iter_content(chunk_size=4))
    assert chunks == [b"xxxx", b"xxxx", b"xx"]
    assert session.gets == [{"url": "https://example.invalid/file", "stream": True, "timeout": 5}]


# ---- the buttons of an inline keyboard -----------------------------------------------

KB = {"inline_keyboard": [
    [{"text": "Да", "callback_data": "yes"}, {"text": "Нет", "callback_data": "no"}],
    [{"text": "Сайт", "url": "https://example.invalid/"}],
    [{"text": "Назад", "callback_data": "back"}],
]}


def test_kb_buttons_flattens_the_rows_in_order():
    rows = KB["inline_keyboard"]
    assert kb_buttons(KB) == [rows[0][0], rows[0][1], rows[1][0], rows[2][0]]
    assert kb_buttons(KB)[0] is rows[0][0]                 # the buttons themselves, not copies


def test_kb_callbacks_lists_callback_data_and_skips_a_button_without_one():
    assert kb_callbacks(KB) == ["yes", "no", "back"]


def test_kb_texts_lists_every_label():
    assert kb_texts(KB) == ["Да", "Нет", "Сайт", "Назад"]
    assert kb_texts({"inline_keyboard": [[{"callback_data": "x"}]]}) == [""]


@pytest.mark.parametrize("markup", [None, {}, {"inline_keyboard": []}, {"inline_keyboard": [[]]},
                                    {"keyboard": [[{"text": "меню"}]]}, {"remove_keyboard": True}])
def test_kb_accessors_of_a_markup_without_inline_buttons_are_empty(markup):
    assert kb_buttons(markup) == [] and kb_callbacks(markup) == [] and kb_texts(markup) == []


def test_kb_accessors_read_the_markup_of_an_upload_sent_as_json():
    sent_form = reply_markup_form(KB)["reply_markup"]      # multipart fields are strings
    assert isinstance(sent_form, str)
    assert kb_callbacks(sent_form) == ["yes", "no", "back"]
    assert kb_texts(sent_form) == ["Да", "Нет", "Сайт", "Назад"]
    assert kb_buttons(sent_form) == kb_buttons(KB)


# ---- ack_texts ------------------------------------------------------------------------

def test_ack_texts_are_the_toasts_of_the_recorded_answers_in_order():
    sent = [("answerCallbackQuery", {"callback_query_id": "a", "text": "Готово"}),
            ("sendMessage", {"chat_id": 1, "text": "не тост"}),
            ("answerCallbackQuery", {"callback_query_id": "b"}),
            ("answerCallbackQuery", {"callback_query_id": "c", "text": ""}),
            ("editMessageText", {"chat_id": 1, "message_id": 2, "text": "и это не тост"})]
    assert ack_texts(sent) == ["Готово", "", ""]
    assert ack_texts(sent) == [kw.get("text", "") for kw in acks(sent)]
    assert ack_texts([]) == []
