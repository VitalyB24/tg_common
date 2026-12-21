"""The owner's reply to /revoke.

A non-numeric argument is echoed escaped and clipped, so the reply is always
markup Telegram accepts. A revoke that did not reach the disk says so: the
chat is out of the granted set in memory, but the store still carries it and a
restart would let it back in.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_auth
from tg_common.tg_admin import AdminMenu
from tg_common.tg_auth import TgAuth

OWNER, G1, G2 = 100000001, 100000002, 100000003
CODE = "code-x"
CAVEAT = "На диск не записано"


def _auth(tmp_path) -> TgAuth:
    store = tmp_path / "authorized_chats.json"
    store.write_text(json.dumps({"chat_ids": [G1, G2]}), encoding="utf-8")
    return TgAuth({OWNER}, CODE, store)


def _refuse_writes(monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise PermissionError(13, "The process cannot access the file because it is being used by another process")

    monkeypatch.setattr(tg_auth, "atomic_write_json", refuse)


def _menu(auth):
    edits = []
    menu = AdminMenu(auth=auth,
                     send=lambda chat_id, text, reply_markup=None: None,
                     edit=lambda chat_id, msg_id, text, reply_markup=None: edits.append(text),
                     answer_cb=lambda cb_id, text="": None)
    return menu, edits


# ---- the argument that is not a number ----------------------------------------

def test_reply_escapes_a_non_numeric_argument(tmp_path):
    reply = _auth(tmp_path).handle_admin_cmd(OWNER, "/revoke <id>")
    assert reply == "❌ Неверный chat_id: <code>&lt;id&gt;</code>"


def test_reply_clips_a_long_argument(tmp_path):
    reply = _auth(tmp_path).handle_admin_cmd(OWNER, "/revoke " + "x" * 5000)
    assert "x" * 64 in reply and "x" * 65 not in reply


def test_reply_to_a_plain_word_is_unchanged(tmp_path):
    assert _auth(tmp_path).handle_admin_cmd(OWNER, "/revoke abc") == "❌ Неверный chat_id: <code>abc</code>"


# ---- the revoke that did not reach the disk -----------------------------------

def test_command_reply_says_when_the_revoke_was_not_saved(tmp_path, monkeypatch):
    auth = _auth(tmp_path)
    _refuse_writes(monkeypatch)
    reply = auth.handle_admin_cmd(OWNER, f"/revoke {G1}")
    assert reply.startswith(f"✅ Отозван <code>{G1}</code>.") and CAVEAT in reply
    assert not auth.is_authorized(G1)                       # revoked in memory all the same


def test_menu_reply_says_when_the_revoke_was_not_saved(tmp_path, monkeypatch):
    auth = _auth(tmp_path)
    menu, edits = _menu(auth)
    _refuse_writes(monkeypatch)
    menu.handle_callback(OWNER, 1, f"adm:do:{G1}", "cb")
    assert "Отозван" in edits[-1] and CAVEAT in edits[-1]


def test_reply_to_a_saved_revoke_carries_no_caveat(tmp_path):
    auth = _auth(tmp_path)
    assert auth.handle_admin_cmd(OWNER, f"/revoke {G1}") == f"✅ Отозван <code>{G1}</code>."
    menu, edits = _menu(auth)
    menu.handle_callback(OWNER, 1, f"adm:do:{G2}", "cb")
    assert "Отозван" in edits[-1] and CAVEAT not in edits[-1]


def test_caveat_does_not_stick_to_the_next_saved_revoke(tmp_path, monkeypatch):
    auth = _auth(tmp_path)
    with monkeypatch.context() as held:
        _refuse_writes(held)
        assert CAVEAT in auth.handle_admin_cmd(OWNER, f"/revoke {G1}")
    assert auth.handle_admin_cmd(OWNER, f"/revoke {G2}") == f"✅ Отозван <code>{G2}</code>."
