"""Tests for tg_common.bot_runtime: crash logging hooks, the HTTP session
factory, environment loading, the rotating log setup and the bot's username."""
import logging
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import bot_runtime
from tg_common.bot_runtime import (install_crash_logging, load_bot_env, make_session,
                                   parse_chat_ids, resolve_bot_username, setup_logging,
                                   temp_log_path)


class _Log:
    def __init__(self):
        self.records = []

    def critical(self, msg, *a, **k):
        self.records.append(("critical", msg % a if a else msg, k.get("exc_info")))

    def debug(self, msg, *a, **k):
        self.records.append(("debug", msg, None))

    def info(self, msg, *a, **k):
        self.records.append(("info", msg % a if a else msg, None))

    def warning(self, msg, *a, **k):
        self.records.append(("warning", msg % a if a else msg, None))


# ---- environment ----------------------------------------------------------

def test_parse_chat_ids_skips_junk_and_blanks():
    assert parse_chat_ids(" 100000001, -1001234567890,,abc, 7 ") == {100000001, -1001234567890, 7}
    assert parse_chat_ids("") == set()


def test_load_bot_env_by_prefix():
    env = {"DEMO_TG_TOKEN": " 123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \n",
           "DEMO_TG_CHAT_ID": "100000001,100000002", "DEMO_TG_AUTH_CODE": " code "}
    e = load_bot_env("DEMO", environ=env)
    assert e.token == "123456789:ZZEaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert e.allowed_chat_ids == {100000001, 100000002}
    assert e.auth_code == "code"
    assert (e.token_var, e.chat_id_var, e.auth_code_var) == (
        "DEMO_TG_TOKEN", "DEMO_TG_CHAT_ID", "DEMO_TG_AUTH_CODE")


def test_load_bot_env_explicit_names_override_prefix():
    env = {"LEGACY_TOKEN": "t", "LEGACY_CHAT": "5", "DEMO_TG_AUTH_CODE": "c"}
    e = load_bot_env("DEMO", token_var="LEGACY_TOKEN", chat_id_var="LEGACY_CHAT", environ=env)
    assert e.token == "t" and e.allowed_chat_ids == {5} and e.auth_code == "c"
    assert e.token_var == "LEGACY_TOKEN" and e.auth_code_var == "DEMO_TG_AUTH_CODE"


def test_load_bot_env_missing_values_read_empty():
    e = load_bot_env("DEMO", environ={})
    assert e.token == "" and e.allowed_chat_ids == set() and e.auth_code == ""
    assert e.nobody_can_use()
    assert "DEMO_TG_CHAT_ID" in e.nobody_can_use_message()
    assert "DEMO_TG_AUTH_CODE" in e.nobody_can_use_message()


def test_load_bot_env_someone_can_use_with_code_only():
    e = load_bot_env("DEMO", environ={"DEMO_TG_AUTH_CODE": "x"})
    assert not e.nobody_can_use()


def test_load_bot_env_requires_prefix_or_all_names():
    with pytest.raises(ValueError):
        load_bot_env(token_var="A", environ={})


# ---- session --------------------------------------------------------------

def test_make_session_mounts_pooled_adapters():
    s = make_session(pool_connections=3, pool_maxsize=7)
    for scheme in ("https://api.telegram.org/x", "http://example.invalid/y"):
        adapter = s.get_adapter(scheme)
        assert adapter._pool_connections == 3
        assert adapter._pool_maxsize == 7


# ---- crash logging --------------------------------------------------------

@pytest.fixture
def _restore_hooks(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    import faulthandler
    was_enabled = faulthandler.is_enabled()
    yield
    if was_enabled:
        faulthandler.enable(file=sys.__stderr__)   # back to what pytest's plugin had on
    else:
        faulthandler.disable()
    for fh in bot_runtime._CRASH_FILES:
        try:
            fh.close()
        except Exception:
            pass
    bot_runtime._CRASH_FILES.clear()


def test_install_crash_logging_routes_unhandled_to_log(tmp_path, _restore_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "crash.log")
    assert (tmp_path / "crash.log").exists()
    try:
        raise ValueError("boom")
    except ValueError as e:
        sys.excepthook(type(e), e, e.__traceback__)
    assert log.records and log.records[-1][0] == "critical"
    assert "main-thread" in log.records[-1][1]


def test_install_crash_logging_ignores_keyboard_interrupt(tmp_path, _restore_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "crash.log")
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert log.records == []


def test_install_crash_logging_thread_hook_names_thread(tmp_path, _restore_hooks):
    log = _Log()
    install_crash_logging(log, tmp_path / "crash.log")

    class _Args:
        exc_type = RuntimeError
        exc_value = RuntimeError("t")
        exc_traceback = None
        thread = threading.Thread(name="worker-1")

    threading.excepthook(_Args())
    assert log.records[-1][0] == "critical"
    assert "worker-1" in log.records[-1][1]


# ---- logging setup --------------------------------------------------------

@pytest.fixture
def _root_handlers():
    root = logging.getLogger()
    saved = list(root.handlers)
    level = root.level
    yield root
    for h in list(root.handlers):
        if h not in saved:
            root.removeHandler(h)
            h.close()
    for h in saved:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)


def test_setup_logging_replace_leaves_single_rotating_handler(tmp_path, _root_handlers):
    made = []

    def mk():
        f = logging.Formatter("%(message)s")
        made.append(f)
        return f

    h = setup_logging(tmp_path / "bot.log", make_formatter=mk, max_bytes=123,
                      backup_count=2, replace_root_handlers=True)
    root = logging.getLogger()
    assert root.handlers == [h]
    assert isinstance(h, logging.handlers.RotatingFileHandler)
    assert h.maxBytes == 123 and h.backupCount == 2
    assert h.formatter is made[0]
    assert os.path.basename(h.baseFilename) == "bot.log"


def test_setup_logging_keeps_existing_handlers_and_reformats_them(tmp_path, _root_handlers):
    root = logging.getLogger()
    extra = logging.StreamHandler()
    root.addHandler(extra)
    h = setup_logging(tmp_path / "bot.log",
                      make_formatter=lambda: logging.Formatter("X %(message)s"))
    assert extra in root.handlers
    assert extra.formatter is not None and extra.formatter._fmt == "X %(message)s"
    assert h.formatter._fmt == "X %(message)s"


def test_setup_logging_pytest_stem_moves_file_to_tempdir(tmp_path, _root_handlers):
    h = setup_logging(tmp_path / "bot.log",
                      make_formatter=lambda: logging.Formatter("%(message)s"),
                      replace_root_handlers=True, pytest_stem="demo-bot")
    assert h.baseFilename == str(temp_log_path("demo-bot"))
    assert "demo-bot-tests-" in h.baseFilename
    assert not (tmp_path / "bot.log").exists()


def test_temp_log_path_is_per_process():
    p = temp_log_path("stem")
    assert p.name == f"stem-tests-{os.getpid()}.log"


# ---- the bot's username -----------------------------------------------------

def _tg_returning(reply):
    def tg(method, **kw):
        assert method == "getMe" and not kw
        return reply
    return tg


def test_resolve_bot_username_takes_get_me_and_logs_it():
    log = _Log()
    tg = _tg_returning({"ok": True, "result": {"id": 1, "username": " sample_bot "}})
    assert resolve_bot_username(tg, log, fallback="env_name") == "sample_bot"
    assert log.records == [("info", "bot username: @sample_bot", None)]


def test_resolve_bot_username_falls_back_when_get_me_has_no_username():
    log = _Log()
    assert resolve_bot_username(_tg_returning({"ok": True, "result": {}}), log, fallback="fb") == "fb"
    assert resolve_bot_username(_tg_returning({"ok": False, "error_code": 401}), log) == ""
    assert resolve_bot_username(_tg_returning(None), log, fallback="fb") == "fb"
    line = "getMe returned no username, using fallback BOT_USERNAME=%r"
    assert log.records == [("warning", line % "fb", None), ("warning", line % "", None),
                           ("warning", line % "fb", None)]


def test_resolve_bot_username_falls_back_on_an_error_logged_through_redact():
    def tg(method, **kw):
        raise OSError("down https://api.telegram.org/bot1:SECRET/getMe")

    log = _Log()
    assert resolve_bot_username(tg, log, fallback="fb", redact=lambda e: "<redacted>") == "fb"
    assert log.records == [("warning", "getMe failed (<redacted>), using fallback BOT_USERNAME='fb'", None)]
    log = _Log()
    assert resolve_bot_username(tg, log) == ""          # redact=str by default
    assert log.records == [("warning", "getMe failed (down https://api.telegram.org/bot1:SECRET/getMe), "
                                       "using fallback BOT_USERNAME=''", None)]
