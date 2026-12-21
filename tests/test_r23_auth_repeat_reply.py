"""`/auth <code>` from a chat that already has access: handle_admin_cmd answers
it with one fixed line and does nothing else - the code is not compared, no
attempt is counted, nobody is blocked, the store and its file stay as they
are and the code reaches no log line. A chat without access is not answered
there at all: its `/auth` goes through try_auth, as before."""
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_auth
from tg_common.tg_auth import MAX_AUTH_ATTEMPTS, TgAuth

OWNER, GUEST, STRANGER = 42, 555, 999
CODE = "synthetic-code-7f3a"
WRONG = "not-the-code"
REPLY = "✅ Доступ уже есть."


def _auth(tmp_path) -> TgAuth:
    store = tmp_path / "auth.json"
    store.write_text(json.dumps({"chat_ids": [GUEST]}), encoding="utf-8")
    return TgAuth({OWNER}, CODE, store)


@pytest.mark.parametrize("chat", [OWNER, GUEST], ids=["owner", "guest"])
@pytest.mark.parametrize("text", [
    f"/auth {CODE}", f"/auth {WRONG}", "/auth", f"/auth\n{CODE}", f"/auth@some_bot {CODE}",
], ids=["right_code", "wrong_code", "bare_command", "code_on_the_next_line", "command_with_the_bot_name"])
def test_a_repeated_auth_of_a_chat_with_access_gets_the_fixed_reply(tmp_path, chat, text):
    assert _auth(tmp_path).handle_admin_cmd(chat, text) == REPLY


def test_a_repeated_auth_counts_no_attempt_and_blocks_nobody(tmp_path):
    auth = _auth(tmp_path)
    replies = [auth.handle_admin_cmd(GUEST, f"/auth {WRONG}") for _ in range(MAX_AUTH_ATTEMPTS + 2)]
    assert replies == [REPLY] * (MAX_AUTH_ATTEMPTS + 2)
    assert auth._attempts == {}
    assert auth._blocked_until == {}
    assert auth._block_count == {}
    assert auth.is_authorized(GUEST)


@pytest.mark.parametrize("chat", [OWNER, GUEST], ids=["owner", "guest"])
def test_a_repeated_auth_with_the_right_code_stores_nothing(tmp_path, monkeypatch, chat):
    auth = _auth(tmp_path)
    before = auth.store_path.read_bytes()
    writes: list = []
    monkeypatch.setattr(tg_auth, "atomic_write_json", lambda *a, **kw: writes.append(a))
    assert auth.handle_admin_cmd(chat, f"/auth {CODE}") == REPLY
    assert writes == []
    assert auth.list_dynamic() == [GUEST]                   # the owner is not turned into a guest
    assert auth.store_path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["auth.json"]


@pytest.mark.parametrize("code", [CODE, WRONG], ids=["right_code", "wrong_code"])
def test_a_repeated_auth_puts_the_code_neither_in_the_reply_nor_in_the_log(tmp_path, caplog, code):
    auth = _auth(tmp_path)
    with caplog.at_level(logging.DEBUG):
        reply = auth.handle_admin_cmd(GUEST, f"/auth {code}")
    assert reply == REPLY
    assert code not in reply
    assert code not in caplog.text
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_a_chat_whose_access_was_revoked_is_not_answered_any_more(tmp_path):
    auth = _auth(tmp_path)
    assert auth.handle_admin_cmd(GUEST, f"/auth {CODE}") == REPLY
    assert auth.revoke(GUEST)
    assert auth.handle_admin_cmd(GUEST, f"/auth {CODE}") is None


def test_a_chat_granted_by_the_code_gets_the_fixed_reply_on_the_next_auth(tmp_path):
    auth = _auth(tmp_path)
    assert auth.try_auth(STRANGER, f"/auth {CODE}") == "✅ Доступ выдан."
    assert auth.handle_admin_cmd(STRANGER, f"/auth {CODE}") == REPLY
    assert auth.list_dynamic() == [GUEST, STRANGER]


# ---- what stays as it was -----------------------------------------------------------------

@pytest.mark.parametrize("text", [f"/auth {CODE}", f"/auth {WRONG}", "/auth"],
                         ids=["right_code", "wrong_code", "bare_command"])
def test_auth_of_a_chat_without_access_is_not_answered_by_the_admin_handler(tmp_path, text):
    auth = _auth(tmp_path)
    assert auth.handle_admin_cmd(STRANGER, text) is None
    assert not auth.is_authorized(STRANGER)
    assert auth._attempts == {}


def test_try_auth_of_a_chat_without_access_counts_and_grants_as_before(tmp_path):
    auth = _auth(tmp_path)
    for n in range(1, MAX_AUTH_ATTEMPTS):
        assert auth.try_auth(STRANGER, f"/auth {WRONG}", now=1000.0 + n) is None
        assert len(auth._attempts[STRANGER]) == n
    assert auth.try_auth(STRANGER, f"/auth {CODE}", now=2000.0) == "✅ Доступ выдан."
    assert auth.is_authorized(STRANGER)
    assert STRANGER not in auth._attempts


@pytest.mark.parametrize("text", ["/authentic place", "auth " + CODE, "/Auth " + CODE, "the /auth " + CODE],
                         ids=["longer_command", "no_slash", "capital_letter", "command_not_first"])
def test_a_text_that_is_not_the_auth_command_is_left_to_the_bot(tmp_path, text):
    auth = _auth(tmp_path)
    assert auth.handle_admin_cmd(OWNER, text) is None
    assert auth.handle_admin_cmd(GUEST, text) is None


def test_whoami_of_a_guest_is_answered_as_before(tmp_path):
    reply = _auth(tmp_path).handle_admin_cmd(GUEST, "/whoami")
    assert f"<code>{GUEST}</code>" in reply and "/revoke" in reply
