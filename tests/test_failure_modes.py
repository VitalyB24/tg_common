# -*- coding: utf-8 -*-
"""Regression tests for failure modes that used to pass silently: a getUpdates
body with ok=false during the backlog drain, the exponential backoff on a very
long outage, an unwritable crash file, a log handler left open when the root
handlers are replaced, body-transfer failures of the HTTP client, the code page
of the self-restart launcher output, entity offsets measured in UTF-16 units,
``KVStore.get_flag`` under the empty-string missing policy, ``JsonStore.update``
when the save fails, ``tx`` under an autocommit connection, the token-registry
search bound and cap floor, a not-ok reply while pushing keyboards, and the
navigation-row style check on a single page.

Each test fails on the code before the change it guards and passes after it.
"""
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import time
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import jsonstore  # noqa: E402
from tg_common.bot_runtime import install_crash_logging, setup_logging  # noqa: E402
from tg_common.db import KVStore, tx  # noqa: E402
from tg_common.jsonstore import JsonStore  # noqa: E402
from tg_common.kb_refresh import refresh_reply_keyboards  # noqa: E402
from tg_common.polling import backoff_delay, drain_backlog  # noqa: E402
from tg_common.self_restart import trigger_self_restart  # noqa: E402
from tg_common.tg_client import TgClient  # noqa: E402
from tg_common.tg_files import upload  # noqa: E402
from tg_common.tg_paging import nav_row  # noqa: E402
from tg_common.token_registry import TokenRegistry  # noqa: E402

TOKEN = "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"   # the suite's synthetic token shape


class _Log:
    """Records (level, rendered message)."""

    def __init__(self):
        self.records = []

    def _add(self, level, msg, a):
        try:
            text = (msg % a) if a else msg
        except Exception:
            text = f"{msg} {a!r}"
        self.records.append((level, text))

    def debug(self, msg, *a, **k):
        self._add("debug", msg, a)

    def info(self, msg, *a, **k):
        self._add("info", msg, a)

    def warning(self, msg, *a, **k):
        self._add("warning", msg, a)

    def error(self, msg, *a, **k):
        self._add("error", msg, a)

    def exception(self, msg, *a, **k):
        self._add("exception", msg, a)

    def level(self, name):
        return [m for lvl, m in self.records if lvl == name]


# ---- polling.drain_backlog: a body with ok=false is a failed drain, not an empty backlog ----

def _not_ok_409():
    return {"ok": False, "error_code": 409,
            "description": "Conflict: terminated by other getUpdates request"}


def test_drain_backlog_reports_a_not_ok_body_as_a_failed_drain():
    log = _Log()
    offset, updates, ok = drain_backlog(_not_ok_409, log=log, attempts=1)
    assert (offset, updates) == (None, [])
    assert ok is False, "a {ok:false} body is a failed drain, not an empty backlog"
    assert log.level("warning"), "a failed drain must be visible in the log"


def test_drain_backlog_retries_a_not_ok_body_up_to_attempts():
    log = _Log()
    replies = iter([_not_ok_409(), {"ok": True, "result": [{"update_id": 41}]}])
    calls = []

    def fetch():
        calls.append(1)
        return next(replies)

    offset, updates, ok = drain_backlog(fetch, log=log, attempts=3, retry_sleep=0)
    assert len(calls) == 2, "the not-ok body must go through the attempts ladder"
    assert (offset, ok) == (42, True)


# ---- polling.backoff_delay: a float base stays capped for a very long outage ---------

def test_backoff_delay_with_a_float_base_stays_capped_for_a_very_long_outage():
    # 1100 consecutive failures at a 30 s cap = ~9 h of outage; `3.0 * 2 ** 1099`
    # is an int-to-float conversion that overflows today.
    assert backoff_delay(1100, base=3.0, cap=30.0) == 30.0


# ---- bot_runtime.install_crash_logging: an unwritable crash file is reported loudly ----

@pytest.fixture
def _crash_hooks(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    yield


def test_an_unwritable_crash_file_is_reported_at_warning_or_above(tmp_path, _crash_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "no-such-dir" / "crash.log")   # parent missing -> open() fails
    loud = log.level("warning") + log.level("error") + log.level("exception")
    assert any("faulthandler" in m for m in loud), log.records


# ---- bot_runtime.setup_logging: replaced handlers are closed, the file opens lazily ----

@pytest.fixture
def _root_logger_state():
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    yield root
    for h in list(root.handlers):
        if h not in saved:
            root.removeHandler(h)
            h.close()
    for h in saved:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)


def _fmt():
    return logging.Formatter("%(levelname)s %(message)s")


def test_replacing_the_root_handlers_closes_the_handler_being_replaced(tmp_path, _root_logger_state):
    h1 = setup_logging(tmp_path / "bot.log", make_formatter=_fmt, replace_root_handlers=True)
    h2 = setup_logging(tmp_path / "bot.log", make_formatter=_fmt, replace_root_handlers=True)
    try:
        assert h1 not in logging.getLogger().handlers
        assert h1.stream is None, "the replaced handler still holds bot.log open (no close())"
    finally:
        h2.close()


def test_the_default_path_on_a_configured_root_does_not_hold_the_file_open(tmp_path, _root_logger_state):
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.NullHandler())
    log_path = tmp_path / "bot.log"
    h = setup_logging(log_path, make_formatter=_fmt)          # basicConfig is a no-op here (by design)
    try:
        assert h not in root.handlers
        assert h.stream is None and not log_path.exists(), \
            "an orphan handler keeps bot.log open: the owner's rollover fails with WinError 32"
    finally:
        h.close()


# ---- tg_client / tg_files: a body-transfer failure is retried like a connection error ----

class _FlakySession:
    """post() raises `exc` on the first call, then answers 200 with an ok body."""

    def __init__(self, exc):
        self.exc, self.calls = exc, 0

    def post(self, url, **kw):
        self.calls += 1
        if self.calls == 1:
            raise self.exc
        return types.SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                     json=lambda: {"ok": True, "result": {"message_id": 1}})


def _client(session, retries=3):
    bot = types.SimpleNamespace(TG_TOKEN=TOKEN, _SESSION=session, _truncate=lambda t: t,
                                _redact=str, log=_Log())
    return bot, TgClient(lambda: bot, transient_retries=retries, retry_backoff=0)


@pytest.mark.parametrize("exc", [requests.exceptions.ChunkedEncodingError("cut mid-body"),
                                 requests.exceptions.ContentDecodingError("bad gzip")],
                         ids=["ChunkedEncodingError", "ContentDecodingError"])
def test_call_retries_a_body_transfer_failure_like_a_connection_error(exc):
    session = _FlakySession(exc)
    bot, client = _client(session)
    assert client.call("getMe")["ok"] is True      # currently raises on attempt 1 of a budget of 4
    assert session.calls == 2


def test_upload_retries_a_body_transfer_failure_like_a_connection_error():
    session = _FlakySession(requests.exceptions.ChunkedEncodingError("cut mid-body"))
    r = upload(session, TOKEN, "sendDocument", "document", ("a.txt", b"x", "text/plain"),
               chat_id=1, transient_retries=2, retry_backoff=0)
    assert r["ok"] is True
    assert session.calls == 2


# ---- self_restart.trigger_self_restart: the launcher output is decoded in the OEM code page ----

@pytest.mark.skipif(os.name != "nt", reason="the OEM/ANSI code-page split is a Windows thing")
def test_the_launcher_output_in_the_oem_code_page_reaches_the_warning(monkeypatch):
    real_run = subprocess.run
    # byte 0x98 is the Cyrillic capital SHA in the OEM page 866 (what powershell.exe
    # writes to a pipe) and is undefined in the ANSI page 1251 (what text=True uses).
    child = [sys.executable, "-c", "import sys; sys.stderr.buffer.write(bytes([0x98])); sys.exit(1)"]

    def run_child_with_the_same_kwargs(cmd, **kw):
        return real_run(child, **kw)

    monkeypatch.setattr(subprocess, "run", run_child_with_the_same_kwargs)
    log = _Log()
    res = trigger_self_restart(r"C:\x\r.ps1", "555", log=log)
    assert res is not None and res.returncode == 1
    warnings = log.level("warning")
    assert warnings and "Ш" in warnings[0], log.records


# ---- tg_client.send_message: entity offsets are measured in UTF-16 units when truncating ----

def test_an_entity_that_fits_the_truncated_text_in_utf16_units_is_kept():
    sent = []
    bot, client = _client(types.SimpleNamespace())
    bot.tg = lambda method, **payload: sent.append((method, payload)) or {"ok": True}
    bot._truncate = lambda t: t[:15]            # 10 emoji + "@name": 15 code points = 25 UTF-16 units
    text = "😀" * 10 + "@name" + " and a tail the cut removes"
    mention = {"type": "text_mention", "offset": 20, "length": 5, "user": {"id": 7}}   # UTF-16, as Telegram counts
    client.send_message(1, text, entities=[mention])
    assert sent[0][1]["entities"] == [mention], "the mention fits the cut text yet is dropped"


# ---- db.KVStore.get_flag: default is honoured under the missing="" policy ------------

def test_get_flag_honours_default_under_the_empty_string_missing_policy():
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
        kv = KVStore("settings", missing="")
        assert kv.get_flag(con, "absent", True) is True
    finally:
        con.close()


# ---- jsonstore.JsonStore.update: the cache keeps the last saved state when the save fails ----

def test_update_keeps_the_last_good_state_in_memory_when_the_save_fails(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text('{"n": 1}', encoding="utf-8")
    store = JsonStore(path)
    assert store.load() == {"n": 1}

    def failing_write(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(jsonstore, "atomic_write_json", failing_write)
    assert store.update(lambda d: d.__setitem__("n", 2)) is False
    assert store.load() == {"n": 1}, "the cache holds the unsaved mutation"
    assert json.loads(path.read_text(encoding="utf-8")) == {"n": 1}


# ---- db.tx: a raising block rolls back under an autocommit opener too ----------------

def test_tx_rolls_back_a_raising_block_under_an_autocommit_opener(tmp_path):
    path = str(tmp_path / "t.db")
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t(x INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(RuntimeError):
        with tx(lambda: sqlite3.connect(path, isolation_level=None)) as con:
            con.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError("boom")
    chk = sqlite3.connect(path)
    try:
        assert chk.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    finally:
        chk.close()


# ---- token_registry.TokenRegistry.register: bounded search, a cap below one keeps one token ----

def test_register_gives_up_when_the_token_factory_never_yields_a_fresh_token():
    release = threading.Event()

    def same_token_until_released():
        # Event.wait, not time.sleep: other tests patch time.sleep, and a loop
        # that outlives this test must not feed their recorders.
        release.wait(0.001)
        return "fresh" if release.is_set() else "same"

    reg = TokenRegistry(4, token_factory=same_token_until_released)
    reg.register("first")
    outcome = {}

    def second():
        try:
            reg.register("second")
            outcome["r"] = "returned"
        except Exception as e:
            outcome["r"] = type(e).__name__

    t = threading.Thread(target=second, daemon=True)
    t.start()
    # A healthy register() is back as soon as its attempts are spent - about a
    # second of the factory's waits on an idle machine, several times that on a
    # loaded runner. The wide allowance is paid in full only by a search that
    # really never ends.
    t.join(30.0)
    still_spinning = t.is_alive()
    release.set()            # let a runaway loop finish so it cannot leak into later tests
    t.join(5.0)
    assert not still_spinning, "register() spins forever under the lock (every later call would block)"
    assert outcome.get("r") == "RuntimeError"


def test_a_cap_of_zero_does_not_evict_the_token_just_registered():
    reg = TokenRegistry(4, cap_getter=lambda: 0)
    tok = reg.register("value")
    assert reg.peek(tok) == "value"        # currently None: the fresh token is evicted at once


# ---- kb_refresh: a not-ok reply from send is not a delivery --------------------------

def test_a_not_ok_reply_from_send_is_not_recorded_as_a_delivery(tmp_path):
    prints = tmp_path / "kb_fingerprints.json"
    blocked = {"ok": False, "error_code": 403, "description": "Forbidden: bot was blocked by the user"}
    log = _Log()
    pushed = refresh_reply_keyboards(chat_ids=[5],
                                     build=lambda cid: ({"keyboard": [[{"text": "A"}]]}, "menu"),
                                     send=lambda cid, text, kb: blocked,
                                     prints_path=prints, log=log)
    assert pushed == 0, "a {ok:false} body counted as a delivery"
    assert "5" not in json.loads(prints.read_text(encoding="utf-8"))


# ---- tg_paging.nav_row: the style is validated before the single-page exit -----------

def test_nav_row_refuses_an_unknown_style_even_on_a_single_page():
    with pytest.raises(ValueError):
        nav_row(0, 1, lambda p: f"pg:{p}", style="typo")     # currently returns None
