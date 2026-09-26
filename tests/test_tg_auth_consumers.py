"""Tests for tg_auth.TgAuth that the consumers used to carry in their own
suites: the public surface (authorization, /auth, persistence, revoke,
notifications, admin commands) and the brute-force backoff with its
escalation, cap, pruning and atomic store write. Merged here so the shared
class is tested once, next to its code."""
from __future__ import annotations

import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tg_common.tg_auth as tg_auth
from tg_common.tg_auth import AUTH_BLOCK_MAX_SECONDS, MAX_AUTH_ATTEMPTS, TgAuth


@pytest.fixture
def store(tmp_path):
    return tmp_path / "auth.json"


@pytest.fixture
def auth(store):
    return TgAuth(env_whitelist={111}, auth_code="SECRET42", store_path=store)


def _mk(tmp_path) -> TgAuth:
    return TgAuth(env_whitelist=set(), auth_code="SECRET", store_path=tmp_path / "auth.json")


def _block_once(a: TgAuth, chat_id: int, base_now: float) -> float:
    """Drive MAX_AUTH_ATTEMPTS wrong codes -> one block. Returns the block
    duration (blocked_until - now) that was applied."""
    for _ in range(MAX_AUTH_ATTEMPTS):
        a.try_auth(chat_id, "/auth WRONG", now=base_now)
    return a._blocked_until[chat_id] - base_now


# ----- is_authorized / is_env / list_dynamic -----

def test_env_whitelist_member_authorized(auth):
    assert auth.is_authorized(111)
    assert auth.is_env(111)


def test_non_member_not_authorized(auth):
    assert not auth.is_authorized(999)
    assert not auth.is_env(999)


def test_list_dynamic_empty_initially(auth):
    assert auth.list_dynamic() == []


# ----- try_auth (correct/wrong/missing code) -----

def test_try_auth_success(auth):
    reply = auth.try_auth(999, "/auth SECRET42")
    assert reply == "✅ Доступ выдан."
    assert auth.is_authorized(999)


def test_try_auth_persists_to_disk(auth, store):
    auth.try_auth(999, "/auth SECRET42")
    data = json.loads(store.read_text(encoding="utf-8"))
    assert 999 in data["chat_ids"]


def test_try_auth_wrong_code_silent(auth):
    assert auth.try_auth(999, "/auth WRONG") is None
    assert not auth.is_authorized(999)


def test_try_auth_no_code_silent(auth):
    assert auth.try_auth(999, "/auth") is None


def test_try_auth_no_slash_auth_silent(auth):
    assert auth.try_auth(999, "hello there") is None


def test_try_auth_empty_text_silent(auth):
    assert auth.try_auth(999, "") is None


def test_try_auth_disabled_when_no_code(store):
    a = TgAuth(env_whitelist=set(), auth_code="", store_path=store)
    assert a.try_auth(999, "/auth ANYTHING") is None   # feature off: silent


def test_correct_code_clears_attempts(tmp_path):
    a = _mk(tmp_path)
    a.try_auth(123, "/auth WRONG")
    a.try_auth(123, "/auth SECRET")
    assert a.is_authorized(123)
    assert 123 not in a._attempts


# ----- brute-force protection -----

def test_auth_bruteforce_blocks_after_max_attempts(auth):
    for _ in range(MAX_AUTH_ATTEMPTS):
        auth.try_auth(999, "/auth WRONG")
    assert auth.try_auth(999, "/auth SECRET42") is None   # still in the block window
    assert not auth.is_authorized(999)


def test_auth_block_clears_on_success_before_max(auth):
    auth.try_auth(999, "/auth WRONG")
    auth.try_auth(999, "/auth WRONG")
    assert auth.try_auth(999, "/auth SECRET42") == "✅ Доступ выдан."
    assert auth.is_authorized(999)


def test_second_block_longer_than_first(tmp_path):
    """A flat block would let an attacker wait it out and start over; the block
    duration grows with the number of prior blocks."""
    a = _mk(tmp_path)
    t = 1_000_000.0
    first = _block_once(a, 5, t)
    second = _block_once(a, 5, t + first + 1)
    assert second > first


def test_backoff_is_capped(tmp_path):
    a = _mk(tmp_path)
    t = 1_000_000.0
    durations = []
    for _ in range(12):
        d = _block_once(a, 7, t)
        durations.append(d)
        t += d + 1
    assert max(durations) <= AUTH_BLOCK_MAX_SECONDS
    assert durations[-1] > durations[0]


def test_block_silences_during_window(tmp_path):
    a = _mk(tmp_path)
    t = 1_000_000.0
    _block_once(a, 9, t)
    assert a.try_auth(9, "/auth SECRET", now=t + 1) is None   # even the correct code
    assert not a.is_authorized(9)


def test_correct_code_after_block_expires_still_works(tmp_path):
    a = _mk(tmp_path)
    t = 1_000_000.0
    dur = _block_once(a, 11, t)
    reply = a.try_auth(11, "/auth SECRET", now=t + dur + 1)
    assert reply is not None and "Доступ выдан" in reply
    assert a.is_authorized(11)


def test_prune_drops_expired_block_entries(tmp_path):
    """Expired block windows must not accumulate forever under a wide attack: a
    later try_auth prunes the bookkeeping of chats whose block has lapsed."""
    a = _mk(tmp_path)
    t = 1_000_000.0
    first = _block_once(a, 5, t)
    assert 5 in a._blocked_until
    a.try_auth(6, "/auth WRONG", now=t + first + 1)   # a different chat, past chat 5's window
    assert 5 not in a._blocked_until
    # chat 5's attempt history is dropped at block time already (try_auth); the prune
    # of an expired, incomplete history is pinned in tests/test_coverage_holes.py


def test_prune_preserves_escalation_memory(tmp_path):
    """Pruning the expired block must NOT forget the block count, or the next
    offence would reset to the base window instead of escalating."""
    a = _mk(tmp_path)
    t = 1_000_000.0
    first = _block_once(a, 8, t)
    a.try_auth(99, "/auth WRONG", now=t + first + 1)   # triggers the prune
    assert a._block_count.get(8, 0) >= 1
    second = _block_once(a, 8, t + first + 2)
    assert second > first


# ----- persistence (load/save) -----

def test_load_existing_store(tmp_path):
    f = tmp_path / "auth.json"
    f.write_text(json.dumps({"chat_ids": [111, 222]}), encoding="utf-8")
    a = TgAuth(env_whitelist=set(), auth_code="X", store_path=f)
    assert a.is_authorized(111)
    assert a.is_authorized(222)


def test_load_missing_store_empty(tmp_path):
    a = TgAuth(env_whitelist=set(), auth_code="X", store_path=tmp_path / "nope.json")
    assert a.list_dynamic() == []


def test_load_corrupt_store_tolerated(tmp_path):
    f = tmp_path / "auth.json"
    f.write_text("{not json", encoding="utf-8")
    a = TgAuth(env_whitelist=set(), auth_code="X", store_path=f)
    assert a.list_dynamic() == []


def test_save_is_atomic_no_tmp_leftover(tmp_path):
    """A successful /auth persists the grant via a temp-then-rename, leaving no
    .tmp sibling behind and a valid JSON store a fresh instance reads back."""
    a = _mk(tmp_path)
    a.try_auth(321, "/auth SECRET")
    store = tmp_path / "auth.json"
    assert store.exists()
    assert json.loads(store.read_text(encoding="utf-8"))["chat_ids"] == [321]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["auth.json"]   # no temp sibling of any name
    assert TgAuth(set(), "SECRET", store).is_authorized(321)


# ----- revoke / all_chats -----

def test_revoke_dynamic_chat(auth):
    auth.try_auth(999, "/auth SECRET42")
    assert auth.revoke(999) is True
    assert not auth.is_authorized(999)


def test_revoke_unknown_returns_false(auth):
    assert auth.revoke(7777) is False


def test_revoke_env_user_returns_false(auth):
    assert auth.revoke(111) is False
    assert auth.is_authorized(111)


def test_all_chats_combines_env_and_dynamic(auth):
    auth.try_auth(222, "/auth SECRET42")
    auth.try_auth(333, "/auth SECRET42")
    assert auth.all_chats() == [111, 222, 333]


def test_all_chats_deduplicates(tmp_path):
    f = tmp_path / "auth.json"
    f.write_text(json.dumps({"chat_ids": [111]}), encoding="utf-8")
    a = TgAuth(env_whitelist={111}, auth_code="X", store_path=f)
    assert a.all_chats() == [111]


# ----- notify_all / notify_all_throttled -----

def test_notify_all_sends_to_every_authorized(auth):
    auth.try_auth(222, "/auth SECRET42")
    sent = []
    auth.notify_all(lambda cid, text: sent.append((cid, text)), "hi")
    assert sorted(sent) == [(111, "hi"), (222, "hi")]


def test_notify_all_continues_on_per_chat_error(auth):
    auth.try_auth(222, "/auth SECRET42")

    def send(cid, text):
        if cid == 222:
            raise RuntimeError("boom")
    assert auth.notify_all(send, "hi") == 1   # partial delivery, no raise


def test_notify_all_passes_per_chat_markup_when_func_given(auth):
    auth.try_auth(222, "/auth SECRET42")
    sent = []
    auth.notify_all(lambda cid, text, rm: sent.append((cid, rm)), "hi",
                    markup_func=lambda cid: {"kb": cid})
    assert sorted(sent) == [(111, {"kb": 111}), (222, {"kb": 222})]


def test_notify_all_skips_markup_arg_when_func_returns_none(auth):
    sent = []
    auth.notify_all(lambda cid, text: sent.append((cid, text)), "hi",
                    markup_func=lambda cid: None)
    assert sent == [(111, "hi")]


def test_notify_all_throttled_threads_markup_func(auth, tmp_path):
    sent = []
    auth.notify_all_throttled(lambda cid, text, rm: sent.append((cid, rm)), "boot",
                              marker_path=tmp_path / "marker", min_interval_seconds=60,
                              markup_func=lambda cid: {"k": 1})
    assert sent == [(111, {"k": 1})]


def test_notify_all_throttled_first_call_sends(auth, tmp_path):
    sent = []
    res = auth.notify_all_throttled(lambda cid, t: sent.append(cid), "boot",
                                    marker_path=tmp_path / "marker", min_interval_seconds=60)
    assert res is True
    assert sent == [111]


def test_notify_all_throttled_skips_within_window(auth, tmp_path):
    marker = tmp_path / "marker"
    marker.write_text(f"{time.time():.0f}", encoding="utf-8")
    sent = []
    res = auth.notify_all_throttled(lambda cid, t: sent.append(cid), "boot",
                                    marker_path=marker, min_interval_seconds=60)
    assert res is False
    assert sent == []


def test_notify_all_throttled_runs_after_interval(auth, tmp_path):
    marker = tmp_path / "marker"
    marker.write_text(f"{time.time() - 7200:.0f}", encoding="utf-8")
    sent = []
    res = auth.notify_all_throttled(lambda cid, t: sent.append(cid), "boot",
                                    marker_path=marker, min_interval_seconds=1800)
    assert res is True
    assert sent == [111]


# ----- handle_admin_cmd -----

def test_whoami_for_env_chat(auth):
    reply = auth.handle_admin_cmd(111, "/whoami")
    assert "111" in reply
    assert "ENV-whitelist" in reply


def test_whoami_for_dynamic_chat(auth):
    auth.try_auth(999, "/auth SECRET42")
    assert "/auth" in auth.handle_admin_cmd(999, "/whoami")


def test_revoke_command_lists_dynamic(auth):
    auth.try_auth(222, "/auth SECRET42")
    auth.try_auth(333, "/auth SECRET42")
    reply = auth.handle_admin_cmd(111, "/revoke")
    assert "222" in reply and "333" in reply


def test_revoke_command_empty_list(auth):
    assert "пуст" in auth.handle_admin_cmd(111, "/revoke").lower()


def test_revoke_command_invalid_id(auth):
    assert "Неверный" in auth.handle_admin_cmd(111, "/revoke notanint")


def test_revoke_command_env_chat_refused(auth):
    assert "ENV-whitelist" in auth.handle_admin_cmd(111, "/revoke 111")


def test_revoke_command_unknown_id(auth):
    assert "не найден" in auth.handle_admin_cmd(111, "/revoke 8888")


def test_revoke_command_succeeds(auth):
    auth.try_auth(222, "/auth SECRET42")
    reply = auth.handle_admin_cmd(111, "/revoke 222")
    assert "Отозван" in reply
    assert not auth.is_authorized(222)


def test_revoke_command_non_admin_refused(auth):
    auth.try_auth(999, "/auth SECRET42")
    assert "только владельцу" in auth.handle_admin_cmd(999, "/revoke 222")


def test_handle_admin_cmd_unknown_returns_none(auth):
    assert auth.handle_admin_cmd(111, "/random") is None
    assert auth.handle_admin_cmd(111, "") is None


def test_module_constants_exposed():
    assert tg_auth.MAX_AUTH_ATTEMPTS >= 1
    assert tg_auth.AUTH_BLOCK_MAX_SECONDS > tg_auth.AUTH_BLOCK_SECONDS
