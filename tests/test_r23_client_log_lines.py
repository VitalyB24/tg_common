"""Tests for the log lines the shared client leaves when a best-effort call goes wrong.

`TgClient.answer_callback` puts the Bot API's own description of a refusal into
its WARNING: the status line of the HTTPError is the same for every 400, so
without it a stale button press reads like any other refusal. An error without
a reply (the network) keeps the line it had.

`TgClient.edit_message` leaves one INFO line when the target was gone and the
text went out as a new message: the reply is then the new message's, and the
docstring tells the caller to adopt its `message_id`. The ERROR line of a call
that failed names the size of the edit, as the WARNING of a refusal does.

On a client with `raise_on_status=False` the `ok=false` body of a message that
is already gone is logged by `call` at INFO: `delete_message` answers True for
it, so it is no warning. `delete_message` keeps 300 characters of a reason in
its own WARNING."""
import os
import sys
import types

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession
from tg_common.tg_client import TgClient

STALE = "Bad Request: query is too old and response timeout expired or query ID is invalid"
GONE_EDIT = "Bad Request: message to edit not found"
GONE_DELETE = "Bad Request: message to delete not found"
TOO_OLD = "Bad Request: message can't be deleted for everyone"
SENT = {"ok": True, "result": {"message_id": 9}}
MARKUP = {"inline_keyboard": [[{"text": "a"}, {"text": "b"}], [{"text": "c"}]]}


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


def _methods(session):
    return [p["url"].rsplit("/", 1)[1] for p in session.posts]


# ---- answer_callback: the WARNING names the refusal ------------------------------------

def test_answer_warning_names_the_refusal_of_the_api():
    bot, client, _session = _make(_refusal(STALE))
    client.answer_callback("cb1", "ok")
    assert bot.log.records == [("warning", f"answerCallbackQuery failed: HTTP 400 body={STALE}")]


def test_answer_warnings_of_two_refusals_differ():
    lines = []
    for description in (STALE, "Bad Request: MESSAGE_TOO_LONG"):
        bot, client, _session = _make(_refusal(description))
        client.answer_callback("cb1", "ok")
        lines.append(bot.log.at("warning"))
    assert lines[0] != lines[1]


def test_answer_warning_keeps_300_characters_of_the_description():
    description = "Bad Request: " + "x" * 400
    bot, client, _session = _make(_refusal(description))
    client.answer_callback("cb1", "ok")
    assert bot.log.at("warning") == ["answerCallbackQuery failed: HTTP 400 body=" + description[:300]]


def test_answer_warning_hands_the_redactor_one_text_with_the_description_in_it():
    bot, client, _session = _make(FakeResponse(400, text=f"refused: /bot{FAKE_TOKEN}/answerCallbackQuery"))
    seen = []
    bot._redact = lambda text: seen.append(text) or _text_only_redact(text)
    client.answer_callback("cb1", "ok")
    assert seen == [f"HTTP 400 body=refused: /bot{FAKE_TOKEN}/answerCallbackQuery"]
    assert bot.log.records == [
        ("warning", "answerCallbackQuery failed: HTTP 400 body=refused: /bot***/answerCallbackQuery")]


def test_answer_warning_of_a_network_failure_is_the_error_alone():
    bot, client, _session = _make(requests.ConnectionError(
        f"Max retries exceeded with url: /bot{FAKE_TOKEN}/answerCallbackQuery"))
    client.answer_callback("cb1", "ok")
    assert bot.log.records == [
        ("warning", "answerCallbackQuery failed: Max retries exceeded with url: /bot***/answerCallbackQuery")]


def test_answer_refused_on_a_non_raising_client_is_logged_by_the_call_alone():
    bot, client, _session = _make(_refusal(STALE), raise_on_status=False)
    client.answer_callback("cb1", "ok")
    assert bot.log.records == [("warning", f"tg answerCallbackQuery: ok=false 400 {STALE}")]


# ---- edit_message: the fallback send and the failed call leave their lines -------------

def test_edit_fallback_send_leaves_one_info_line_that_names_the_old_message():
    bot, client, session = _make(_refusal(GONE_EDIT), FakeResponse(200, SENT))
    assert client.edit_message(1, 2, "x") == SENT
    assert _methods(session) == ["editMessageText", "sendMessage"]
    assert bot.log.records == [("info", "editMessageText: target gone, sent a new message (was msg=2)")]


def test_edit_fallback_send_that_fails_leaves_the_error_and_no_info_line():
    bot, client, session = _make(_refusal(GONE_EDIT), requests.ConnectionError("down"))
    assert client.edit_message(1, 2, "x") is None
    assert _methods(session) == ["editMessageText", "sendMessage"]
    assert bot.log.records == [("exception", "edit fallback send failed")]


def test_edit_error_line_of_a_failed_call_names_the_size_of_the_edit():
    bot, client, _session = _make(requests.ConnectionError("down"))
    assert client.edit_message(1, 2, "hello world", reply_markup=MARKUP) is None
    assert bot.log.records == [("exception", "editMessageText unexpected error text-len=11 markup-rows=2")]


def test_edit_docstring_tells_the_caller_to_adopt_the_new_message_id():
    doc = " ".join(TgClient.edit_message.__doc__.split())
    assert "must adopt the new ``message_id``" in doc
    assert "three outcomes" in doc


# ---- deleteMessage of a message that is already gone, on a non-raising client -----------

def test_a_message_already_gone_is_no_warning_on_a_non_raising_client():
    bot, client, _session = _make(_refusal(GONE_DELETE), raise_on_status=False)
    assert client.delete_message(5, 77) is True
    assert bot.log.records == [("info", f"tg deleteMessage: ok=false 400 {GONE_DELETE}")]


def test_another_refused_delete_stays_a_warning_on_a_non_raising_client():
    bot, client, _session = _make(_refusal(TOO_OLD), raise_on_status=False)
    assert client.delete_message(5, 77) is False
    assert bot.log.records == [("warning", f"tg deleteMessage: ok=false 400 {TOO_OLD}"),
                               ("warning", f"deleteMessage failed msg=77: {TOO_OLD}")]


# ---- delete_message: the WARNING keeps 300 characters of the reason ---------------------

def test_delete_warning_keeps_300_characters_of_the_reason():
    reason = "Bad Request: " + "x" * 400
    bot, client, _session = _make(_refusal(reason))
    assert client.delete_message(5, 77) is False
    assert bot.log.records == [("warning", "deleteMessage failed msg=77: " + reason[:300])]


def test_delete_warning_of_a_non_raising_client_keeps_300_characters_too():
    reason = "Bad Request: " + "x" * 400
    bot, client, _session = _make(_refusal(reason), raise_on_status=False)
    assert client.delete_message(5, 77) is False
    assert bot.log.records == [("warning", "tg deleteMessage: ok=false 400 " + reason[:300]),
                               ("warning", "deleteMessage failed msg=77: " + reason[:300])]
