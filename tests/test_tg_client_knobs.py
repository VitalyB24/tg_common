"""Tests for the TgClient knobs that let a consumer keep its own policy on the
shared mechanism: the per-call ``http_timeout`` / ``retries``, the ``Retry429``
wait on a 429, the exponential backoff and ``raise_on_status=False``. Every
default is the 2-attempt / fixed-backoff / raise-on-4xx policy the older tests
pin, so those stay untouched."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common.tg_client as tg_client_mod
from tg_common.tg_client import Retry429, TgClient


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


class _BareResp:
    """A reply as an unattended runner's test doubles shape it: a status and
    ``json()``, no ``raise_for_status`` and no ``text``."""
    def __init__(self, status, payload=None, *, html=False):
        self.status_code = status
        self._payload = payload
        self._html = html

    def json(self):
        if self._html:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._payload


class _StatuslessResp:
    """A reply as a long-job driver's test doubles shape it: ``raise_for_status``
    and ``json()`` only — no ``status_code`` anywhere, not even on the error."""
    def __init__(self, error_text=None):
        self._error_text = error_text

    def raise_for_status(self):
        if self._error_text is not None:
            err = requests.HTTPError("400")
            err.response = types.SimpleNamespace(text=self._error_text)
            raise err

    def json(self):
        return {"ok": True, "result": {"message_id": 1}}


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

    def messages(self, level="warning"):
        return [r[1][0] % r[1][1:] for r in self.records if r[0] == level]


def _bot(session):
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    bot._SESSION = session
    bot._truncate = lambda t: t
    bot._redact = lambda s: str(s)
    bot.log = _Log()
    return bot


def _client(bot, **kw):
    """A client wired the production way: bot.tg / bot.send_message delegate
    to it, so send/edit dispatch through the patchable surfaces."""
    kw.setdefault("retry_backoff", 0)
    client = TgClient(lambda: bot, **kw)
    bot.tg = client.call
    bot.send_message = client.send_message
    return client


def _sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(tg_client_mod.time, "sleep", lambda s: slept.append(s))
    return slept


# ---- K1: per-call http_timeout / retries ---------------------------------------
def test_call_http_timeout_overrides_the_default_for_one_call():
    s = _Session(_Resp(), _Resp())
    c = _client(_bot(s), default_timeout=40)
    c.call("m", http_timeout=8)
    c.call("m")
    assert [x["timeout"] for x in s.calls] == [8, 40]


def test_call_http_timeout_is_not_part_of_the_payload():
    s = _Session(_Resp())
    c = _client(_bot(s))
    c.call("m", http_timeout=8, retries=0, chat_id=1)
    assert s.calls[0]["json"] == {"chat_id": 1}


def test_call_retries_raises_the_attempt_budget_for_one_call():
    s = _Session(_Resp(503), _Resp(503), _Resp(200, {"ok": True}))
    c = _client(_bot(s), transient_retries=0)
    assert c.call("m", retries=2)["ok"] is True
    assert len(s.calls) == 3


def test_call_retries_zero_disables_the_retry_for_one_call():
    s = _Session(_Resp(503))
    c = _client(_bot(s), transient_retries=1)
    with pytest.raises(requests.HTTPError):
        c.call("m", retries=0)
    assert len(s.calls) == 1


def test_send_message_forwards_http_timeout_to_post_and_keeps_it_out_of_json():
    s = _Session(_Resp())
    c = _client(_bot(s))
    c.send_message(7, "hi", http_timeout=8)
    assert s.calls[0]["timeout"] == 8
    assert "http_timeout" not in s.calls[0]["json"]
    assert s.calls[0]["json"]["text"] == "hi"


def test_send_message_without_knobs_passes_the_payload_alone_to_bot_tg():
    bot = _bot(_Session())
    c = _client(bot)
    seen = {}
    bot.tg = lambda method, **p: seen.update(p) or {"ok": True}
    c.send_message(7, "hi")
    assert "http_timeout" not in seen and "retries" not in seen


def test_send_message_knobs_reach_bot_tg_as_reserved_kwargs():
    bot = _bot(_Session())
    c = _client(bot)
    seen = {}
    bot.tg = lambda method, **p: seen.update(p) or {"ok": True}
    c.send_message(7, "hi", http_timeout=8, retries=0)
    assert seen["http_timeout"] == 8 and seen["retries"] == 0


def test_edit_message_forwards_the_knobs_to_the_edit_and_the_fallback_send():
    """A long-job driver edits a heartbeat with a short timeout from the thread
    draining a subprocess; when the target is gone, the fallback send must run
    on the same short timeout — a default 40 s there re-introduces the stall."""
    s = _Session(_Resp(400, text="Bad Request: message to edit not found"),
                 _Resp(200, {"ok": True, "result": {"message_id": 9}}))
    c = _client(_bot(s), transient_retries=0)
    out = c.edit_message(1, 2, "heartbeat", http_timeout=8)
    assert out["result"]["message_id"] == 9
    assert [x["timeout"] for x in s.calls] == [8, 8]
    assert s.calls[1]["url"].endswith("/sendMessage")
    assert "http_timeout" not in s.calls[1]["json"]


def test_edit_message_retries_knob_limits_the_edit_attempts():
    s = _Session(_Resp(503))
    bot = _bot(s)
    c = _client(bot, transient_retries=1)
    assert c.edit_message(1, 2, "x", retries=0) is None
    assert len(s.calls) == 1


# ---- K2: Retry429 ---------------------------------------------------------------
def test_429_without_a_policy_is_a_4xx_raised_at_once(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(429, {"ok": False, "parameters": {"retry_after": 3}}))
    c = _client(_bot(s))
    with pytest.raises(requests.HTTPError):
        c.call("m")
    assert len(s.calls) == 1 and slept == []


def test_429_policy_sleeps_retry_after_then_retries(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(429, {"ok": False, "parameters": {"retry_after": 7}}),
                 _Resp(200, {"ok": True}))
    bot = _bot(s)
    c = _client(bot, on_429=Retry429(max_retries=2, cap=30.0))
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 2 and slept == [7.0]
    assert any("429" in m for m in bot.log.messages())


def test_429_policy_caps_retry_after(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(429, {"ok": False, "parameters": {"retry_after": 99999}}),
                 _Resp(200, {"ok": True}))
    c = _client(_bot(s), on_429=Retry429(max_retries=1, cap=30.0))
    c.call("m")
    assert slept == [30.0]


def test_429_policy_floor_lifts_a_zero_retry_after(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(429, {"ok": False, "parameters": {"retry_after": 0}}),
                 _Resp(200, {"ok": True}))
    c = _client(_bot(s), on_429=Retry429(max_retries=1, cap=30.0, floor=1))
    c.call("m")
    assert slept == [1.0]


def test_429_policy_default_when_retry_after_is_missing_or_malformed(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(429, {"ok": False}),
                 _Resp(429, {"ok": False, "parameters": {"retry_after": "soon"}}),
                 _Resp(200, {"ok": True}))
    c = _client(_bot(s), on_429=Retry429(max_retries=2, cap=30.0, default=2.5))
    c.call("m")
    assert slept == [2.5, 2.5]


def test_429_policy_budget_spent_raises_with_raise_on_status(monkeypatch):
    slept = _sleeps(monkeypatch)
    flood = {"ok": False, "parameters": {"retry_after": 1}}
    s = _Session(_Resp(429, flood), _Resp(429, flood), _Resp(429, flood), _Resp(429, flood))
    c = _client(_bot(s), transient_retries=0, on_429=Retry429(max_retries=3, cap=30.0))
    with pytest.raises(requests.HTTPError):
        c.call("m")
    assert len(s.calls) == 4 and slept == [1.0, 1.0, 1.0]


def test_429_policy_budget_spent_returns_the_body_without_raise_on_status(monkeypatch):
    _sleeps(monkeypatch)
    flood = {"ok": False, "error_code": 429, "parameters": {"retry_after": 2}}
    s = _Session(_BareResp(429, flood), _BareResp(429, flood), _BareResp(429, flood))
    c = _client(_bot(s), transient_retries=0, raise_on_status=False,
                on_429=Retry429(max_retries=2, cap=30.0, floor=1))
    out = c.call("m")
    assert out["ok"] is False and out["error_code"] == 429
    assert len(s.calls) == 3


def test_429_budget_is_separate_from_the_transient_budget(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(503), _Resp(429, {"ok": False, "parameters": {"retry_after": 2}}),
                 _Resp(200, {"ok": True}))
    c = _client(_bot(s), transient_retries=1, on_429=Retry429(max_retries=1, cap=30.0))
    assert c.call("m")["ok"] is True
    assert len(s.calls) == 3 and slept == [0, 2.0]


def test_429_with_a_non_json_body_uses_the_default_wait(monkeypatch):
    slept = _sleeps(monkeypatch)
    html = requests.models.Response()
    html.status_code = 429
    html._content = b"<html>too many</html>"
    s = _Session(html, _Resp(200, {"ok": True}))
    c = _client(_bot(s), on_429=Retry429(max_retries=1, cap=30.0, default=1.5))
    assert c.call("m")["ok"] is True
    assert slept == [1.5]


# ---- K3: backoff ------------------------------------------------------------------
def test_exponential_backoff_doubles_from_retry_backoff(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(requests.ConnectionError("a"), _Resp(503), requests.Timeout("c"),
                 _Resp(200, {"ok": True}))
    c = _client(_bot(s), transient_retries=3, retry_backoff=1.0,
                backoff="exponential", backoff_cap=8.0)
    assert c.call("m")["ok"] is True
    assert slept == [1.0, 2.0, 4.0]


def test_exponential_backoff_is_capped(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(503), _Resp(503), _Resp(503), _Resp(200, {"ok": True}))
    c = _client(_bot(s), transient_retries=3, retry_backoff=4.0,
                backoff="exponential", backoff_cap=8.0)
    c.call("m")
    assert slept == [4.0, 8.0, 8.0]


def test_fixed_backoff_is_the_default(monkeypatch):
    slept = _sleeps(monkeypatch)
    s = _Session(_Resp(503), _Resp(503), _Resp(200, {"ok": True}))
    bot = _bot(s)
    c = TgClient(lambda: bot, transient_retries=2)
    c.call("m")
    assert slept == [0.5, 0.5]


def test_unknown_backoff_is_rejected():
    with pytest.raises(ValueError):
        TgClient(lambda: None, backoff="linear")


def test_transient_retry_is_logged_without_the_request_url():
    s = _Session(requests.ConnectionError("https://api.telegram.org/bot123:X/m down"),
                 _Resp(200, {"ok": True}))
    bot = _bot(s)
    c = _client(bot, transient_retries=1)
    c.call("sendMessage")
    (line,) = bot.log.messages()
    assert "sendMessage" in line and "ConnectionError" in line and "1/2" in line
    assert "bot123" not in line


# ---- K4: raise_on_status=False --------------------------------------------------
def test_raise_off_returns_the_body_of_any_status_without_retry():
    s = _Session(_BareResp(500, {"ok": False, "description": "Internal"}))
    c = _client(_bot(s), transient_retries=1, raise_on_status=False)
    out = c.call("m")
    assert out == {"ok": False, "description": "Internal"}
    assert len(s.calls) == 1


def test_raise_off_returns_a_4xx_body_instead_of_raising():
    s = _Session(_BareResp(400, {"ok": False, "error_code": 400, "description": "bad"}))
    c = _client(_bot(s), raise_on_status=False)
    assert c.call("m")["error_code"] == 400


def test_raise_off_degrades_a_non_json_body_to_not_ok():
    s = _Session(_BareResp(502, html=True))
    bot = _bot(s)
    c = _client(bot, transient_retries=1, raise_on_status=False)
    out = c.call("sendMessage", chat_id=1, text="hi")
    assert out == {"ok": False, "description": "non-json response (status 502)"}
    assert len(s.calls) == 1
    assert any("non-JSON" in m and "502" in m for m in bot.log.messages())


def test_raise_off_works_on_a_reply_with_only_status_and_json():
    s = _Session(_BareResp(200, {"ok": True, "result": {"message_id": 7}}))
    c = _client(_bot(s), raise_on_status=False)
    assert c.call("m")["result"]["message_id"] == 7


def test_raise_off_network_error_still_raises_after_the_transient_retries():
    s = _Session(requests.ConnectionError("x"), requests.ConnectionError("y"))
    c = _client(_bot(s), transient_retries=1, raise_on_status=False)
    with pytest.raises(requests.ConnectionError):
        c.call("m")
    assert len(s.calls) == 2


def test_raise_off_send_message_never_raises_on_a_status():
    s = _Session(_BareResp(403, {"ok": False, "error_code": 403, "description": "blocked"}))
    c = _client(_bot(s), raise_on_status=False)
    assert c.send_message(1, "hi")["ok"] is False


# ---- replies and errors without a status code -----------------------------------
def test_http_error_without_a_status_on_its_response_is_not_a_crash():
    s = _Session(_StatuslessResp("Bad Request: message to edit not found"))
    c = _client(_bot(s), transient_retries=0)
    with pytest.raises(requests.HTTPError):
        c.call("editMessageText")
    assert len(s.calls) == 1


def test_reply_without_a_status_code_takes_the_normal_path_even_with_a_429_policy():
    s = _Session(_StatuslessResp())
    c = _client(_bot(s), on_429=Retry429(max_retries=1, cap=30.0))
    assert c.call("m")["result"]["message_id"] == 1


def test_edit_fallback_works_on_statusless_doubles_with_a_per_call_timeout():
    s = _Session(_StatuslessResp("Bad Request: message to edit not found"), _StatuslessResp())
    c = _client(_bot(s), transient_retries=0)
    out = c.edit_message(5, 1, "heartbeat", http_timeout=8)
    assert out["result"]["message_id"] == 1
    assert [x["timeout"] for x in s.calls] == [8, 8]
