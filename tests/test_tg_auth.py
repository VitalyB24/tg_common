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

from tg_common.tg_auth import TgAuth


def _auth(tmp_path, code="secret123"):
    return TgAuth(env_whitelist=set(), auth_code=code,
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
