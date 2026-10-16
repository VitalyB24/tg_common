"""Tests for FakeResponse with json_error=True: json() raises what a real
requests.Response raises for a non-JSON body - requests.exceptions.JSONDecodeError,
a RequestException and a ValueError at once - so the transport's handling of a
200 with an HTML body is exercised with the fake exactly as with a real reply."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common.tg_client as tg_client_mod
from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession
from tg_common.tg_client import TgClient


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


def _client(session, **kw):
    """A client wired the production way over a FakeSession, no backoff."""
    bot = types.SimpleNamespace(TG_TOKEN=FAKE_TOKEN, _SESSION=session, log=_Log(),
                                _truncate=lambda t: t, _redact=lambda s: str(s))
    kw.setdefault("retry_backoff", 0)
    client = TgClient(lambda: bot, **kw)
    bot.tg = client.call
    bot.send_message = client.send_message
    return bot, client


def test_fake_response_json_error_is_the_requests_json_decode_error():
    with pytest.raises(requests.exceptions.JSONDecodeError) as ei:
        FakeResponse(200, text="<html>", json_error=True).json()
    assert isinstance(ei.value, requests.RequestException)
    assert isinstance(ei.value, ValueError)


def test_client_retries_a_fake_200_with_a_non_json_body_on_the_raise_path(monkeypatch):
    """The default (raise_on_status) path treats a 200 whose body is not JSON as
    transient: with the fake, the retry ladder is taken just like with a real
    reply, and the second attempt's body is returned."""
    slept = []
    monkeypatch.setattr(tg_client_mod.time, "sleep", lambda s: slept.append(s))
    s = FakeSession(FakeResponse(200, text="<html>", json_error=True),
                    FakeResponse(200, {"ok": True, "result": {}}))
    bot, c = _client(s, transient_retries=1)
    assert c.call("m") == {"ok": True, "result": {}}
    assert len(s.posts) == 2
    assert slept == [0]
    assert bot.log.messages() == ["tg m transient (attempt 1/2): non-JSON body, retry in 0.0s"]


def test_client_non_raise_path_still_degrades_a_fake_non_json_body_to_not_ok():
    """raise_on_status=False catches ValueError; the more specific fake error is
    still one, so that path keeps answering with the not-ok dict."""
    s = FakeSession(FakeResponse(200, text="<html>", json_error=True))
    bot, c = _client(s, raise_on_status=False)
    assert c.call("m") == {"ok": False, "description": "non-json response (status 200)"}
    assert len(s.posts) == 1
