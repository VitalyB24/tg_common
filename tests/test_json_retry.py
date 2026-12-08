"""Tests for the retry of a transient Windows refusal in the shared file code.

On Windows another process (an antivirus scan, the search indexer, a backup
agent) may hold a file for a few milliseconds, and replacing or reading it then
fails with PermissionError. `tg_util.atomic_write_text` / `atomic_write_json`
retry the `os.replace`, `jsonstore.load_json` and the grant store of
`tg_auth.TgAuth` retry the read: the first attempt and up to five more after
pauses of 20, 40, 80, 160 and 320 ms - on Windows only and for PermissionError
only; after the last attempt the write raises and the read falls back - to the
default, to an empty set of grants - with a warning, as before.

The refusals are scripted through monkeypatch and the pauses are recorded, not
slept, so nothing here depends on timing or on the platform the suite runs on."""
import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import jsonstore, tg_util
from tg_common.jsonstore import JsonStore, load_json
from tg_common.tg_auth import TgAuth
from tg_common.tg_util import atomic_write_json

PAUSES = [0.02, 0.04, 0.08, 0.16, 0.32]
ATTEMPTS = len(PAUSES) + 1


def _held(path) -> PermissionError:
    """What Windows raises while another process holds the file."""
    return PermissionError(13, "The process cannot access the file because it is being used "
                               "by another process", str(path))


class _Log:
    def __init__(self):
        self.records = []

    def __getattr__(self, level):
        if level in ("debug", "info", "warning", "error", "exception"):
            return lambda msg, *a, **k: self.records.append((level, (msg % a) if a else msg))
        raise AttributeError(level)


@pytest.fixture
def sleeps(monkeypatch):
    """The pauses the code takes, recorded instead of slept."""
    taken: list[float] = []
    monkeypatch.setattr(tg_util.time, "sleep", taken.append)
    return taken


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(tg_util, "_WINDOWS", True)


@pytest.fixture
def not_windows(monkeypatch):
    monkeypatch.setattr(tg_util, "_WINDOWS", False)


def _refuse_replace(monkeypatch, target, times, error=None) -> list:
    """os.replace onto `target` fails `times` times, then works; returns the list of attempts."""
    real = os.replace
    attempts: list = []

    def replace(src, dst, *a, **kw):
        if os.path.abspath(dst) == os.path.abspath(target):
            attempts.append(src)
            if len(attempts) <= times:
                raise error if error is not None else _held(dst)
        return real(src, dst, *a, **kw)

    monkeypatch.setattr(tg_util.os, "replace", replace)
    return attempts


def _refuse_read(monkeypatch, target, times, error=None) -> list:
    """Reading `target` as text fails `times` times, then works; returns the list of attempts."""
    real = Path.read_text
    attempts: list = []

    def read_text(self, *a, **kw):
        if os.path.abspath(self) == os.path.abspath(target):
            attempts.append(1)
            if len(attempts) <= times:
                raise error if error is not None else _held(self)
        return real(self, *a, **kw)

    monkeypatch.setattr(jsonstore.Path, "read_text", read_text)
    return attempts


def _leftovers(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if ".tmp." in p.name)


# ---- the platform switch ------------------------------------------------------------

def test_the_retry_is_on_for_windows_and_off_elsewhere():
    assert tg_util._WINDOWS is (os.name == "nt")


# ---- the write ------------------------------------------------------------------------

def test_write_without_a_refusal_takes_one_attempt_and_no_pause(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "state.json"
    attempts = _refuse_replace(monkeypatch, target, 0)
    atomic_write_json(str(target), {"a": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    assert len(attempts) == 1 and sleeps == [] and _leftovers(tmp_path) == []


@pytest.mark.parametrize("refusals", [1, 2, 3, 4, 5])
def test_write_gets_through_once_the_file_is_let_go(tmp_path, monkeypatch, sleeps, windows, refusals):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    attempts = _refuse_replace(monkeypatch, target, refusals)
    atomic_write_json(str(target), {"new": refusals})
    assert json.loads(target.read_text(encoding="utf-8")) == {"new": refusals}
    assert len(attempts) == refusals + 1
    assert len(set(attempts)) == 1                      # the same temp file every time
    assert sleeps == PAUSES[:refusals]
    assert _leftovers(tmp_path) == []


def test_write_gives_up_after_the_last_pause_and_raises_as_before(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    attempts = _refuse_replace(monkeypatch, target, ATTEMPTS)
    with pytest.raises(PermissionError):
        atomic_write_json(str(target), {"new": 1})
    assert len(attempts) == ATTEMPTS and sleeps == PAUSES
    assert target.read_text(encoding="utf-8") == '{"old": true}'       # the old file is intact
    assert _leftovers(tmp_path) == []                                   # and the temp file is gone


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"),
                                   FileNotFoundError(2, "No such file or directory"),
                                   RuntimeError("not an OS error at all")])
def test_write_does_not_retry_another_error(tmp_path, monkeypatch, sleeps, windows, error):
    target = tmp_path / "state.json"
    attempts = _refuse_replace(monkeypatch, target, 1, error)
    with pytest.raises(type(error)):
        atomic_write_json(str(target), {"new": 1})
    assert len(attempts) == 1 and sleeps == []
    assert not target.exists() and _leftovers(tmp_path) == []


def test_write_does_not_retry_where_the_refusal_is_not_transient(tmp_path, monkeypatch, sleeps, not_windows):
    target = tmp_path / "state.json"
    attempts = _refuse_replace(monkeypatch, target, 1)
    with pytest.raises(PermissionError):
        atomic_write_json(str(target), {"new": 1})
    assert len(attempts) == 1 and sleeps == []
    assert not target.exists() and _leftovers(tmp_path) == []


def test_text_writer_retries_the_same_way(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "routes.ps1"
    attempts = _refuse_replace(monkeypatch, target, 2)
    tg_util.atomic_write_text(target, "route add 10.0.0.0\n")
    assert target.read_text(encoding="utf-8") == "route add 10.0.0.0\n"
    assert len(attempts) == 3 and sleeps == PAUSES[:2] and _leftovers(tmp_path) == []

    attempts = _refuse_replace(monkeypatch, target, ATTEMPTS)
    del sleeps[:]
    with pytest.raises(PermissionError):
        tg_util.atomic_write_text(target, "something else\n")
    assert sleeps == PAUSES and target.read_text(encoding="utf-8") == "route add 10.0.0.0\n"
    assert _leftovers(tmp_path) == []


# ---- atomic_write_text itself --------------------------------------------------------

def test_text_writer_writes_the_text_in_the_asked_encoding(tmp_path):
    target = tmp_path / "note.txt"
    tg_util.atomic_write_text(target, "привет")
    assert target.read_bytes() == "привет".encode("utf-8")
    tg_util.atomic_write_text(str(target), "привет", encoding="cp1251")
    assert target.read_bytes() == "привет".encode("cp1251")
    assert _leftovers(tmp_path) == []


def test_text_writer_translates_line_ends_as_open_does(tmp_path):
    target = tmp_path / "lines.txt"
    tg_util.atomic_write_text(target, "a\nb\n")                       # newline=None: the platform's
    assert target.read_bytes() == ("a" + os.linesep + "b" + os.linesep).encode("ascii")
    tg_util.atomic_write_text(target, "a\nb\n", newline="")           # as given
    assert target.read_bytes() == b"a\nb\n"
    tg_util.atomic_write_text(target, "a\nb\n", newline="\n")
    assert target.read_bytes() == b"a\nb\n"
    tg_util.atomic_write_text(target, "a\nb\n", newline="\r\n")
    assert target.read_bytes() == b"a\r\nb\r\n"


def test_text_writer_takes_a_bare_file_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tg_util.atomic_write_text("bare.txt", "x")
    assert (tmp_path / "bare.txt").read_text(encoding="utf-8") == "x"
    assert _leftovers(tmp_path) == []


def test_text_writer_that_cannot_encode_leaves_the_old_file_and_no_temp(tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("old", encoding="ascii")
    with pytest.raises(UnicodeEncodeError):
        tg_util.atomic_write_text(target, "привет", encoding="ascii")
    assert target.read_text(encoding="ascii") == "old" and _leftovers(tmp_path) == []


@pytest.mark.parametrize("obj", [{"a": 1, "b": ["x", "ы", None, 1.5]}, [], {}, "строка", 7,
                                 {"nested": {"deep": [1, {"k": "v\n"}]}}])
@pytest.mark.parametrize("knobs", [{}, {"indent": None}, {"ensure_ascii": True},
                                   {"indent": 4, "ensure_ascii": True}])
def test_json_writer_puts_the_same_bytes_on_disk_as_a_plain_json_dump(tmp_path, obj, knobs):
    """The store files must not change by a byte: the reference is the plain
    `json.dump` into a file opened in text mode, which is what the writer did
    before it was built on the text writer."""
    reference = tmp_path / "reference.json"
    with open(reference, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=knobs.get("ensure_ascii", False), indent=knobs.get("indent", 2))
    target = tmp_path / "state.json"
    atomic_write_json(str(target), obj, **knobs)
    assert target.read_bytes() == reference.read_bytes()


def test_json_writer_that_cannot_serialise_leaves_the_old_file_and_no_temp(tmp_path):
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")
    with pytest.raises(TypeError):
        atomic_write_json(str(target), {"when": object()})
    assert target.read_text(encoding="utf-8") == '{"old": true}' and _leftovers(tmp_path) == []


def test_json_writer_that_fails_in_the_middle_of_the_dump_leaves_the_old_file_and_no_temp(tmp_path, monkeypatch):
    """The JSON goes into the temp file through json.dump, looked up at call
    time: a consumer's suite simulates a crash mid-write by patching it."""
    target = tmp_path / "state.json"
    target.write_text('{"old": true}', encoding="utf-8")

    def torn_dump(obj, f, **kw):
        f.write('{"new": ')
        raise OSError("disk full during dump")

    monkeypatch.setattr(json, "dump", torn_dump)
    with pytest.raises(OSError, match="disk full during dump"):
        atomic_write_json(str(target), {"new": 1})
    assert target.read_text(encoding="utf-8") == '{"old": true}' and _leftovers(tmp_path) == []


# ---- the read -------------------------------------------------------------------------

def test_read_without_a_refusal_takes_one_attempt_and_no_pause(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "state.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    attempts = _refuse_read(monkeypatch, target, 0)
    log = _Log()
    assert load_json(target, {}, log=log) == {"a": 1}
    assert len(attempts) == 1 and sleeps == [] and log.records == []


@pytest.mark.parametrize("refusals", [1, 2, 3, 4, 5])
def test_read_gets_through_once_the_file_is_let_go(tmp_path, monkeypatch, sleeps, windows, refusals):
    target = tmp_path / "state.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    attempts = _refuse_read(monkeypatch, target, refusals)
    log = _Log()
    assert load_json(target, {"default": True}, log=log) == {"a": 1}
    assert len(attempts) == refusals + 1 and sleeps == PAUSES[:refusals]
    assert log.records == []                              # a refusal that passed is not worth a line


def test_read_gives_up_after_the_last_pause_and_falls_back_as_before(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "state.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    attempts = _refuse_read(monkeypatch, target, ATTEMPTS)
    log, default = _Log(), {"default": [1]}
    out = load_json(target, default, log=log)
    assert out == default and out is not default and out["default"] is not default["default"]
    assert len(attempts) == ATTEMPTS and sleeps == PAUSES
    assert [level for level, _ in log.records] == ["warning"] and "unreadable" in log.records[0][1]


@pytest.mark.parametrize("error", [OSError(5, "Input/output error"),
                                   UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_read_does_not_retry_another_error(tmp_path, monkeypatch, sleeps, windows, error):
    target = tmp_path / "state.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    attempts = _refuse_read(monkeypatch, target, 1, error)
    log = _Log()
    assert load_json(target, {"default": True}, log=log) == {"default": True}
    assert len(attempts) == 1 and sleeps == []
    assert [level for level, _ in log.records] == ["warning"]


def test_read_of_a_missing_file_is_the_silent_first_start_without_a_pause(tmp_path, sleeps, windows):
    log = _Log()
    assert load_json(tmp_path / "absent.json", {"default": True}, log=log) == {"default": True}
    assert sleeps == [] and log.records == []


def test_read_does_not_retry_where_the_refusal_is_not_transient(tmp_path, monkeypatch, sleeps, not_windows):
    target = tmp_path / "state.json"
    target.write_text('{"a": 1}', encoding="utf-8")
    attempts = _refuse_read(monkeypatch, target, 1)
    log = _Log()
    assert load_json(target, {"default": True}, log=log) == {"default": True}
    assert len(attempts) == 1 and sleeps == []
    assert [level for level, _ in log.records] == ["warning"]


# ---- the store on top of both -----------------------------------------------------------

def test_a_store_saves_and_loads_through_a_passing_refusal(tmp_path, monkeypatch, sleeps, windows):
    target = tmp_path / "prefs.json"
    store = JsonStore(target, dict, expect=dict, log=_Log())
    _refuse_replace(monkeypatch, target, 2)
    assert store.update(lambda d: d.update(model="opus")) is True
    assert sleeps == PAUSES[:2]

    del sleeps[:]
    _refuse_read(monkeypatch, target, 3)
    fresh = JsonStore(target, dict, expect=dict, log=_Log())
    assert fresh.load() == {"model": "opus"}
    assert sleeps == PAUSES[:3]


# ---- the grant store of TgAuth ----------------------------------------------------------

GRANTS = '{"chat_ids": [111, 222]}'


def _grant_store(tmp_path, text: str = GRANTS) -> Path:
    store = tmp_path / "authorized_chats.json"
    store.write_text(text, encoding="utf-8")
    return store


def _auth_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "tg-auth" and r.levelno >= logging.WARNING]


def test_grants_without_a_refusal_take_one_attempt_and_no_pause(tmp_path, monkeypatch, sleeps, windows, caplog):
    store = _grant_store(tmp_path)
    attempts = _refuse_read(monkeypatch, store, 0)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == [111, 222]
    assert len(attempts) == 1 and sleeps == [] and _auth_warnings(caplog) == []


@pytest.mark.parametrize("refusals", [1, 2, 3, 4, 5])
def test_grants_are_read_once_the_file_is_let_go(tmp_path, monkeypatch, sleeps, windows, caplog, refusals):
    store = _grant_store(tmp_path)
    attempts = _refuse_read(monkeypatch, store, refusals)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == [111, 222]
    assert len(attempts) == refusals + 1 and sleeps == PAUSES[:refusals]
    assert _auth_warnings(caplog) == []                   # a refusal that passed is not worth a line


def test_a_grant_after_a_start_through_a_passing_refusal_keeps_the_earlier_grants(tmp_path, monkeypatch,
                                                                                   sleeps, windows):
    """What the retry is for: a bot that read nothing at its start holds an
    empty set, and the next /auth saves the store without the earlier grants."""
    store = _grant_store(tmp_path)
    _refuse_read(monkeypatch, store, 2)
    auth = TgAuth(set(), "code", store)
    assert auth.try_auth(333, "/auth code") is not None
    assert json.loads(store.read_bytes()) == {"chat_ids": [111, 222, 333]}
    assert TgAuth(set(), "code", store).list_dynamic() == [111, 222, 333]


def test_grants_read_gives_up_after_the_last_pause_and_starts_empty_as_before(tmp_path, monkeypatch, sleeps,
                                                                              windows, caplog):
    store = _grant_store(tmp_path)
    attempts = _refuse_read(monkeypatch, store, ATTEMPTS)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == []
    assert len(attempts) == ATTEMPTS and sleeps == PAUSES
    warnings = _auth_warnings(caplog)
    assert len(warnings) == 1 and "auth-store load failed" in warnings[0]
    assert store.read_bytes() == GRANTS.encode("utf-8")   # the failed read leaves the file as it was


@pytest.mark.parametrize("error", [OSError(5, "Input/output error"),
                                   UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")])
def test_grants_read_does_not_retry_another_error(tmp_path, monkeypatch, sleeps, windows, caplog, error):
    store = _grant_store(tmp_path)
    attempts = _refuse_read(monkeypatch, store, 1, error)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == []
    assert len(attempts) == 1 and sleeps == []
    assert len(_auth_warnings(caplog)) == 1


def test_grants_that_are_not_json_are_read_once_without_a_pause(tmp_path, monkeypatch, sleeps, windows, caplog):
    store = _grant_store(tmp_path, '{"chat_ids": [111, ')
    attempts = _refuse_read(monkeypatch, store, 0)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == []
    assert len(attempts) == 1 and sleeps == []
    assert len(_auth_warnings(caplog)) == 1


def test_a_start_without_a_grant_store_is_silent_and_takes_no_pause(tmp_path, sleeps, windows, caplog):
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", tmp_path / "authorized_chats.json")
    assert auth.list_dynamic() == []
    assert sleeps == [] and _auth_warnings(caplog) == []


def test_grants_read_is_not_retried_where_the_refusal_is_not_transient(tmp_path, monkeypatch, sleeps,
                                                                       not_windows, caplog):
    store = _grant_store(tmp_path)
    attempts = _refuse_read(monkeypatch, store, 1)
    with caplog.at_level(logging.WARNING, logger="tg-auth"):
        auth = TgAuth(set(), "code", store)
    assert auth.list_dynamic() == []
    assert len(attempts) == 1 and sleeps == []
    assert len(_auth_warnings(caplog)) == 1
