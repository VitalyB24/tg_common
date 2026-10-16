"""Tests for tg_common.testing: the fake transport, auth-store isolation, the
pool doubles and the accessors over recorded calls."""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import (DenyAuth, DummyPool, SyncPool, acks, edits, fake_tg,
                               install_fake_tg, isolate_auth, methods, submitted, texts)


def test_fake_tg_records_and_answers_like_send_message():
    sent = []
    tg = fake_tg(sent)
    r = tg("sendMessage", chat_id=5, text="hi")
    assert r == {"ok": True, "result": {"message_id": 999}}
    assert sent == [("sendMessage", {"chat_id": 5, "text": "hi"})]
    failed = fake_tg([], message_id=1, ok=False)("x")
    assert failed["ok"] is False and "result" not in failed and failed["error_code"] == 400


def test_install_fake_tg_patches_the_bot_attribute(monkeypatch):
    bot = SimpleNamespace(tg=None, api=None)
    sent = install_fake_tg(monkeypatch, bot)
    bot.tg("sendMessage", text="a")
    assert sent == [("sendMessage", {"text": "a"})]
    sent2 = install_fake_tg(monkeypatch, bot, attr="api", message_id=7)
    assert bot.api("editMessageText", text="b")["result"]["message_id"] == 7
    assert sent2 == [("editMessageText", {"text": "b"})]


def test_isolate_auth_points_store_to_tmp_and_resets_grants(monkeypatch, tmp_path):
    auth = SimpleNamespace(store_path="C:/live/authorized_chats.json", _dynamic={1, 2},
                           env_whitelist={9})
    isolate_auth(monkeypatch, auth, tmp_path)
    assert auth.store_path == tmp_path / "authorized_chats.json"
    assert auth._dynamic == {555}
    assert auth.env_whitelist == {9}                      # untouched unless given
    isolate_auth(monkeypatch, auth, tmp_path, dynamic=(), env_whitelist={555, -100},
                 store_name="grants.json")
    assert auth._dynamic == set() and auth.env_whitelist == {555, -100}
    assert auth.store_path.name == "grants.json"


def test_dummy_pool_records_and_drains_one_generation():
    pool = DummyPool()
    ran = []

    def again():
        ran.append("again")

    def first(x, *, k=None):
        ran.append(("first", x, k))
        pool.submit(again)

    fut = pool.submit(first, 1, k=2)
    fut.add_done_callback(lambda f: None)
    assert not fut.done()                          # not run yet: drain() completes it
    assert pool.submits == [("first", (1,), {"k": 2})]
    assert submitted(pool) == ["first"]
    pool.drain()
    assert ran == [("first", 1, 2)]                      # the re-submit did not run
    assert submitted(pool) == ["first", "again"]
    pool.drain()
    assert ran[-1] == "again"


def test_sync_pool_runs_inline_and_returns_a_done_future():
    ran = []
    assert SyncPool().submit(lambda x: ran.append(x), 3).done()
    assert ran == [3]


def test_deny_auth_lets_nobody_in():
    a = DenyAuth()
    assert a.is_authorized(5) is False and a.try_auth(5, "code") is None


def test_accessors_over_recorded_calls():
    sent = [("sendMessage", {"text": "a"}), ("editMessageText", {"text": "b"}),
            ("answerCallbackQuery", {"callback_query_id": "1", "text": "ok"}),
            ("sendPhoto", {"caption": "c"})]
    assert methods(sent) == ["sendMessage", "editMessageText", "answerCallbackQuery", "sendPhoto"]
    assert texts(sent) == ["a"]
    assert texts(sent, ("sendMessage", "editMessageText")) == ["a", "b"]
    assert edits(sent) == ["b"]
    assert acks(sent) == [{"callback_query_id": "1", "text": "ok"}]
