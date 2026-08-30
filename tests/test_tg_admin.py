"""Tests for tg_common.tg_admin.AdminMenu — the shared inline owner admin menu.

The owner gate is a security property: only ENV-whitelisted principals may see
the menu, list/revoke guests or trigger a restart. S1 (audit r11): the gate ran
on chat_id only, so a GROUP id in the ENV-whitelist would have handed owner
rights to every member — the optional from_id parameter gates on the actual
sender instead.
"""
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.tg_admin import AdminMenu

OWNER = 42
GROUP = -100500
GUEST = 555


class _Recorder:
    def __init__(self):
        self.sends = []      # (chat_id, text, reply_markup)
        self.edits = []      # (chat_id, msg_id, text, reply_markup)
        self.acks = []       # (cb_id, text)

    def send(self, chat_id, text, reply_markup=None):
        self.sends.append((chat_id, text, reply_markup))

    def edit(self, chat_id, msg_id, text, reply_markup=None):
        self.edits.append((chat_id, msg_id, text, reply_markup))

    def answer_cb(self, cb_id, text=""):
        self.acks.append((cb_id, text))


def _auth(env=(OWNER,), dynamic=()):
    """Fake TgAuth: just the surface AdminMenu touches."""
    d = set(dynamic)
    ns = SimpleNamespace()
    ns.env_whitelist = set(env)
    ns.list_dynamic = lambda: sorted(d)
    ns.is_env = lambda cid: cid in ns.env_whitelist
    ns.revoked = []

    def revoke(cid):
        ns.revoked.append(cid)
        if cid in d:
            d.remove(cid)
            return True
        return False

    ns.revoke = revoke
    return ns


def _menu(auth=None, **kw):
    rec = _Recorder()
    menu = AdminMenu(auth=auth if auth is not None else _auth(),
                     send=rec.send, edit=rec.edit, answer_cb=rec.answer_cb, **kw)
    return menu, rec


# ---- S1: from_id actor gate (fails on pre-fix code: no such parameter) --------

def test_show_main_group_whitelisted_guest_from_id_denied():
    """A group id in the ENV-whitelist must not hand /admin to every member:
    with from_id given, the gate is the SENDER, not the chat."""
    menu, rec = _menu(_auth(env=(GROUP,)))
    menu.show_main(GROUP, from_id=GUEST)
    assert len(rec.sends) == 1
    assert "владельцу" in rec.sends[0][1]     # refusal text
    assert rec.sends[0][2] is None            # and no menu keyboard


def test_show_main_group_whitelisted_owner_from_id_allowed():
    menu, rec = _menu(_auth(env=(GROUP, OWNER)))
    menu.show_main(GROUP, from_id=OWNER)
    assert len(rec.sends) == 1
    assert rec.sends[0][2] is not None        # menu keyboard rendered


def test_callback_group_whitelisted_guest_from_id_denied():
    menu, rec = _menu(_auth(env=(GROUP,), dynamic=(GUEST,)))
    assert menu.handle_callback(GROUP, 1, "adm:users", "cb1", from_id=GUEST) is True
    assert rec.edits == []                    # no admin screen rendered
    assert rec.acks == [("cb1", "⛔ Только владельцу")]


def test_callback_group_whitelisted_owner_from_id_allowed():
    menu, rec = _menu(_auth(env=(GROUP, OWNER)))
    assert menu.handle_callback(GROUP, 1, "adm:main", "cb1", from_id=OWNER) is True
    assert len(rec.edits) == 1                # main screen rendered


def test_show_main_from_id_none_keeps_chat_gate():
    """from_id omitted → pre-S1 behavior: the chat id itself is the principal
    (keeps every existing bot call-site working unchanged)."""
    menu, rec = _menu(_auth(env=(OWNER,)))
    menu.show_main(OWNER)
    assert len(rec.sends) == 1 and rec.sends[0][2] is not None
    menu.show_main(GUEST)
    assert "владельцу" in rec.sends[1][1]


# ---- T1: owner-gate + screens characterization (green from day one) -----------

def test_non_adm_data_not_consumed():
    menu, rec = _menu()
    assert menu.handle_callback(OWNER, 1, "winrb:ask", "cb") is False
    assert rec.acks == [] and rec.edits == []


def test_callback_non_owner_denied_with_toast():
    menu, rec = _menu(_auth(env=(OWNER,)))
    assert menu.handle_callback(GUEST, 1, "adm:main", "cb9") is True
    assert rec.acks == [("cb9", "⛔ Только владельцу")]
    assert rec.edits == []


def test_show_main_non_owner_refused():
    menu, rec = _menu(_auth(env=(OWNER,)))
    menu.show_main(GUEST)
    assert len(rec.sends) == 1
    assert "владельцу" in rec.sends[0][1] and rec.sends[0][2] is None


def test_users_screen_lists_env_and_dynamic():
    menu, rec = _menu(_auth(env=(OWNER,), dynamic=(GUEST,)))
    menu.handle_callback(OWNER, 1, "adm:users", "cb")
    assert rec.acks == [("cb", "")]           # eager ack, no error text
    cid, mid, text, kb = rec.edits[0]
    assert (cid, mid) == (OWNER, 1)
    assert f"<code>{OWNER}</code>" in text and f"<code>{GUEST}</code>" in text
    assert kb is not None                     # back/close keyboard


def test_revoke_screen_renders_guest_buttons():
    menu, rec = _menu(_auth(env=(OWNER,), dynamic=(GUEST,)))
    menu.handle_callback(OWNER, 1, "adm:revoke", "cb")
    kb = rec.edits[0][3]
    datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    texts = [b["text"] for row in kb["inline_keyboard"] for b in row]
    assert f"adm:rev:{GUEST}" in datas
    assert any(str(GUEST) in t for t in texts)


def test_revoke_screen_empty_dynamic():
    menu, rec = _menu(_auth(env=(OWNER,)))
    menu.handle_callback(OWNER, 1, "adm:revoke", "cb")
    assert "никто не авторизован" in rec.edits[0][2]


def test_malformed_rev_and_do_targets_consumed_silently():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    assert menu.handle_callback(OWNER, 1, "adm:rev:abc", "cb1") is True
    assert menu.handle_callback(OWNER, 1, "adm:do:abc", "cb2") is True
    assert rec.edits == []                     # no screen, no crash
    assert auth.revoked == []


def test_do_revoke_env_id_refused():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    menu.handle_callback(OWNER, 1, f"adm:do:{OWNER}", "cb")
    assert "ENV-whitelist" in rec.edits[0][2]
    assert auth.revoked == []                  # revoke NOT reached


def test_do_revoke_guest_revokes():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    menu.handle_callback(OWNER, 1, f"adm:do:{GUEST}", "cb")
    assert auth.revoked == [GUEST]
    assert "✅" in rec.edits[0][2]


def test_restart_flow_confirm_then_invoke():
    calls = []
    menu, rec = _menu(restart_fn=calls.append)
    menu.handle_callback(OWNER, 1, "adm:restart", "cb1")
    assert "Перезапустить бота?" in rec.edits[0][2]     # confirm screen first
    assert calls == []
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb2")
    assert calls == [OWNER]


def test_restart_without_restart_fn_is_silent():
    menu, rec = _menu()
    assert menu.handle_callback(OWNER, 1, "adm:restart", "cb1") is True
    assert menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb2") is True
    assert rec.edits == []


def test_restart_fn_failure_reports():
    def bad(cid):
        raise RuntimeError("wmi down")
    menu, rec = _menu(restart_fn=bad)
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb")
    assert any("Не смог" in s[1] for s in rec.sends)


def test_kb_main_optional_buttons():
    menu, _ = _menu()
    datas = [b["callback_data"]
             for row in menu._kb_main()["inline_keyboard"] for b in row]
    assert "adm:restart" not in datas
    assert "winrb:ask" not in datas and "cliupd:ask" not in datas
    menu2, _ = _menu(restart_fn=lambda cid: None)
    menu2.show_reboot = True
    menu2.show_update = True
    datas2 = [b["callback_data"]
              for row in menu2._kb_main()["inline_keyboard"] for b in row]
    assert "adm:restart" in datas2
    assert "winrb:ask" in datas2 and "cliupd:ask" in datas2


def test_revoke_list_long_label_truncated():
    long_name = "Очень Длинное Имя Гостя Которое Не Влезает В Кнопку"
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth, resolve_name=lambda cid: long_name)
    menu.handle_callback(OWNER, 1, "adm:revoke", "cb")
    label = rec.edits[0][3]["inline_keyboard"][0][0]["text"]
    assert label.endswith("…") and len(label) == 38


def test_resolve_name_failure_falls_back_to_id():
    def bad_resolve(cid):
        raise RuntimeError("api down")
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth, resolve_name=bad_resolve)
    menu.handle_callback(OWNER, 1, "adm:users", "cb")
    assert f"<code>{GUEST}</code>" in rec.edits[0][2]   # bare id, no crash
