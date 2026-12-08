"""Tests for what the shared client does with a call the Bot API refused.

`error_description` reads the API's own description out of the error the
client raised: the `description` of the JSON body, else the raw body text, else
an empty string. `TgClient.edit_message` decides by it, so a reply whose
description sits in the JSON body alone is understood like one read as text,
and its warning about any other refusal names the size of the edit (`text-len`,
`markup-rows`). `TgClient.delete_message` reports whether the message is gone -
deleted now or already absent - on both reply paths: the HTTPError of a raising
client and the `ok=false` body of a client with `raise_on_status=False`."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common.tg_client as tg_client_mod
from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession
from tg_common.tg_client import TgClient

GONE = "Bad Request: message to delete not found"
TOO_OLD = "Bad Request: message can't be deleted for everyone"


class _Log:
    """Records (level, formatted message) of every call."""
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("debug", "info", "warning", "error", "exception"):
            return lambda msg, *a, **k: self.records.append((level, (msg % a) if a else msg))
        raise AttributeError(level)

    def at(self, level):
        return [text for lvl, text in self.records if lvl == level]


def _text_only_redact(s):
    """The bot's scrubber as the strictest consumer types it: text only."""
    if not isinstance(s, str):
        raise TypeError(f"expected a string, got {type(s).__name__}")
    return s.replace(FAKE_TOKEN, "***")


def _make(*replies, **client_kw):
    """A bot module double wired the production way over a FakeSession."""
    session = FakeSession(*replies)
    bot = types.SimpleNamespace(TG_TOKEN=FAKE_TOKEN, _SESSION=session, _truncate=lambda t: t,
                                _redact=_text_only_redact, log=_Log())
    client_kw.setdefault("retry_backoff", 0)
    client_kw.setdefault("transient_retries", 0)
    client = TgClient(lambda: bot, **client_kw)
    bot.tg = client.call
    bot.send_message = client.send_message
    return bot, client, session


def _refusal(description, status=400):
    """The reply of a refused call as the Bot API sends it: the description in the JSON body."""
    return FakeResponse(status, {"ok": False, "error_code": status, "description": description})


def _error_of(reply) -> requests.HTTPError:
    with pytest.raises(requests.HTTPError) as raised:
        reply.raise_for_status()
    return raised.value


# ---- error_description ---------------------------------------------------------------

def test_description_is_read_from_the_json_body():
    e = _error_of(_refusal("Bad Request: chat not found"))
    assert tg_client_mod.error_description(e) == "Bad Request: chat not found"


def test_description_wins_over_the_raw_text_of_the_same_reply():
    reply = FakeResponse(400, {"ok": False, "description": "Bad Request: chat not found"},
                         text='{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}')
    assert tg_client_mod.error_description(_error_of(reply)) == "Bad Request: chat not found"


@pytest.mark.parametrize("reply", [
    FakeResponse(502, text="<html>Bad Gateway</html>", json_error=True),     # not JSON at all
    FakeResponse(400, text="<html>Bad Gateway</html>"),                      # JSON without a description
    FakeResponse(400, {"ok": False, "description": ""}, text="<html>Bad Gateway</html>"),
    FakeResponse(400, ["not", "a", "dict"], text="<html>Bad Gateway</html>"),
])
def test_a_reply_without_a_description_gives_its_raw_text(reply):
    assert tg_client_mod.error_description(_error_of(reply)) == "<html>Bad Gateway</html>"


@pytest.mark.parametrize("error", [
    requests.ConnectionError("connection reset"),
    requests.HTTPError("an HTTPError that carries no reply"),
    RuntimeError("not a transport error at all"),
])
def test_an_error_without_a_reply_has_no_description(error):
    assert tg_client_mod.error_description(error) == ""


def test_a_reply_with_neither_a_description_nor_a_text_gives_an_empty_string():
    assert tg_client_mod.error_description(_error_of(FakeResponse(400))) == ""
    e = requests.HTTPError("400")
    e.response = types.SimpleNamespace(text=None)          # no json() at all, and no text
    assert tg_client_mod.error_description(e) == ""


def test_a_reply_that_cannot_be_read_gives_an_empty_string_and_never_raises():
    class _Unreadable:
        def json(self):
            raise RuntimeError("the body cannot be decoded")

        @property
        def text(self):
            raise RuntimeError("the body cannot be decoded")

    e = requests.HTTPError("400")
    e.response = _Unreadable()
    assert tg_client_mod.error_description(e) == ""


def test_a_description_that_is_not_a_string_is_given_as_one():
    reply = FakeResponse(400, {"ok": False, "description": 404})
    assert tg_client_mod.error_description(_error_of(reply)) == "404"


def _real_reply(status: int, body: bytes) -> requests.Response:
    reply = requests.Response()
    reply.status_code = status
    reply._content = body
    reply.encoding = "utf-8"
    return reply


def test_description_of_a_real_requests_reply():
    json_reply = _real_reply(400, b'{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}')
    assert tg_client_mod.error_description(_error_of(json_reply)) == "Bad Request: chat not found"
    html_reply = _real_reply(502, b"<html>Bad Gateway</html>")
    assert tg_client_mod.error_description(_error_of(html_reply)) == "<html>Bad Gateway</html>"


# ---- edit_message decides by the description -------------------------------------------

def test_edit_understands_not_modified_from_the_json_body_alone():
    bot, client, session = _make(_refusal("Bad Request: message is not modified: specified new "
                                          "message content and reply markup are exactly the same"))
    assert client.edit_message(1, 2, "x") is None
    assert len(session.posts) == 1 and bot.log.records == []


@pytest.mark.parametrize("description", ["Bad Request: message to edit not found",
                                         "Bad Request: message can't be edited",
                                         "Bad Request: MESSAGE_ID_INVALID"])
def test_edit_falls_back_to_a_send_when_the_json_body_alone_says_the_target_is_gone(description):
    bot, client, session = _make(_refusal(description),
                                 FakeResponse(200, {"ok": True, "result": {"message_id": 9}}))
    out = client.edit_message(1, 2, "x", reply_markup={"inline_keyboard": [[{"text": "a"}]]})
    assert out["result"]["message_id"] == 9
    assert [p["url"].rsplit("/", 1)[1] for p in session.posts] == ["editMessageText", "sendMessage"]
    assert session.posts[1]["json"]["reply_markup"] == {"inline_keyboard": [[{"text": "a"}]]}
    assert bot.log.at("warning") == []


def test_edit_warning_about_another_refusal_names_the_size_of_the_edit():
    bot, client, session = _make(_refusal("Bad Request: can't parse entities: unsupported start tag"))
    bot._truncate = lambda t: t[:3]
    markup = {"inline_keyboard": [[{"text": "a"}, {"text": "b"}], [{"text": "c"}]]}
    assert client.edit_message(1, 2, "hello world", reply_markup=markup) is None
    assert bot.log.at("warning") == [
        "editMessageText HTTPError: HTTP 400 body=Bad Request: can't parse entities: "
        "unsupported start tag text-len=11 markup-rows=2"]
    assert len(session.posts) == 1                          # no fallback send for another refusal


def test_edit_warning_counts_no_rows_without_a_keyboard_and_keeps_300_characters_of_the_body():
    bot, client, _session = _make(_refusal("Bad Request: " + "x" * 400))
    assert client.edit_message(1, 2, "héllo") is None
    assert bot.log.at("warning") == [
        "editMessageText HTTPError: HTTP 400 body=" + ("Bad Request: " + "x" * 400)[:300]
        + " text-len=5 markup-rows=0"]


@pytest.mark.parametrize("markup", ["not a dict", {"inline_keyboard": None}, {"keyboard": [["меню"]]},
                                    {"remove_keyboard": True}])
def test_edit_warning_survives_a_markup_that_has_no_inline_rows(markup):
    bot, client, _session = _make(_refusal("Bad Request: chat not found"))
    assert client.edit_message(1, 2, "x", reply_markup=markup) is None
    assert bot.log.at("warning") == [
        "editMessageText HTTPError: HTTP 400 body=Bad Request: chat not found text-len=1 markup-rows=0"]
    assert bot.log.at("exception") == []


# ---- delete_message -----------------------------------------------------------------------

def test_delete_posts_delete_message_and_reports_true():
    bot, client, session = _make(FakeResponse(200, {"ok": True, "result": True}))
    assert client.delete_message(5, 77) is True
    assert session.posts[0]["url"].endswith(f"/bot{FAKE_TOKEN}/deleteMessage")
    assert session.posts[0]["json"] == {"chat_id": 5, "message_id": 77}
    assert bot.log.records == []


def test_delete_of_a_message_that_is_already_gone_is_true_and_silent():
    bot, client, session = _make(_refusal(GONE))
    assert client.delete_message(5, 77) is True
    assert len(session.posts) == 1 and bot.log.records == []


def test_delete_reads_already_gone_from_a_reply_that_is_text_only():
    bot, client, _session = _make(FakeResponse(400, text=GONE))
    assert client.delete_message(5, 77) is True
    assert bot.log.records == []


def test_delete_that_telegram_refuses_is_false_with_one_warning():
    bot, client, session = _make(_refusal(TOO_OLD))
    assert client.delete_message(5, 77) is False
    assert len(session.posts) == 1
    assert bot.log.records == [("warning", f"deleteMessage failed msg=77: {TOO_OLD}")]


def test_delete_that_fails_on_the_network_is_false_with_a_warning_and_no_token():
    bot, client, _session = _make(requests.ConnectionError(
        f"HTTPSConnectionPool: Max retries exceeded with url: /bot{FAKE_TOKEN}/deleteMessage"))
    assert client.delete_message(5, 77) is False
    (level, line), = bot.log.records
    assert level == "warning" and line.startswith("deleteMessage failed msg=77: ")
    assert FAKE_TOKEN not in line and "/bot***/deleteMessage" in line


def test_delete_never_raises_whatever_the_transport_raises():
    bot, client, _session = _make()
    bot.tg = lambda method, **kw: (_ for _ in ()).throw(RuntimeError("a bug in the wrapper"))
    assert client.delete_message(5, 77) is False
    assert bot.log.at("warning") == ["deleteMessage failed msg=77: a bug in the wrapper"]


def test_delete_goes_through_the_bots_tg_without_transport_knobs():
    bot, client, _session = _make()
    seen = []
    bot.tg = lambda method, **kw: seen.append((method, kw)) or {"ok": True, "result": True}
    assert client.delete_message(5, 77) is True
    assert seen == [("deleteMessage", {"chat_id": 5, "message_id": 77})]


def test_delete_on_a_non_raising_client_reads_the_not_ok_body():
    bot, client, _session = _make(FakeResponse(200, {"ok": True, "result": True}), _refusal(GONE),
                                  _refusal(TOO_OLD), raise_on_status=False)
    assert client.delete_message(5, 1) is True
    assert client.delete_message(5, 2) is True               # already gone: nothing left to delete
    del bot.log.records[:]                                   # (the client's own line about ok=false)
    assert client.delete_message(5, 3) is False
    assert ("warning", f"deleteMessage failed msg=3: {TOO_OLD}") in bot.log.records


@pytest.mark.parametrize("answer", [None, {}, {"ok": False}, [], "ok"])
def test_delete_takes_an_answer_that_is_not_an_ok_reply_for_a_failure(answer):
    bot, client, _session = _make()
    bot.tg = lambda method, **kw: answer
    assert client.delete_message(5, 77) is False
    (level, line), = bot.log.records
    assert level == "warning" and line.startswith("deleteMessage failed msg=77: ")
