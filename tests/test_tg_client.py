"""Tests for tg_common.tg_client.TgClient — the shared transport extracted from
the consumers whose Bot-API layer is genuinely identical — some fully, some
only partially (tg/send/answer; edit/resolve stay bespoke)."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_client import TgClient


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = {"ok": True, "result": {}} if payload is None else payload
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class _Log:
    def __init__(self):
        self.records = []

    def warning(self, *a, **k):
        self.records.append(("warning", a))

    def debug(self, *a, **k):
        self.records.append(("debug", a))

    def exception(self, *a, **k):
        self.records.append(("exception", a))


def _make(session, *, transient_retries=1):
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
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
    s = _Session(_Resp(200, {"ok": True, "result": {"message_id": 5}}))
    _, c = _make(s)
    assert c.call("sendMessage", chat_id=1, text="hi")["result"]["message_id"] == 5
    assert s.calls[0]["url"].endswith("/bot123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/sendMessage")
    assert s.calls[0]["json"] == {"chat_id": 1, "text": "hi"}
    assert s.calls[0]["timeout"] == 40      # R4: the HTTP timeout actually reaches post()


def test_call_custom_default_timeout_reaches_session():
    s = _Session(_Resp(200))
    bot, _ = _make(s)
    c7 = TgClient(lambda: bot, default_timeout=7, retry_backoff=0)
    c7.call("m")
    assert s.calls[0]["timeout"] == 7


def test_call_4xx_raises_without_retry():
    s = _Session(_Resp(400, text="bad request"))
    _, c = _make(s)
    with pytest.raises(requests.HTTPError):
        c.call("sendMessage", x=1)
    assert len(s.calls) == 1  # 4xx is deterministic — no retry


def test_call_5xx_retries_then_succeeds():
    s = _Session(_Resp(503), _Resp(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2


def test_call_connection_error_retries():
    s = _Session(requests.ConnectionError("x"), _Resp(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2


def test_call_no_retry_when_disabled():
    s = _Session(_Resp(503))
    _, c = _make(s, transient_retries=0)
    with pytest.raises(requests.HTTPError):
        c.call("m")
    assert len(s.calls) == 1


def test_call_200_with_invalid_json_retries_as_transient():
    """R2: a middlebox 200 whose body isn't JSON (proxy HTML) is transient in
    nature — it must go through the retry ladder like a 5xx, not escape as an
    undocumented JSONDecodeError after the first attempt."""
    bad = requests.models.Response()
    bad.status_code = 200
    bad._content = b"<html>gateway</html>"
    s = _Session(bad, _Resp(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2


def test_call_timeout_error_retries():
    s = _Session(requests.Timeout("t"), _Resp(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2


def test_call_httperror_without_response_is_transient():
    """An HTTPError carrying no response (raised synthetically or by an odd
    adapter) has no status to judge by — it goes down the transient path."""
    s = _Session(requests.HTTPError("boom"), _Resp(200, {"ok": True}))
    _, c = _make(s, transient_retries=1)
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2


# ---- send_message -------------------------------------------------------------
def test_send_message_html_payload():
    s = _Session(_Resp(200))
    _, c = _make(s)
    c.send_message(7, "<b>hi</b>", reply_markup={"k": 1})
    j = s.calls[0]["json"]
    assert j["chat_id"] == 7 and j["parse_mode"] == "HTML"
    assert j["disable_web_page_preview"] is True and j["reply_markup"] == {"k": 1}


def test_send_message_entities_drop_parse_mode():
    s = _Session(_Resp(200))
    _, c = _make(s)
    c.send_message(7, "hi", entities=[{"type": "text_mention"}])
    j = s.calls[0]["json"]
    assert "parse_mode" not in j and j["entities"] == [{"type": "text_mention"}]


def test_send_message_reply_to_allows_without_reply():
    s = _Session(_Resp(200))
    _, c = _make(s)
    c.send_message(7, "hi", reply_to=42)
    j = s.calls[0]["json"]
    assert j["reply_to_message_id"] == 42 and j["allow_sending_without_reply"] is True


def test_send_message_dispatches_through_bot_tg():
    """Monkeypatch contract: send_message calls bot.tg (patchable), not self.call."""
    bot, c = _make(_Session())
    seen = {}
    bot.tg = lambda method, **p: seen.setdefault("c", (method, p)) or {"ok": True}
    c.send_message(7, "hi")
    assert seen["c"][0] == "sendMessage"


def test_send_message_truncation_drops_entities_beyond_cut():
    """R1: when truncation shortens the text, entities that no longer fit in it
    entirely (offset+length past the new end) must be dropped — passing them
    verbatim makes TG reject the whole send with a 400 (no fallback on the
    send path) and the message is lost."""
    s = _Session(_Resp(200))
    bot, c = _make(s)
    bot._truncate = lambda t: t[:10]
    ents = [{"type": "bold", "offset": 0, "length": 5},        # fully inside
            {"type": "underline", "offset": 5, "length": 5},   # ends exactly at cut
            {"type": "italic", "offset": 8, "length": 5},      # straddles the cut
            {"type": "code", "offset": 20, "length": 3}]       # fully beyond
    c.send_message(7, "x" * 30, entities=ents)
    j = s.calls[0]["json"]
    assert j["text"] == "x" * 10
    assert j["entities"] == ents[:2]
    assert "parse_mode" not in j


def test_send_message_untruncated_text_keeps_entities_verbatim():
    """R1 guard: a text the truncator leaves alone keeps its entities untouched
    (and entities still suppress parse_mode)."""
    s = _Session(_Resp(200))
    bot, c = _make(s)
    bot._truncate = lambda t: t[:10]
    ents = [{"type": "bold", "offset": 0, "length": 5}]
    c.send_message(7, "hello", entities=ents)
    j = s.calls[0]["json"]
    assert j["entities"] == ents
    assert "parse_mode" not in j


def test_send_message_applies_truncate():
    """T10: the outgoing text is what bot._truncate returned — nothing pinned
    this while the global fixture's _truncate was the identity."""
    s = _Session(_Resp(200))
    bot, c = _make(s)
    bot._truncate = lambda t: "T:" + t[:3]
    c.send_message(7, "hello")
    assert s.calls[0]["json"]["text"] == "T:hel"


def test_edit_message_applies_truncate():
    s = _Session(_Resp(200))
    bot, c = _make(s)
    bot._truncate = lambda t: "T:" + t[:3]
    c.edit_message(7, 1, "hello")
    assert s.calls[0]["json"]["text"] == "T:hel"


# ---- edit_message -------------------------------------------------------------
def test_edit_not_modified_returns_none():
    s = _Session(_Resp(400, text="Bad Request: message is not modified"))
    _, c = _make(s)
    assert c.edit_message(1, 2, "x") is None


def test_edit_not_found_falls_back_to_send():
    s = _Session(_Resp(400, text="message to edit not found"),
                 _Resp(200, {"ok": True, "result": {"message_id": 9}}))
    _, c = _make(s)
    out = c.edit_message(1, 2, "x")
    assert out["result"]["message_id"] == 9
    assert s.calls[0]["url"].endswith("/editMessageText")
    assert s.calls[1]["url"].endswith("/sendMessage")


def test_edit_fallback_dispatches_through_bot_send_message():
    """The not-found fallback must go through bot.send_message (patchable surface),
    forwarding the reply_markup too (T11: the markup used to go unasserted)."""
    bot, c = _make(_Session(_Resp(400, text="message can't be edited")))
    called = {}
    bot.send_message = (lambda cid, text, **k:
                        called.setdefault("x", (cid, text, k.get("reply_markup")))
                        or {"ok": True})
    c.edit_message(1, 2, "hello", reply_markup={"k": 1})
    assert called["x"] == (1, "hello", {"k": 1})


def test_edit_unexpected_error_returns_none_and_logs():
    bot, c = _make(_Session(RuntimeError("db")))
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "exception" and "unexpected" in r[1][0]
               for r in bot.log.records)


def test_edit_fallback_send_failure_returns_none_and_logs():
    s = _Session(_Resp(400, text="message to edit not found"),
                 requests.ConnectionError("net down"))
    bot, c = _make(s, transient_retries=0)
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "exception" and "fallback" in r[1][0]
               for r in bot.log.records)


def test_edit_other_httperror_returns_none_and_warns():
    bot, c = _make(_Session(_Resp(400, text="Bad Request: can't parse entities")))
    assert c.edit_message(1, 2, "x") is None
    assert any(r[0] == "warning" for r in bot.log.records)


# ---- answer_callback / resolve_chat_name --------------------------------------
def test_answer_callback_swallows_errors():
    bot, c = _make(_Session(requests.ConnectionError("down")), transient_retries=0)
    c.answer_callback("cbid", "ok")  # must not raise
    assert any(r[0] == "warning" for r in bot.log.records)


def test_resolve_chat_name_assembles_parts():
    s = _Session(_Resp(200, {"ok": True,
                             "result": {"first_name": "Ann", "username": "ann"}}))
    _, c = _make(s)
    assert c.resolve_chat_name(5) == "Ann @ann"


def test_resolve_chat_name_failure_returns_empty():
    bot, c = _make(_Session(requests.ConnectionError("x")), transient_retries=0)
    assert c.resolve_chat_name(5) == ""


def test_resolve_chat_name_not_ok_returns_empty():
    s = _Session(_Resp(200, {"ok": False}))
    _, c = _make(s)
    assert c.resolve_chat_name(5) == ""
