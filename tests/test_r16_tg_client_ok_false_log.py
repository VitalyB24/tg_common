"""Tests for the one log line ``TgClient.call`` leaves when, with
``raise_on_status=False``, the reply it hands back is not ok. The body still
comes back unchanged and nothing is raised (the caller judges it by
``.get("ok")``), but a WARNING names the method, the error code and the
description - scrubbed by the bot's ``_redact``, given a string - so a failure
the caller drops on the floor is not silent. A 429 that is returned once the
retry budget is spent (or when there is none) is such a reply too. An ok reply
logs nothing, a non-JSON body keeps its single existing line, and the benign
``message is not modified`` of an unchanged edit is INFO, not WARNING."""
import logging
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common.tg_client as tg_client_mod
from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession
from tg_common.tg_client import Retry429, TgClient

LOGGER = "test-tg-client-not-ok"


def _scrub(s):
    """The bot's scrubber as the strictest consumer types it: text only."""
    if not isinstance(s, str):
        raise TypeError(f"expected string, got {type(s).__name__}")
    return s.replace(FAKE_TOKEN, "***")


def _bot(session):
    """A bot module double with a real logger, so caplog sees the client's lines."""
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = FAKE_TOKEN
    bot._SESSION = session
    bot._truncate = lambda t: t
    bot._redact = _scrub
    bot.log = logging.getLogger(LOGGER)
    return bot


def _client(bot, **kw):
    """A non-raising client wired the production way (bot.tg delegates to it)."""
    kw.setdefault("retry_backoff", 0)
    kw.setdefault("raise_on_status", False)
    client = TgClient(lambda: bot, **kw)
    bot.tg = client.call
    bot.send_message = client.send_message
    return client


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == LOGGER and r.levelno == logging.WARNING]


def test_not_ok_reply_is_returned_unchanged_and_logged_with_method_and_code(caplog):
    body = {"ok": False, "error_code": 400, "description": "Bad Request: message is too long"}
    s = FakeSession(FakeResponse(400, body))
    c = _client(_bot(s))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        out = c.call("sendMessage", chat_id=1, text="hi")
    assert out == body and len(s.posts) == 1          # the body, no raise, no retry
    lines = _warnings(caplog)
    assert len(lines) == 1, lines
    assert "sendMessage" in lines[0] and "400" in lines[0] and "message is too long" in lines[0]


def test_not_ok_description_is_scrubbed_by_the_bot_before_logging(caplog):
    body = {"ok": False, "error_code": 400,
            "description": f"Bad Request: see https://api.telegram.org/bot{FAKE_TOKEN}/x"}
    s = FakeSession(FakeResponse(400, body))
    c = _client(_bot(s))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert c.call("sendMessage", chat_id=1, text="hi") == body
    lines = _warnings(caplog)
    assert len(lines) == 1 and "***" in lines[0], lines
    assert FAKE_TOKEN not in lines[0]


def test_not_ok_reply_without_the_bot_api_fields_is_still_logged(caplog):
    body = {"error": "upstream unavailable"}            # JSON, but not a Bot API body
    s = FakeSession(FakeResponse(503, body))
    c = _client(_bot(s), transient_retries=1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert c.call("getMe") == body
    assert len(s.posts) == 1                            # no status retry on this path
    lines = _warnings(caplog)
    assert len(lines) == 1 and "getMe" in lines[0] and "upstream unavailable" in lines[0], lines


def test_429_returned_after_the_retry_budget_is_logged_as_not_ok(monkeypatch, caplog):
    monkeypatch.setattr(tg_client_mod.time, "sleep", lambda s: None)
    flood = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 2",
             "parameters": {"retry_after": 2}}
    s = FakeSession(FakeResponse(429, flood), FakeResponse(429, flood), FakeResponse(429, flood))
    c = _client(_bot(s), transient_retries=0, on_429=Retry429(max_retries=2, cap=30.0, floor=1))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        out = c.call("sendMessage", chat_id=1, text="hi")
    assert out == flood and len(s.posts) == 3          # the body once the budget is spent
    lines = _warnings(caplog)
    assert sum("429 flood" in m for m in lines) == 2    # one line per retry, as before
    final = [m for m in lines if "flood" not in m]
    assert len(final) == 1 and "sendMessage" in final[0] and "429" in final[0], lines
    assert "Too Many Requests" in final[0]


@pytest.mark.parametrize("on_429", [None, Retry429(max_retries=0, cap=30.0)],
                         ids=["no-policy", "zero-budget"])
def test_429_returned_without_a_retry_budget_is_logged_as_not_ok(on_429, caplog):
    flood = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 5",
             "parameters": {"retry_after": 5}}
    s = FakeSession(FakeResponse(429, flood))
    c = _client(_bot(s), transient_retries=0, on_429=on_429)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert c.call("editMessageText", chat_id=1, message_id=2, text="x") == flood
    assert len(s.posts) == 1
    lines = _warnings(caplog)
    assert len(lines) == 1 and "editMessageText" in lines[0] and "429" in lines[0], lines


def test_ok_reply_logs_nothing(caplog):
    s = FakeSession(FakeResponse(200, {"ok": True, "result": {"message_id": 7}}))
    c = _client(_bot(s))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert c.call("sendMessage", chat_id=1, text="hi")["result"]["message_id"] == 7
    assert _warnings(caplog) == []


def test_non_json_body_keeps_its_single_line(caplog):
    s = FakeSession(FakeResponse(502, json_error=True))
    c = _client(_bot(s), transient_retries=1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        out = c.call("sendMessage", chat_id=1, text="hi")
    assert out == {"ok": False, "description": "non-json response (status 502)"}
    lines = _warnings(caplog)
    assert len(lines) == 1 and "non-JSON" in lines[0] and "502" in lines[0], lines


def test_a_not_modified_edit_reply_is_logged_at_info_not_warning(caplog):
    body = {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
    s = FakeSession(FakeResponse(400, body))
    c = _client(_bot(s))
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert c.call("editMessageText", chat_id=1, message_id=2, text="same") == body
    assert len(s.posts) == 1
    infos = [r.getMessage() for r in caplog.records
             if r.name == LOGGER and r.levelno == logging.INFO]
    assert len(infos) == 1 and "editMessageText" in infos[0] and "not modified" in infos[0], infos
    assert _warnings(caplog) == []                     # benign: no WARNING for it
