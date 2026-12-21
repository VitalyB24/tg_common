"""Tests for tg_common.tg_client.TgClient — the shared transport extracted from
the consumers whose Bot-API layer is genuinely identical — some fully, some
only for tg/send/answer, keeping their own edit/resolve. The HTTP-edge
doubles are the shared ones (tg_common.testing.FakeSession / FakeResponse)."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession
from tg_common.tg_client import TgClient


class _Log:
    """Records (level, args, kwargs) of every call."""
    def __init__(self):
        self.records = []

    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        self.records.append(("warning", a, k))

    def debug(self, *a, **k):
        self.records.append(("debug", a, k))

    def exception(self, *a, **k):
        self.records.append(("exception", a, k))


def _make(session, *, transient_retries=1):
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = FAKE_TOKEN
    bot._SESSION = session
    bot._truncate = lambda t: t
    bot._redact = lambda s: str(s)
    bot.log = _Log()
    client = TgClient(lambda: bot, transient_retries=transient_retries, retry_backoff=0)
    bot.tg = client.call            # production wiring: bot.tg delegates to the client
    bot.send_message = client.send_message
    return bot, client


# ---- call() retry semantics ---------------------------------------------------
def test_call_success_builds_url_and_payload():
    s = FakeSession(FakeResponse(200, {"ok": True, "result": {"message_id": 5}}))
    _, c = _make(s)
    assert c.call("sendMessage", chat_id=1, text="hi")["result"]["message_id"] == 5
    assert s.posts[0]["url"].endswith(f"/bot{FAKE_TOKEN}/sendMessage")
    assert s.posts[0]["json"] == {"chat_id": 1, "text": "hi"}
    assert s.posts[0]["timeout"] == 40      # R4: the HTTP timeout actually reaches post()


def test_call_custom_default_timeout_reaches_session():
    s = FakeSession(FakeResponse(200))
    bot, _ = _make(s)
    c7 = TgClient(lambda: bot, default_timeout=7, retry_backoff=0)
    c7.call("m")
    assert s.posts[0]["timeout"] == 7


def test_call_4xx_raises_without_retry():
    s = FakeSession(FakeResponse(400, text="bad request"))
    _, c = _make(s)
    with pytest.raises(requests.HTTPError):
        c.call("sendMessage", x=1)
    assert len(s.posts) == 1  # 4xx is deterministic — no retry


def test_call_5xx_retries_then_succeeds():
    s = FakeSession(FakeResponse(503), FakeResponse(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.posts) == 2


def test_call_connection_error_retries():
    s = FakeSession(requests.ConnectionError("x"), FakeResponse(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.posts) == 2


def test_call_no_retry_when_disabled():
    s = FakeSession(FakeResponse(503))
    _, c = _make(s, transient_retries=0)
    with pytest.raises(requests.HTTPError):
        c.call("m")
    assert len(s.posts) == 1


def test_call_200_with_invalid_json_retries_as_transient():
    """R2: a middlebox 200 whose body isn't JSON (proxy HTML) is transient in
    nature — it must go through the retry ladder like a 5xx, not escape as an
    undocumented JSONDecodeError after the first attempt."""
    bad = requests.models.Response()
    bad.status_code = 200
    bad._content = b"<html>gateway</html>"
    s = FakeSession(bad, FakeResponse(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.posts) == 2


def test_call_timeout_error_retries():
    s = FakeSession(requests.Timeout("t"), FakeResponse(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.posts) == 2


def test_call_httperror_without_response_is_transient():
    """An HTTPError carrying no response (raised synthetically or by an odd
    adapter) has no status to judge by — it goes down the transient path."""
    s = FakeSession(requests.HTTPError("boom"), FakeResponse(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.posts) == 2


# ---- send_message -------------------------------------------------------------
def test_send_message_html_payload():
    s = FakeSession(FakeResponse(200))
    _, c = _make(s)
    c.send_message(7, "<b>hi</b>", reply_markup={"k": 1})
    j = s.posts[0]["json"]
    assert j["chat_id"] == 7 and j["parse_mode"] == "HTML"
    assert j["disable_web_page_preview"] is True and j["reply_markup"] == {"k": 1}


def test_send_message_entities_drop_parse_mode():
    s = FakeSession(FakeResponse(200))
    _, c = _make(s)
    c.send_message(7, "hi", entities=[{"type": "text_mention"}])
    j = s.posts[0]["json"]
    assert "parse_mode" not in j and j["entities"] == [{"type": "text_mention"}]


def test_send_message_reply_to_allows_without_reply():
    s = FakeSession(FakeResponse(200))
    _, c = _make(s)
    c.send_message(7, "hi", reply_to=42)
    j = s.posts[0]["json"]
    assert j["reply_to_message_id"] == 42 and j["allow_sending_without_reply"] is True


def test_send_message_dispatches_through_bot_tg():
    """Monkeypatch contract: send_message calls bot.tg (patchable), not self.call."""
    bot, c = _make(FakeSession())
    seen = {}
    bot.tg = lambda method, **p: seen.setdefault("c", (method, p)) or {"ok": True}
    c.send_message(7, "hi")
    assert seen["c"][0] == "sendMessage"


def test_send_message_truncation_drops_entities_beyond_cut():
    """R1: when truncation shortens the text, entities that no longer fit in it
    entirely (offset+length past the new end) must be dropped — passing them
    verbatim makes TG reject the whole send with a 400 (no fallback on the
    send path) and the message is lost."""
    s = FakeSession(FakeResponse(200))
    bot, c = _make(s)
    bot._truncate = lambda t: t[:10]
    ents = [{"type": "bold", "offset": 0, "length": 5},        # fully inside
            {"type": "underline", "offset": 5, "length": 5},   # ends exactly at cut
            {"type": "italic", "offset": 8, "length": 5},      # straddles the cut
            {"type": "code", "offset": 20, "length": 3}]       # fully beyond
    c.send_message(7, "x" * 30, entities=ents)
    j = s.posts[0]["json"]
    assert j["text"] == "x" * 10
    assert j["entities"] == ents[:2]
    assert "parse_mode" not in j


def test_send_message_untruncated_text_keeps_entities_verbatim():
    """R1 guard: a text the truncator leaves alone keeps its entities untouched
    (and entities still suppress parse_mode)."""
    s = FakeSession(FakeResponse(200))
    bot, c = _make(s)
    bot._truncate = lambda t: t[:10]
    ents = [{"type": "bold", "offset": 0, "length": 5}]
    c.send_message(7, "hello", entities=ents)
    j = s.posts[0]["json"]
    assert j["entities"] == ents
    assert "parse_mode" not in j


def test_send_message_applies_truncate():
    """T10: the outgoing text is what bot._truncate returned — nothing pinned
    this while the global fixture's _truncate was the identity."""
    s = FakeSession(FakeResponse(200))
    bot, c = _make(s)
    bot._truncate = lambda t: "T:" + t[:3]
    c.send_message(7, "hello")
    assert s.posts[0]["json"]["text"] == "T:hel"


def test_edit_message_applies_truncate():
    s = FakeSession(FakeResponse(200))
    bot, c = _make(s)
    bot._truncate = lambda t: "T:" + t[:3]
    c.edit_message(7, 1, "hello")
    assert s.posts[0]["json"]["text"] == "T:hel"


# ---- edit_message -------------------------------------------------------------
def test_edit_not_modified_returns_none():
    s = FakeSession(FakeResponse(400, text="Bad Request: message is not modified"))
    _, c = _make(s)
    assert c.edit_message(1, 2, "x") is None


def test_edit_not_found_falls_back_to_send():
    s = FakeSession(FakeResponse(400, text="message to edit not found"),
                 FakeResponse(200, {"ok": True, "result": {"message_id": 9}}))
    _, c = _make(s)
    out = c.edit_message(1, 2, "x")
    assert out["result"]["message_id"] == 9
    assert s.posts[0]["url"].endswith("/editMessageText")
    assert s.posts[1]["url"].endswith("/sendMessage")


def test_edit_fallback_dispatches_through_bot_send_message():
    """The not-found fallback must go through bot.send_message (patchable surface),
    forwarding the reply_markup too (T11: the markup used to go unasserted)."""
    bot, c = _make(FakeSession(FakeResponse(400, text="message can't be edited")))
    called = {}
    bot.send_message = (lambda cid, text, **k:
                        called.setdefault("x", (cid, text, k.get("reply_markup")))
                        or {"ok": True})
    c.edit_message(1, 2, "hello", reply_markup={"k": 1})
    assert called["x"] == (1, "hello", {"k": 1})


def test_edit_unexpected_error_returns_none_and_logs():
    bot, c = _make(FakeSession(RuntimeError("db")))
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "exception" and "unexpected" in r[1][0]
               for r in bot.log.records)


def test_edit_fallback_send_failure_returns_none_and_logs():
    s = FakeSession(FakeResponse(400, text="message to edit not found"),
                 requests.ConnectionError("net down"))
    bot, c = _make(s, transient_retries=0)
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "exception" and "fallback" in r[1][0]
               for r in bot.log.records)


def test_edit_other_httperror_returns_none_and_warns():
    bot, c = _make(FakeSession(FakeResponse(400, text="Bad Request: can't parse entities")))
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "warning" for r in bot.log.records)


# ---- answer_callback / resolve_chat_name --------------------------------------
def test_answer_callback_swallows_errors():
    bot, c = _make(FakeSession(requests.ConnectionError("down")), transient_retries=0)
    c.answer_callback("cbid", "ok")  # must not raise
    assert any(r[0] == "warning" for r in bot.log.records)


def test_resolve_chat_name_assembles_parts():
    s = FakeSession(FakeResponse(200, {"ok": True,
                             "result": {"first_name": "Ann", "username": "ann"}}))
    _, c = _make(s)
    assert c.resolve_chat_name(5) == "Ann @ann"


def test_resolve_chat_name_failure_returns_empty():
    bot, c = _make(FakeSession(requests.ConnectionError("x")), transient_retries=0)
    assert c.resolve_chat_name(5) == ""


def test_resolve_chat_name_not_ok_returns_empty():
    s = FakeSession(FakeResponse(200, {"ok": False}))
    _, c = _make(s)
    assert c.resolve_chat_name(5) == ""


def test_resolve_chat_name_adds_the_title_of_a_group():
    s = FakeSession(FakeResponse(200, {"ok": True, "result": {"username": "name", "title": "Title",
                                                              "type": "supergroup"}}))
    _, c = _make(s)
    assert c.resolve_chat_name(-100) == "@name Title"


def test_resolve_chat_name_title_alone_for_a_group_without_username():
    s = FakeSession(FakeResponse(200, {"ok": True, "result": {"title": "Only", "type": "group"}}))
    _, c = _make(s)
    assert c.resolve_chat_name(-100) == "Only"


# ---- send_chat_action ---------------------------------------------------------
def test_send_chat_action_posts_the_action():
    s = FakeSession(FakeResponse(), FakeResponse())
    _, c = _make(s)
    c.send_chat_action(7)
    c.send_chat_action(7, "upload_document")
    assert [x["json"] for x in s.posts] == [{"chat_id": 7, "action": "typing"},
                                            {"chat_id": 7, "action": "upload_document"}]
    assert s.posts[0]["url"].endswith("/sendChatAction")


def test_send_chat_action_dispatches_through_bot_tg():
    bot, c = _make(FakeSession())
    seen = {}
    bot.tg = lambda method, **p: seen.setdefault("c", (method, p)) or {"ok": True}
    c.send_chat_action(7)
    assert seen["c"] == ("sendChatAction", {"chat_id": 7, "action": "typing"})


def test_send_chat_action_swallows_errors_and_logs_debug_with_the_traceback():
    bot, c = _make(FakeSession(requests.ConnectionError("down")), transient_retries=0)
    c.send_chat_action(7)                       # must not raise
    assert bot.log.records == [("debug", ("sendChatAction failed",), {"exc_info": True})]


# ---- edit_message: MESSAGE_ID_INVALID --------------------------------------------
def test_edit_message_id_invalid_falls_back_to_send():
    s = FakeSession(FakeResponse(400, text="Bad Request: MESSAGE_ID_INVALID"),
                    FakeResponse(200, {"ok": True, "result": {"message_id": 9}}))
    _, c = _make(s)
    out = c.edit_message(1, 2, "x", reply_markup={"k": 1})
    assert out["result"]["message_id"] == 9
    assert s.posts[0]["url"].endswith("/editMessageText")
    assert s.posts[1]["url"].endswith("/sendMessage")
    assert s.posts[1]["json"]["reply_markup"] == {"k": 1}


# ---- the bot's _redact is given text, never the exception object -----------------
def _text_only_redact(s):
    """A scrubber that takes text only (one bot's _redact is typed that way)."""
    if not isinstance(s, str):
        raise TypeError(f"expected string, got {type(s).__name__}")
    return s.replace(FAKE_TOKEN, "***")


def test_failure_logs_hand_the_scrubber_a_string():
    bot, c = _make(FakeSession(requests.ConnectionError("x"), requests.ConnectionError("y"),
                               FakeResponse(400, text="Bad Request: nope")),
                   transient_retries=0)
    bot._redact = _text_only_redact
    assert c.resolve_chat_name(5) == ""           # debug-logged, not raised
    c.answer_callback("cbid", "ok")               # warning-logged, not raised
    assert c.edit_message(1, 2, "x") is None      # other HTTPError: warning + None
    assert [r[0] for r in bot.log.records] == ["debug", "warning", "warning"]
