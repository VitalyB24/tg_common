"""Tests for the text cap of ``TgClient.answer_callback``. The Bot API takes
0-200 characters in ``answerCallbackQuery.text`` and answers a longer one with
a 400, which the method swallows - the user would watch the button spin until
the client gives up. A longer toast is cut to 199 code points plus an ellipsis
before the call, so a shortened toast still arrives; a text within the cap and
the empty (silent) ack go through untouched, and a failure is still swallowed."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import FAKE_TOKEN, FakeResponse, FakeSession, acks, fake_tg
from tg_common.tg_client import TgClient

LIMIT = 200


class _Log:
    def __init__(self):
        self.records = []

    def warning(self, *a, **k):
        self.records.append(("warning", a))

    def debug(self, *a, **k):
        self.records.append(("debug", a))

    def exception(self, *a, **k):
        self.records.append(("exception", a))


def _bot(session=None):
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = FAKE_TOKEN
    bot._SESSION = session
    bot._truncate = lambda t: t
    bot._redact = lambda s: str(s)
    bot.log = _Log()
    return bot


def _recorded(text):
    """Send `text` through answer_callback over a recording bot.tg; the ack's kwargs."""
    bot = _bot()
    sent = []
    bot.tg = fake_tg(sent)
    TgClient(lambda: bot).answer_callback("cb1", text)
    (ack,) = acks(sent)
    assert ack["callback_query_id"] == "cb1"
    return ack


def test_long_toast_is_cut_to_the_limit_with_an_ellipsis():
    ack = _recorded("x" * 300)
    assert len(ack["text"]) <= LIMIT, len(ack["text"])
    assert ack["text"] == "x" * (LIMIT - 1) + "…"


def test_the_cap_counts_code_points_and_reaches_the_wire():
    s = FakeSession(FakeResponse(200, {"ok": True, "result": True}))
    bot = _bot(s)
    c = TgClient(lambda: bot, retry_backoff=0)
    bot.tg = c.call                                   # production wiring
    c.answer_callback("cb1", "й" * 250)
    assert s.posts[0]["url"].endswith("/answerCallbackQuery")
    assert s.posts[0]["json"] == {"callback_query_id": "cb1", "text": "й" * (LIMIT - 1) + "…"}


def test_one_character_over_the_limit_is_cut_to_the_limit():
    ack = _recorded("a" * (LIMIT + 1))
    assert len(ack["text"]) == LIMIT and ack["text"].endswith("…")


@pytest.mark.parametrize("text", ["ok", "", "b" * LIMIT], ids=["short", "silent", "at-limit"])
def test_text_within_the_limit_goes_through_untouched(text):
    assert _recorded(text)["text"] == text


def test_a_failure_with_a_long_toast_is_still_swallowed():
    bot = _bot(FakeSession(requests.ConnectionError("down")))
    c = TgClient(lambda: bot, transient_retries=0, retry_backoff=0)
    bot.tg = c.call
    c.answer_callback("cb1", "z" * 300)               # must not raise
    assert [r[0] for r in bot.log.records] == ["warning"]
