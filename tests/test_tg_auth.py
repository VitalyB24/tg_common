"""Tests for tg_common.tg_auth.TgAuth.try_auth.

G1 (audit 2026-06-10 r2): hmac.compare_digest(str, str) raises TypeError on
non-ASCII input, so a stranger probing "/auth пароль" crashed out of try_auth
BEFORE attempt-accounting — no brute-force backoff pressure, and a Cyrillic
AUTH_CODE broke /auth entirely. The compare must run on bytes.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from pathlib import Path

from tg_common.tg_auth import AUTH_BLOCK_MAX_SECONDS, AUTH_BLOCK_SECONDS, TgAuth


def _auth(tmp_path, code="secret123"):
    return TgAuth(env_whitelist=set(), auth_code=code,
                  store_path=Path(tmp_path) / "auth.json")


def _auth_env(tmp_path, env, code="secret123"):
    return TgAuth(env_whitelist=set(env), auth_code=code,
                  store_path=Path(tmp_path) / "auth.json")


def test_non_ascii_input_returns_none_and_counts_attempt(tmp_path):
    a = _auth(tmp_path)
    # Old code: TypeError escaped here and the probe was never counted.
    assert a.try_auth(999, "/auth пароль") is None
    assert len(a._attempts.get(999, [])) == 1


def test_cyrillic_auth_code_grants_access(tmp_path):
    a = _auth(tmp_path, code="пароль")
    assert a.try_auth(999, "/auth пароль") is not None
    assert a.is_authorized(999)


def test_wrong_non_ascii_code_blocks_after_max_attempts(tmp_path):
    # The whole backoff ladder must see non-ASCII probes like any other miss.
    a = _auth(tmp_path)
    for _ in range(3):  # MAX_AUTH_ATTEMPTS
        assert a.try_auth(999, "/auth пароль") is None
    assert a._blocked_until.get(999, 0) > 0


def test_notify_all_throttled_ignores_future_marker(tmp_path):
    """Regression (audit r-06-30): a marker timestamp in the FUTURE (backward clock
    skew) must be treated as missing — otherwise notify is throttled forever until
    wall-clock catches up. The notify must fire and reset the marker to ~now."""
    import time
    a = _auth(tmp_path)
    marker = Path(tmp_path) / "notify.marker"
    marker.write_text(f"{time.time() + 100000:.0f}\n", encoding="utf-8")  # 100k s ahead
    result = a.notify_all_throttled(lambda cid, txt, **k: None, "hi",
                                    marker_path=marker, min_interval_seconds=1800)
    assert result is True                                  # future marker ignored, not throttled
    assert float(marker.read_text()) <= time.time() + 5   # marker reset to ~now


def test_save_roundtrip_via_atomic_writer(tmp_path):
    # G6 guard: grants persisted by _save must load back in a fresh instance.
    a = _auth(tmp_path, code="пароль")
    a.try_auth(999, "/auth пароль")
    b = _auth(tmp_path, code="пароль")
    assert b.is_authorized(999)


def test_load_skips_malformed_entry_keeps_rest(tmp_path):
    """X5 (fail-on-old): _load used to be all-or-nothing — one malformed entry
    (hand-edited null / "abc") blew the whole {int(x) ...} comprehension and the
    except returned an EMPTY set, silently revoking every dynamic /auth grant.
    Now the bad record is skipped with a warning and the valid ones survive."""
    store = Path(tmp_path) / "auth.json"
    store.write_text('{"chat_ids": [111, "abc", 222, null]}', encoding="utf-8")
    a = _auth(tmp_path)
    assert a.is_authorized(111), "valid grant lost to a sibling bad record"
    assert a.is_authorized(222)
    assert a.list_dynamic() == [111, 222]


def test_load_non_list_chat_ids_degrades_to_empty(tmp_path):
    # chat_ids that isn't a list at all → empty set, no crash.
    store = Path(tmp_path) / "auth.json"
    store.write_text('{"chat_ids": "garbage"}', encoding="utf-8")
    a = _auth(tmp_path)
    assert a.list_dynamic() == []


# ---- S1: from_id actor gate on /revoke (fails pre-fix: no such parameter) ----

def test_handle_admin_cmd_from_id_gates_revoke(tmp_path):
    """A group id in the ENV-whitelist must not give every member /revoke —
    with from_id given, the owner gate checks the actual sender."""
    a = TgAuth(env_whitelist={-100500}, auth_code="secret123",
               store_path=Path(tmp_path) / "auth.json")
    out = a.handle_admin_cmd(-100500, "/revoke 555", from_id=777)
    assert out is not None and "владельцу" in out


def test_handle_admin_cmd_from_id_owner_allowed(tmp_path):
    a = TgAuth(env_whitelist={-100500, 42}, auth_code="secret123",
               store_path=Path(tmp_path) / "auth.json")
    out = a.handle_admin_cmd(-100500, "/revoke", from_id=42)
    assert out is not None and "пуст" in out


# ---- T2: handle_admin_cmd characterization (/whoami + /revoke) ---------------

def test_whoami_env_source(tmp_path):
    a = _auth_env(tmp_path, {42})
    out = a.handle_admin_cmd(42, "/whoami")
    assert "<code>42</code>" in out and "ENV-whitelist" in out


def test_whoami_dynamic_source(tmp_path):
    a = _auth(tmp_path, code="пароль")
    a.try_auth(999, "/auth пароль")
    out = a.handle_admin_cmd(999, "/whoami")
    assert "/auth" in out and "отозвать" in out


def test_whoami_unknown_source(tmp_path):
    a = _auth(tmp_path)
    out = a.handle_admin_cmd(777, "/whoami")
    assert "неизвестно" in out


def test_revoke_non_owner_denied(tmp_path):
    a = _auth_env(tmp_path, {42})
    out = a.handle_admin_cmd(777, "/revoke 555")
    assert "⛔" in out and "владельцу" in out


def test_revoke_no_arg_empty_list(tmp_path):
    a = _auth_env(tmp_path, {42})
    assert "пуст" in a.handle_admin_cmd(42, "/revoke")


def test_revoke_no_arg_lists_guests(tmp_path):
    a = _auth_env(tmp_path, {42}, code="пароль")
    a.try_auth(999, "/auth пароль")
    out = a.handle_admin_cmd(42, "/revoke")
    assert "<code>999</code>" in out and "/revoke" in out


def test_revoke_bad_arg(tmp_path):
    a = _auth_env(tmp_path, {42})
    assert "Неверный" in a.handle_admin_cmd(42, "/revoke abc")


def test_revoke_env_id_refused(tmp_path):
    a = _auth_env(tmp_path, {42, 43})
    out = a.handle_admin_cmd(42, "/revoke 43")
    assert "ENV-whitelist" in out
    assert a.is_authorized(43)                 # still in


def test_revoke_guest_revokes_and_persists(tmp_path):
    a = _auth_env(tmp_path, {42}, code="пароль")
    a.try_auth(999, "/auth пароль")
    out = a.handle_admin_cmd(42, "/revoke 999")
    assert "✅ Отозван" in out
    assert a.list_dynamic() == []
    b = _auth_env(tmp_path, {42}, code="пароль")   # fresh instance rereads store
    assert not b.is_authorized(999)


def test_revoke_unknown_target(tmp_path):
    a = _auth_env(tmp_path, {42})
    assert "не найден" in a.handle_admin_cmd(42, "/revoke 12345")


def test_non_command_text_returns_none(tmp_path):
    a = _auth_env(tmp_path, {42})
    assert a.handle_admin_cmd(42, "hello /whoami") is None
    assert a.handle_admin_cmd(42, "") is None


# ---- T3: notify_all / notify_all_throttled ------------------------------------

def test_notify_all_throttled_fresh_marker_skips(tmp_path):
    import time
    a = _auth_env(tmp_path, {42})
    marker = Path(tmp_path) / "notify.marker"
    marker.write_text(f"{time.time() - 10:.0f}\n", encoding="utf-8")
    sent = []
    res = a.notify_all_throttled(lambda cid, txt: sent.append(cid), "hi",
                                 marker_path=marker, min_interval_seconds=1800)
    assert res is False and sent == []


def test_notify_all_throttled_missing_marker_sends_and_stamps(tmp_path):
    import time
    a = _auth_env(tmp_path, {42})
    marker = Path(tmp_path) / "notify.marker"
    sent = []
    before = time.time()
    res = a.notify_all_throttled(lambda cid, txt: sent.append(cid), "hi",
                                 marker_path=marker, min_interval_seconds=1800)
    assert res is True and sent == [42]
    stamped = float(marker.read_text(encoding="utf-8"))
    assert before - 2 <= stamped <= time.time() + 2   # marker reset to ~now


def test_notify_all_markup_dispatch_arity(tmp_path):
    a = _auth_env(tmp_path, {42})
    calls = []
    a.notify_all(lambda *args: calls.append(args), "hi")     # no markup_func
    a.notify_all(lambda *args: calls.append(args), "hi",
                 markup_func=lambda cid: {"kb": cid})
    assert calls[0] == (42, "hi")                            # exactly 2 args
    assert calls[1] == (42, "hi", {"kb": 42})                # 3 args with the dict


def test_notify_all_partial_failure_continues(tmp_path):
    a = _auth_env(tmp_path, {41, 42})
    got = []

    def send(cid, txt):
        if cid == 41:
            raise RuntimeError("dead chat")
        got.append(cid)

    assert a.notify_all(send, "hi") == 1
    assert got == [42]                                       # loop went on


# ---- M5/M6: brute-force block ladder (now-injected, deterministic) -----------

def test_block_escalation_doubles_and_caps(tmp_path):
    """M5: the SECOND block must last 2× the base (the first block alone can't
    tell `min(base·2^n, cap)` from a constant `base`)."""
    a = _auth(tmp_path)
    t0 = 1_000_000.0
    for i in range(3):
        assert a.try_auth(999, "/auth wrong", now=t0 + i) is None
    assert a._blocked_until[999] == t0 + 2 + AUTH_BLOCK_SECONDS
    t1 = a._blocked_until[999] + 1              # first block just expired
    for i in range(3):
        assert a.try_auth(999, "/auth wrong", now=t1 + i) is None
    assert a._blocked_until[999] == t1 + 2 + 2 * AUTH_BLOCK_SECONDS


def test_block_escalation_is_capped(tmp_path):
    a = _auth(tmp_path)
    t0 = 2_000_000.0
    a._block_count[999] = 10                    # 2**10 · base would blow the cap
    for i in range(3):
        assert a.try_auth(999, "/auth wrong", now=t0 + i) is None
    assert a._blocked_until[999] - (t0 + 2) == AUTH_BLOCK_MAX_SECONDS


def test_active_block_rejects_even_correct_code(tmp_path):
    """M6: while the block window is active the CORRECT code must still be
    refused (silently); right after expiry it must grant."""
    a = _auth(tmp_path)                         # code="secret123"
    t0 = 3_000_000.0
    for i in range(3):
        assert a.try_auth(999, "/auth wrong", now=t0 + i) is None
    bu = a._blocked_until[999]
    assert a.try_auth(999, "/auth secret123", now=bu - 1) is None
    assert not a.is_authorized(999)
    out = a.try_auth(999, "/auth secret123", now=bu + 1)
    assert out == "✅ Доступ выдан."
    assert a.is_authorized(999)
