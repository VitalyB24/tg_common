"""Tests for tg_common.kb_refresh: the keyboard fingerprint, the fingerprint
file loader and the start-time re-dock (push only to chats whose keyboard
changed; failures neither recorded nor fatal; the file rewritten atomically)."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import kb_refresh
from tg_common.kb_refresh import kb_fingerprint, load_kb_prints, refresh_reply_keyboards


class _Log:
    def __init__(self):
        self.lines = []

    def _rec(self, level):
        def f(msg, *a, **k):
            self.lines.append((level, msg % a if a else msg))
        return f

    def __getattr__(self, name):
        if name in ("debug", "info", "warning", "error", "exception"):
            return self._rec(name)
        raise AttributeError(name)


KB_A = {"keyboard": [[{"text": "A"}], [{"text": "B"}]], "resize_keyboard": True}
KB_B = {"keyboard": [[{"text": "A"}], [{"text": "C"}]], "resize_keyboard": True}


def _harness(tmp_path, kb_by_chat, *, fail=None):
    sent = []
    log = _Log()
    path = tmp_path / "kb_fingerprints.json"

    def build(cid):
        return kb_by_chat[cid], "🔄 <i>Keyboard updated.</i>"

    def send(cid, text, kb):
        if fail == "raise":
            raise RuntimeError("boom")
        if fail == "none":
            return None
        sent.append((cid, text, kb))
        return {"ok": True}

    return sent, log, path, build, send


# ---- fingerprint ----

def test_fingerprint_stable_and_order_independent():
    a = {"keyboard": [[{"text": "x"}]], "resize_keyboard": True}
    b = {"resize_keyboard": True, "keyboard": [[{"text": "x"}]]}
    assert kb_fingerprint(a) == kb_fingerprint(b)
    assert len(kb_fingerprint(a)) == 32


def test_fingerprint_differs_on_content_change():
    assert kb_fingerprint(KB_A) != kb_fingerprint(KB_B)


# ---- loader ----

def test_load_missing_file_is_silent_empty(tmp_path):
    log = _Log()
    assert load_kb_prints(tmp_path / "nope.json", log=log) == {}
    assert log.lines == []


def test_load_garbage_and_non_object_warn_and_give_empty(tmp_path):
    p = tmp_path / "kb.json"
    p.write_text("{not json", encoding="utf-8")
    log = _Log()
    assert load_kb_prints(p, log=log) == {}
    assert log.lines and log.lines[0][0] == "warning"
    p.write_text("[1, 2]", encoding="utf-8")
    assert load_kb_prints(p, log=_Log()) == {}


def test_load_bom_file_is_unreadable_by_contract(tmp_path):
    # The deploy scripts write the file without a BOM for exactly this reason.
    p = tmp_path / "kb.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"5": "x"}).encode())
    assert load_kb_prints(p, log=_Log()) == {}


# ---- refresh ----

def test_first_run_pushes_dm_chats_and_skips_groups(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A, 6: KB_B, -100: KB_A})
    n = refresh_reply_keyboards(chat_ids=[5, 6, -100], build=build, send=send,
                                prints_path=path, log=log)
    assert n == 2
    assert [c for c, _, _ in sent] == [5, 6]
    assert sent[0][1] == "🔄 <i>Keyboard updated.</i>" and sent[0][2] == KB_A
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"5": kb_fingerprint(KB_A), "6": kb_fingerprint(KB_B)}
    assert ("info", "kb_refresh: pushed to 2 changed chats (rest unchanged)") in log.lines


def test_second_run_unchanged_is_silent(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A})
    refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    sent.clear()
    n = refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert n == 0 and sent == []


def test_push_again_after_keyboard_changes(tmp_path):
    kbs = {5: KB_A}
    sent, log, path, build, send = _harness(tmp_path, kbs)
    refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    kbs[5] = KB_B
    sent.clear()
    n = refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert n == 1 and sent[0][2] == KB_B


def test_failed_send_none_does_not_record_fingerprint(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A}, fail="none")
    n = refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert n == 0
    assert json.loads(path.read_text(encoding="utf-8")) == {}


def test_raising_send_is_logged_and_others_continue(tmp_path):
    log = _Log()
    path = tmp_path / "kb.json"
    sent = []

    def send(cid, text, kb):
        if cid == 5:
            raise RuntimeError("boom")
        sent.append(cid)
        return {"ok": True}

    n = refresh_reply_keyboards(chat_ids=[5, 6], build=lambda c: (KB_A, "t"), send=send,
                                prints_path=path, log=log)
    assert n == 1 and sent == [6]
    assert any(lvl == "exception" and "chat=5" in msg for lvl, msg in log.lines)
    assert json.loads(path.read_text(encoding="utf-8")) == {"6": kb_fingerprint(KB_A)}


def test_legacy_raw_json_value_counts_as_unchanged_and_is_normalised(tmp_path):
    # A file from before hashing stores the keyboard's JSON dump itself.
    raw = json.dumps(KB_A, ensure_ascii=False, sort_keys=True)
    path = tmp_path / "kb.json"
    path.write_text(json.dumps({"5": raw}), encoding="utf-8")
    sent, log, _, build, send = _harness(tmp_path, {5: KB_A})
    n = refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert n == 0 and sent == []
    assert json.loads(path.read_text(encoding="utf-8")) == {"5": kb_fingerprint(KB_A)}


def test_unreadable_file_pushes_to_everyone(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A, 6: KB_A})
    path.write_text("{truncated", encoding="utf-8")
    n = refresh_reply_keyboards(chat_ids=[5, 6], build=build, send=send, prints_path=path, log=log)
    assert n == 2


def test_write_failure_is_a_warning_not_a_crash(tmp_path, monkeypatch):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A})

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(kb_refresh, "atomic_write_json", boom)
    n = refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert n == 1
    assert ("warning", "kb_fingerprints write failed") in log.lines


def test_file_written_without_bom_and_no_temp_left(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A})
    refresh_reply_keyboards(chat_ids=[5], build=build, send=send, prints_path=path, log=log)
    assert not path.read_bytes().startswith(b"\xef\xbb\xbf")
    assert [p.name for p in tmp_path.iterdir()] == ["kb_fingerprints.json"]


def test_groups_included_when_asked(tmp_path):
    sent, log, path, build, send = _harness(tmp_path, {-100: KB_A})
    n = refresh_reply_keyboards(chat_ids=[-100], build=build, send=send, prints_path=path,
                                log=log, skip_groups=False)
    assert n == 1


@pytest.mark.parametrize("path_type", [str, lambda p: p])
def test_prints_path_accepts_str_and_path(tmp_path, path_type):
    sent, log, path, build, send = _harness(tmp_path, {5: KB_A})
    refresh_reply_keyboards(chat_ids=[5], build=build, send=send,
                            prints_path=path_type(path), log=log)
    assert path.exists()
