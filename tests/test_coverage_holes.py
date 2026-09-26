# -*- coding: utf-8 -*-
"""Tests for branches the rest of the suite did not exercise: the closing-tag pop
in ``close_open_tags`` and ``truncate``, the admin revoke confirmation screen and
the other ``handle_callback`` branches, an unreadable JSON path, the pruning of
incomplete attempt histories and of the block counter, ``setup_logging`` in its
default mode on an empty root logger, the backoff on a very long outage, an
unwritable crash file, a failed auth-store write and an unreadable or unwritable
notify marker, ``truncate`` with a limit below the suffix, ``TgClient`` edge
branches, ``TokenRegistry.clear`` and a few smaller error paths (the thread hook,
the ``after_poll`` exit, the restart-marker delete, the temp-file cleanup).

Each test pins one branch on purpose, so a change to that branch alone is caught
here.
"""
import faulthandler
import json
import logging
import os
import subprocess
import sys
import threading
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import bot_runtime, polling  # noqa: E402
from tg_common import tg_auth as tg_auth_mod  # noqa: E402
from tg_common.bot_runtime import install_crash_logging, setup_logging  # noqa: E402
from tg_common.jsonstore import load_json  # noqa: E402
from tg_common.polling import backoff_delay, run_long_poll  # noqa: E402
from tg_common.self_restart import consume_restart_marker, write_restart_marker  # noqa: E402
from tg_common.tg_admin import AdminMenu  # noqa: E402
from tg_common.tg_auth import AUTH_BLOCK_SECONDS, TgAuth  # noqa: E402
from tg_common.tg_client import TgClient  # noqa: E402
from tg_common.tg_util import atomic_write_json, close_open_tags, truncate  # noqa: E402
from tg_common.token_registry import TokenRegistry  # noqa: E402


OWNER, GUEST = 42, 555


class _Log:
    """Recorder with the logger surface the modules use: (level, formatted message)."""
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("debug", "info", "warning", "error", "critical", "exception"):
            def f(msg, *a, **k):
                self.records.append((level, (msg % a) if a else msg))
            return f
        raise AttributeError(level)


# ---- admin menu harness (the shape the suite uses) ---------------------------

class _Recorder:
    def __init__(self):
        self.sends, self.edits, self.acks = [], [], []

    def send(self, chat_id, text, reply_markup=None):
        self.sends.append((chat_id, text, reply_markup))

    def edit(self, chat_id, msg_id, text, reply_markup=None):
        self.edits.append((chat_id, msg_id, text, reply_markup))

    def answer_cb(self, cb_id, text=""):
        self.acks.append((cb_id, text))


def _auth(env=(OWNER,), dynamic=()):
    d = set(dynamic)
    ns = types.SimpleNamespace()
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


def _buttons(kb):
    return [b for row in (kb or {}).get("inline_keyboard", []) for b in row]


# ---- TgClient doubles (transport level, like tests/test_tg_client.py) -------

class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = {"ok": True, "result": {}} if payload is None else payload
        self._text = text

    @property
    def text(self):
        if isinstance(self._text, Exception):
            raise self._text
        return self._text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def json(self):
        return self._payload


class _Session:
    def __init__(self, *responses):
        self._responses, self.calls = list(responses), []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        r = self._responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def _client(*responses):
    bot = types.SimpleNamespace()
    bot.TG_TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"   # the suite's dummy token
    bot._SESSION = _Session(*responses)
    bot._truncate = lambda t: t
    bot._redact = lambda s: str(s)
    bot.log = _Log()
    client = TgClient(lambda: bot, transient_retries=1, retry_backoff=0)
    bot.tg = client.call
    bot.send_message = client.send_message
    return bot, client


# ---- crash-logging hooks: save/restore, close the crash file --------------

@pytest.fixture
def _crash_hooks(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    was_enabled = faulthandler.is_enabled()
    yield
    for fh in bot_runtime._CRASH_FILES:
        try:
            fh.close()
        except Exception:
            pass
    bot_runtime._CRASH_FILES.clear()
    if was_enabled:
        faulthandler.enable()          # back to stderr, as before the test
    else:
        faulthandler.disable()


# ============================================================================
# tg_util.close_open_tags: the pop-down branch (a closing tag seen)
# ============================================================================

def test_close_open_tags_pops_the_matching_closer():
    assert close_open_tags("<b>x</b><i>y") == "<b>x</b><i>y</i>"
    assert close_open_tags("<b><i>x</i></b>") == "<b><i>x</i></b>"
    assert close_open_tags("<b>x<i>y</b>z") == "<b>x<i>y</b>z"     # </b> pops past the inner <i>
    assert close_open_tags("x</b>y") == "x</b>y"                    # a stray closer is left alone


def test_truncate_does_not_reclose_a_closed_pair():
    text = "<b>bold</b> " + "a" * 200
    out = truncate(text, 60)
    assert out.count("<b>") == 1 and out.count("</b>") == 1
    assert len(out) <= 60


# ============================================================================
# tg_admin: the adm:rev:<id> confirmation screen
# ============================================================================

def test_confirm_screen_button_carries_the_same_id():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    assert menu.handle_callback(OWNER, 1, f"adm:rev:{GUEST}", "cb1") is True
    text, kb = rec.edits[-1][2], rec.edits[-1][3]
    assert "Отозвать?" in text and f"<code>{GUEST}</code>" in text
    yes = [b for b in _buttons(kb) if b["callback_data"].startswith("adm:do:")]
    assert [b["callback_data"] for b in yes] == [f"adm:do:{GUEST}"]
    back = [b for b in _buttons(kb) if b["callback_data"] == "adm:revoke"]
    assert len(back) == 1
    # click-through: the Yes button revokes exactly that guest
    assert menu.handle_callback(OWNER, 1, yes[0]["callback_data"], "cb2") is True
    assert auth.revoked == [GUEST] and GUEST not in auth.list_dynamic()


def test_confirm_screen_refuses_a_guest_already_gone():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    assert menu.handle_callback(OWNER, 1, "adm:rev:777", "cb") is True
    text, kb = rec.edits[-1][2], rec.edits[-1][3]
    assert "уже не в /auth-списке" in text and "<code>777</code>" in text
    assert "adm:do:" not in json.dumps(kb, ensure_ascii=False)
    assert auth.revoked == []


def test_confirm_screen_refuses_an_env_id():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    assert menu.handle_callback(OWNER, 1, f"adm:rev:{OWNER}", "cb") is True
    text, kb = rec.edits[-1][2], rec.edits[-1][3]
    assert "ENV-whitelist" in text
    assert "adm:do:" not in json.dumps(kb, ensure_ascii=False)


# ============================================================================
# jsonstore.load_json: an unreadable path (a directory here)
# ============================================================================

def test_load_json_unreadable_path_gives_the_default_and_warns(tmp_path):
    log = _Log()
    default = {"a": 1}
    out = load_json(tmp_path, default, log=log)      # a directory: PermissionError / IsADirectoryError
    assert out == {"a": 1} and out is not default
    assert log.records[-1][0] == "warning" and "unreadable" in log.records[-1][1]
    assert load_json(tmp_path, [], log=log, level=None) == []       # silent when asked


# ============================================================================
# tg_auth._prune: incomplete attempt histories and the block-count shed
# ============================================================================

def test_prune_drops_an_expired_incomplete_attempt_history(tmp_path):
    a = TgAuth(env_whitelist=set(), auth_code="SECRET", store_path=tmp_path / "auth.json")
    t = 1_000_000.0
    a.try_auth(5, "/auth WRONG", now=t)                 # one wrong code: a history, no block
    assert 5 in a._attempts and 5 not in a._blocked_until
    a.try_auth(6, "/auth WRONG", now=t + AUTH_BLOCK_SECONDS + 1)
    assert 5 not in a._attempts                         # expired history pruned
    assert 6 in a._attempts                             # the fresh one kept


def test_prune_sheds_an_oversized_block_count_but_keeps_blocked_chats(tmp_path):
    a = TgAuth(env_whitelist=set(), auth_code="SECRET", store_path=tmp_path / "auth.json")
    now = 1_000_000.0
    a._block_count = {i: 1 for i in range(10_001)}
    a._blocked_until = {7: now + 100}
    a._prune(now)
    assert set(a._block_count) == {7}
    # under the threshold nothing is shed
    a._block_count = {i: 1 for i in range(10_000)}
    a._prune(now)
    assert len(a._block_count) == 10_000


# ============================================================================
# bot_runtime.setup_logging default mode on an EMPTY root logger
# ============================================================================

def test_default_setup_logging_attaches_the_file_handler_to_an_empty_root(tmp_path):
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    for h in saved:                     # pytest's capture handlers included: strip INSIDE the call phase
        root.removeHandler(h)
    h = None
    try:
        h = setup_logging(tmp_path / "bot.log", make_formatter=lambda: logging.Formatter("%(message)s"))
        assert h in root.handlers
        assert root.handlers == [h]
        assert root.level == logging.INFO
    finally:
        for x in list(root.handlers):
            root.removeHandler(x)
        if h is not None:
            h.close()
        for x in saved:
            root.addHandler(x)
        root.setLevel(level)


# ============================================================================
# polling.backoff_delay for a long outage; crash file not writable
# ============================================================================

def test_backoff_delay_stays_capped_for_a_very_long_outage():
    assert backoff_delay(65) == 30
    assert backoff_delay(1100, base=3, cap=30) == 30


def test_crash_logging_survives_an_unwritable_crash_file(tmp_path, _crash_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "nodir" / "crash.log")    # parent missing: open() fails
    assert sys.excepthook.__name__ == "_excepthook"                  # hooks still installed
    assert threading.excepthook.__name__ == "_thread_excepthook"
    assert any("faulthandler" in r[1] for r in log.records)
    assert bot_runtime._CRASH_FILES == []


# ============================================================================
# tg_auth: failed store write, notify marker unreadable / unwritable
# ============================================================================

def test_failed_store_write_is_logged_not_raised(tmp_path, monkeypatch, caplog):
    a = TgAuth(env_whitelist=set(), auth_code="SECRET", store_path=tmp_path / "auth.json")

    def boom(*args, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(tg_auth_mod, "atomic_write_json", boom)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        reply = a.try_auth(5, "/auth SECRET", now=1_000_000.0)
    assert reply is not None and a.is_authorized(5)                # granted in memory
    assert any("save failed" in r.getMessage() for r in caplog.records)


def test_unreadable_notify_marker_counts_as_missing(tmp_path, caplog):
    a = TgAuth(env_whitelist={111}, auth_code="x", store_path=tmp_path / "auth.json")
    mp = tmp_path / "marker"
    mp.write_text("not-a-number", encoding="utf-8")
    sent = []
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        res = a.notify_all_throttled(lambda cid, txt: sent.append(cid), "hi", marker_path=mp)
    assert res is True and sent == [111]
    assert any("marker read failed" in r.getMessage() for r in caplog.records)
    assert mp.read_text(encoding="utf-8").strip().isdigit()       # re-stamped


def test_notify_marker_write_failure_still_notifies(tmp_path, caplog):
    a = TgAuth(env_whitelist={111}, auth_code="x", store_path=tmp_path / "auth.json")
    mp = tmp_path / "nodir" / "marker"                              # parent missing: write fails
    sent = []
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        res = a.notify_all_throttled(lambda cid, txt: sent.append(cid), "hi", marker_path=mp)
    assert res is True and sent == [111]
    assert any("marker write failed" in r.getMessage() for r in caplog.records)


# ============================================================================
# tg_admin.handle_callback branches
# ============================================================================

def _bad_ack(cb_id, text=""):
    raise RuntimeError("answerCallbackQuery down")


def test_answer_cb_failure_does_not_break_the_refusal():
    rec = _Recorder()
    menu = AdminMenu(auth=_auth(env=(OWNER,)), send=rec.send, edit=rec.edit, answer_cb=_bad_ack)
    assert menu.handle_callback(GUEST, 1, "adm:main", "cb") is True
    assert rec.edits == [] and rec.sends == []


def test_answer_cb_failure_does_not_break_the_action():
    rec = _Recorder()
    menu = AdminMenu(auth=_auth(env=(OWNER,)), send=rec.send, edit=rec.edit, answer_cb=_bad_ack)
    assert menu.handle_callback(OWNER, 1, "adm:main", "cb") is True
    assert len(rec.edits) == 1 and rec.edits[0][3] == menu._kb_main()


def test_close_edits_the_message_to_closed():
    menu, rec = _menu()
    assert menu.handle_callback(OWNER, 7, "adm:close", "cb") is True
    assert rec.edits[-1][:3] == (OWNER, 7, "Меню закрыто.")


def test_unknown_action_is_consumed_without_a_screen(caplog):
    menu, rec = _menu()
    with caplog.at_level(logging.WARNING, logger="tg-admin"):
        assert menu.handle_callback(OWNER, 1, "adm:bogus", "cb") is True
    assert rec.edits == []
    assert any("unknown admin action" in r.getMessage() for r in caplog.records)


def test_users_screen_marks_an_empty_env_list():
    menu, rec = _menu(_auth(env=()))
    menu._show_users(OWNER, 1)              # the gate needs an env owner; the screen itself is the target
    assert "(пусто)" in rec.edits[-1][2]


def test_users_screen_marks_no_dynamic_guests():
    menu, rec = _menu(_auth(env=(OWNER,)))
    assert menu.handle_callback(OWNER, 1, "adm:users", "cb") is True
    assert "(никого)" in rec.edits[-1][2]
    assert f"<code>{OWNER}</code>" in rec.edits[-1][2]


def test_revoking_an_unknown_id_says_not_found():
    auth = _auth(env=(OWNER,), dynamic=(GUEST,))
    menu, rec = _menu(auth)
    assert menu.handle_callback(OWNER, 1, "adm:do:777", "cb") is True
    assert "<code>777</code>" in rec.edits[-1][2] and "не найден" in rec.edits[-1][2]
    assert auth.revoked == [777] and GUEST in auth.list_dynamic()


def test_names_are_shown_next_to_ids_escaped():
    menu, rec = _menu(_auth(env=(OWNER,), dynamic=(GUEST,)),
                      resolve_name=lambda cid: "Ann <x>" if cid == GUEST else "")
    assert menu.handle_callback(OWNER, 1, "adm:users", "cb") is True
    text = rec.edits[-1][2]
    assert f"<code>{GUEST}</code> — Ann &lt;x&gt;" in text
    assert f"<code>{OWNER}</code>\n" in text or text.endswith(f"<code>{OWNER}</code>") or f"<code>{OWNER}</code>" in text


# ============================================================================
# tg_util.truncate with a limit smaller than the suffix
# ============================================================================

def test_truncate_limit_below_the_suffix_is_a_hard_cut():
    assert truncate("abcdefgh", 3, suffix="......") == "abc"
    assert truncate("abcdefgh", 0, suffix="..") == ""


# ============================================================================
# TgClient.resolve_chat_name / edit_message edge branches
# ============================================================================

def test_resolve_chat_name_includes_the_last_name():
    _bot, client = _client(_Resp(payload={"ok": True, "result": {
        "first_name": "Ann", "last_name": "Lee", "username": "ann"}}))
    assert client.resolve_chat_name(5) == "Ann Lee @ann"


def test_edit_message_survives_a_response_whose_text_raises():
    bot, client = _client(_Resp(status=400, payload={"ok": False}, text=RuntimeError("no text")))
    assert client.edit_message(1, 2, "t") is None
    assert bot.log.records[-1][0] == "warning"
    assert "editMessageText HTTPError" in bot.log.records[-1][1]
    assert len(bot._SESSION.calls) == 1                     # no fallback send for an unknown 400


# ============================================================================
# TokenRegistry.clear
# ============================================================================

def test_clear_empties_the_registry():
    r = TokenRegistry(4)
    t = r.register("v")
    assert r.peek(t) == "v"
    r.clear()
    assert r.peek(t) is None and r.get(t) is None


# ============================================================================
# smaller error paths: thread hook, after_poll exit, marker delete, tmp cleanup
# ============================================================================

def test_thread_hook_ignores_keyboard_interrupt(tmp_path, _crash_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "crash.log")

    class _Args:
        exc_type = KeyboardInterrupt
        exc_value = KeyboardInterrupt()
        exc_traceback = None
        thread = threading.Thread(name="worker-9")
    threading.excepthook(_Args())
    assert log.records == []


def test_after_poll_system_exit_propagates(monkeypatch):
    calls = []

    def fetch(offset):
        calls.append(offset)
        if len(calls) >= 2:
            raise SystemExit(2)         # safety net: a swallowed hook must not spin forever
        return {"ok": True, "result": []}

    def after_poll():
        raise SystemExit(1)
    monkeypatch.setattr(polling.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit) as ei:
        run_long_poll(fetch, lambda u: None, log=_Log(), after_poll=after_poll)
    assert ei.value.code == 1 and len(calls) == 1


def test_restart_marker_survives_a_failed_delete(tmp_path, monkeypatch):
    mp = tmp_path / "restart.json"
    write_restart_marker(mp, 5)

    def locked(path):
        raise OSError("locked")
    monkeypatch.setattr(os, "remove", locked)
    assert consume_restart_marker(mp) == 5
    assert mp.exists()


def test_atomic_write_cleanup_failure_keeps_the_original_error(tmp_path, monkeypatch):
    target = tmp_path / "s.json"

    def bad_replace(src, dst):
        raise RuntimeError("replace failed")

    def bad_remove(path):
        raise OSError("remove failed")
    monkeypatch.setattr(os, "replace", bad_replace)
    monkeypatch.setattr(os, "remove", bad_remove)
    with pytest.raises(RuntimeError, match="replace failed"):
        atomic_write_json(str(target), {"a": 1})
