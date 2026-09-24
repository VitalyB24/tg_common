"""Tests for tg_common.jsonstore: the tolerant loader and the locked, lazily
cached, atomically saved JsonStore."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import jsonstore
from tg_common.jsonstore import JsonStore, load_json


class _Log:
    def __init__(self):
        self.calls = []

    def __getattr__(self, level):
        if level.startswith("_"):
            raise AttributeError(level)

        def f(msg, *a):
            self.calls.append((level, msg % a if a else msg))
        return f


# ---- load_json ----

def test_load_missing_gives_a_copy_of_default_silently(tmp_path):
    log = _Log()
    default = {"a": [1]}
    got = load_json(tmp_path / "nope.json", default, log=log)
    assert got == default and got is not default and got["a"] is not default["a"]
    assert log.calls == []


def test_load_reads_valid_json_and_tolerates_bom(tmp_path):
    p = tmp_path / "s.json"
    p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"k": "ж"}).encode("utf-8"))
    assert load_json(p, {}) == {"k": "ж"}


def test_load_corrupt_and_wrong_type_log_and_default(tmp_path):
    p = tmp_path / "s.json"
    p.write_text("{oops", encoding="utf-8")
    log = _Log()
    assert load_json(p, {}, log=log) == {}
    assert log.calls[-1][0] == "warning" and "not valid JSON" in log.calls[-1][1]
    p.write_text("[1, 2]", encoding="utf-8")
    assert load_json(p, {}, expect=dict, log=log) == {}
    assert "holds list, not dict" in log.calls[-1][1]
    p.write_text("null", encoding="utf-8")
    assert load_json(p, [], expect=list, log=log) == []
    assert load_json(p, {"x": 1}, expect=(dict, list), log=log, level="debug") == {"x": 1}
    assert log.calls[-1][0] == "debug"
    assert load_json(p, {}, expect=dict, log=log, level=None) == {}   # silent when asked


# ---- JsonStore ----

def test_store_loads_lazily_and_caches(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"n": 1}), encoding="utf-8")
    st = JsonStore(p, dict, expect=dict)
    obj = st.load()
    assert obj == {"n": 1}
    p.write_text(json.dumps({"n": 2}), encoding="utf-8")
    assert st.load() is obj                              # cached, not re-read
    st.reset()
    assert st.load() == {"n": 2}


def test_store_default_when_missing_is_fresh_per_store(tmp_path):
    a = JsonStore(tmp_path / "a.json", dict)
    b = JsonStore(tmp_path / "b.json", dict)
    a.load()["x"] = 1
    assert b.load() == {}


def test_store_save_is_atomic_and_updates_cache(tmp_path):
    p = tmp_path / "s.json"
    st = JsonStore(p, dict)
    assert st.save({"a": 1}) is True
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1}
    assert st.load() == {"a": 1}
    assert [f.name for f in tmp_path.iterdir()] == ["s.json"]   # no temp file left


def test_store_failed_save_keeps_cache_logs_or_raises(tmp_path, monkeypatch):
    p = tmp_path / "s.json"
    log = _Log()
    st = JsonStore(p, dict, log=log)
    st.save({"good": 1})

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(jsonstore, "atomic_write_json", boom)
    assert st.save({"bad": 1}) is False
    assert st.load() == {"good": 1}
    assert log.calls[-1] == ("exception", f"{p} save failed")
    strict = JsonStore(p, dict, log=log, raise_on_save_error=True, save_level="warning")
    with pytest.raises(OSError):
        strict.save({"bad": 2})
    assert log.calls[-1][0] == "warning"


def test_store_keeps_a_compact_ascii_format_when_asked(tmp_path):
    p = tmp_path / "s.json"
    JsonStore(p, dict, indent=None, ensure_ascii=True).save({"k": "ж", "n": [1, 2]})
    assert p.read_text(encoding="utf-8") == '{"k": "\\u0436", "n": [1, 2]}'
    JsonStore(p, dict).save({"k": "ж"})
    assert p.read_text(encoding="utf-8") == '{\n  "k": "ж"\n}'


def test_store_update_is_read_modify_write(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"n": 1}), encoding="utf-8")
    st = JsonStore(p, dict, expect=dict)
    assert st.update(lambda d: d.update(n=d["n"] + 1)) is True
    assert json.loads(p.read_text(encoding="utf-8")) == {"n": 2}
    assert st.update(lambda d: {"replaced": True}) is True   # a returned object replaces
    assert st.load() == {"replaced": True}
