"""The auth store after a start that could not read it.

A bot that read nothing at its start holds an empty granted set, while the file
on disk still carries the grants given before. The first save must not replace
that file with the set in memory: the store is read once more and merged before
the set is changed, and a store that still can not be read is moved aside next
to itself, never overwritten. A store with a BOM is read; `chat_ids` that is
not a list is reported like any other unreadable store.
"""
import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import tg_util
from tg_common.tg_auth import TgAuth

OWNER, G1, G2, NEW = 100000001, 100000002, 100000003, 100000009
CODE = "code-x"
GRANTS = json.dumps({"chat_ids": [G1, G2]})
STORE = "authorized_chats.json"
HELD = "The process cannot access the file because it is being used by another process"


@pytest.fixture
def no_pauses(monkeypatch):
    """The held-file retry runs on every platform and takes its pauses without sleeping."""
    monkeypatch.setattr(tg_util, "_WINDOWS", True)
    monkeypatch.setattr(tg_util.time, "sleep", lambda seconds: None)


def _store(tmp_path, text: str = GRANTS) -> Path:
    store = tmp_path / STORE
    store.write_text(text, encoding="utf-8")
    return store


def _on_disk(store) -> list:
    return json.loads(store.read_bytes())["chat_ids"]


def _names(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir())


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "tg-auth" and r.levelno >= logging.WARNING]


def _hold(monkeypatch, store, *, moves: bool = False) -> dict:
    """Another process holds `store`: reading it as text is refused while state["held"] is true;
    with `moves`, so is moving the file away (writing a new file over it stays possible)."""
    state = {"held": True, "refused": 0}
    real_read, real_replace = Path.read_text, os.replace

    def read_text(self, *args, **kwargs):
        if state["held"] and self == store:
            state["refused"] += 1
            raise PermissionError(13, HELD)
        return real_read(self, *args, **kwargs)

    def replace(src, dst, **kwargs):
        if state["held"] and Path(src) == store:
            raise PermissionError(13, HELD)
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    if moves:
        monkeypatch.setattr(os, "replace", replace)
    return state


# ---- reading: what counts as a readable store ---------------------------------

def test_store_with_a_bom_is_read(tmp_path, caplog):
    store = tmp_path / STORE
    store.write_bytes(b"\xef\xbb\xbf" + GRANTS.encode("utf-8"))
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth({OWNER}, CODE, store)
    assert auth.list_dynamic() == [G1, G2]
    assert _warnings(caplog) == []


@pytest.mark.parametrize("value", [{str(G1): True}, str(G1), None, G1],
                         ids=["object", "string", "null", "number"])
def test_chat_ids_that_is_not_a_list_is_reported(tmp_path, caplog, value):
    store = _store(tmp_path, json.dumps({"chat_ids": value}))
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth({OWNER}, CODE, store)
    assert auth.list_dynamic() == []
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "auth-store load failed" in warnings[0]


def test_number_too_large_for_a_chat_id_is_skipped_like_any_malformed_entry(tmp_path, caplog):
    store = _store(tmp_path, '{"chat_ids": [%d, 1e999, %d]}' % (G1, G2))
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth({OWNER}, CODE, store)
    assert auth.list_dynamic() == [G1, G2]
    assert any("skipping malformed chat_id" in w for w in _warnings(caplog))


# ---- the first save after a start that read nothing ---------------------------

def test_first_grant_after_a_start_that_read_nothing_keeps_the_earlier_grants(tmp_path, monkeypatch, no_pauses):
    store = _store(tmp_path)
    state = _hold(monkeypatch, store)
    auth = TgAuth({OWNER}, CODE, store)
    assert state["refused"] and auth.list_dynamic() == []      # the start read nothing
    state["held"] = False                                      # the holder let the file go
    assert auth.try_auth(NEW, f"/auth {CODE}") is not None
    assert _on_disk(store) == [G1, G2, NEW]
    assert auth.list_dynamic() == [G1, G2, NEW]
    assert _names(tmp_path) == [STORE]                         # read and merged: nothing to set aside
    assert TgAuth({OWNER}, CODE, store).list_dynamic() == [G1, G2, NEW]


def test_revoke_after_a_start_that_read_nothing_reaches_a_grant_on_disk(tmp_path, monkeypatch, no_pauses):
    store = _store(tmp_path)
    state = _hold(monkeypatch, store)
    auth = TgAuth({OWNER}, CODE, store)
    state["held"] = False
    assert auth.revoke(G1) is True
    assert _on_disk(store) == [G2]
    assert not auth.is_authorized(G1) and auth.is_authorized(G2)


def test_first_grant_over_a_corrupt_store_sets_the_old_bytes_aside(tmp_path, caplog):
    store = _store(tmp_path, "{not json")
    auth = TgAuth({OWNER}, CODE, store)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        assert auth.try_auth(NEW, f"/auth {CODE}") is not None
    assert _names(tmp_path) == [STORE, STORE + ".unread-1"]
    assert (tmp_path / (STORE + ".unread-1")).read_bytes() == b"{not json"
    assert _on_disk(store) == [NEW]
    assert any(STORE + ".unread-1" in w for w in _warnings(caplog))


def test_first_grant_over_a_store_without_a_list_sets_it_aside(tmp_path):
    text = json.dumps({"chat_ids": {str(G1): True}})
    store = _store(tmp_path, text)
    auth = TgAuth({OWNER}, CODE, store)
    assert auth.try_auth(NEW, f"/auth {CODE}") is not None
    assert _names(tmp_path) == [STORE, STORE + ".unread-1"]
    assert (tmp_path / (STORE + ".unread-1")).read_bytes() == text.encode("utf-8")
    assert _on_disk(store) == [NEW]


def test_second_set_aside_does_not_replace_the_first(tmp_path):
    store = _store(tmp_path, "{second")
    (tmp_path / (STORE + ".unread-1")).write_bytes(b"{first")
    auth = TgAuth({OWNER}, CODE, store)
    assert auth.try_auth(NEW, f"/auth {CODE}") is not None
    assert _names(tmp_path) == [STORE, STORE + ".unread-1", STORE + ".unread-2"]
    assert (tmp_path / (STORE + ".unread-1")).read_bytes() == b"{first"
    assert (tmp_path / (STORE + ".unread-2")).read_bytes() == b"{second"


def test_store_that_can_be_neither_read_nor_set_aside_is_not_replaced(tmp_path, monkeypatch, no_pauses, caplog):
    store = _store(tmp_path)
    state = _hold(monkeypatch, store, moves=True)
    auth = TgAuth({OWNER}, CODE, store)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        assert auth.try_auth(NEW, f"/auth {CODE}") is not None      # the grant itself is given
    assert store.read_bytes() == GRANTS.encode("utf-8")            # still the only copy of the earlier grants
    assert _names(tmp_path) == [STORE]
    assert any("auth-store save failed" in w for w in _warnings(caplog))
    state["held"] = False
    assert auth.revoke(NEW) is True                                 # the next save reads the store and merges
    assert _on_disk(store) == [G1, G2]


def test_revoke_is_not_undone_by_the_merge_of_the_store(tmp_path, monkeypatch, no_pauses):
    store = _store(tmp_path)
    state = _hold(monkeypatch, store, moves=True)
    auth = TgAuth({OWNER}, CODE, store)
    assert auth.try_auth(G1, f"/auth {CODE}") is not None          # a guest of the store asks again; nothing saved
    state["held"] = False
    assert auth.revoke(G1) is True                                  # the store is read before the set is changed
    assert not auth.is_authorized(G1)
    assert _on_disk(store) == [G2]


# ---- a start that read the store pays nothing ---------------------------------

def test_start_that_read_the_store_saves_without_reading_it_again(tmp_path, monkeypatch):
    store = _store(tmp_path)
    reads = []
    real_read = Path.read_text

    def read_text(self, *args, **kwargs):
        if self == store:
            reads.append(1)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    auth = TgAuth({OWNER}, CODE, store)
    assert auth.try_auth(NEW, f"/auth {CODE}") is not None
    assert auth.revoke(G1) is True
    assert len(reads) == 1
    assert _on_disk(store) == [G2, NEW]
    assert _names(tmp_path) == [STORE]
