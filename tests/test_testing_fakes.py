"""Tests for the HTTP-edge doubles and the probe helpers in tg_common.testing:
FakeResponse / FakeSession / install_fake_session (what the transport
characterizations put in place of the bot's session), the update builders
cb_update / msg_update, and run_guard_probe / assert_guard_report (the child
pytest that proves the suite guards from outside)."""
import os
import sys
import types

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import (FAKE_TOKEN, FakeResponse, FakeSession, assert_guard_report,
                               cb_update, install_fake_session, msg_update, run_guard_probe)
from tg_common.tg_client import TgClient


# ---- FakeResponse ---------------------------------------------------------------

def test_fake_response_defaults_look_like_a_successful_send():
    r = FakeResponse()
    assert r.status_code == 200
    assert r.json() == {"ok": True, "result": {"message_id": 1}}
    assert r.text == "" and r.content == b"" and r.headers == {} and r.encoding == "utf-8"
    assert r.raise_for_status() is None


def test_fake_response_carries_status_payload_text_and_content():
    r = FakeResponse(400, {"ok": False, "description": "bad"}, "Bad Request")
    assert r.status_code == 400 and r.json() == {"ok": False, "description": "bad"}
    assert r.text == "Bad Request" and r.content == b"Bad Request"
    assert FakeResponse(content=b"\x89PNG").content == b"\x89PNG"


def test_fake_response_json_error_is_the_value_error_of_a_non_json_body():
    with pytest.raises(ValueError, match=r"^Expecting value: line 1 column 1 \(char 0\)$"):
        FakeResponse(502, text="<html>gateway</html>", json_error=True).json()


def test_fake_response_raises_an_exception_payload():
    boom = RuntimeError("no body")
    with pytest.raises(RuntimeError) as ei:
        FakeResponse(payload=boom).json()
    assert ei.value is boom


@pytest.mark.parametrize("status", [400, 404, 429, 500, 503])
def test_fake_response_raise_for_status_carries_the_reply(status):
    r = FakeResponse(status, {"ok": False}, "body")
    with pytest.raises(requests.HTTPError) as ei:
        r.raise_for_status()
    assert str(ei.value) == f"HTTP {status}"
    assert ei.value.response is r and ei.value.response.text == "body"


def test_fake_response_is_a_context_manager_that_does_not_swallow():
    r = FakeResponse()
    with r as inner:
        assert inner is r
    with pytest.raises(KeyError):
        with FakeResponse():
            raise KeyError("x")


# ---- FakeSession ----------------------------------------------------------------

def test_fake_session_records_calls_and_answers_in_order():
    first, second = FakeResponse(200, {"ok": True}), FakeResponse(200, {"ok": False})
    s = FakeSession(first)
    s.queue.append(second)
    assert s.post("https://api/x", json={"a": 1}, timeout=40) is first
    assert s.get("https://api/y", params={"p": 1}, timeout=9) is second
    assert s.posts == [{"url": "https://api/x", "json": {"a": 1}, "timeout": 40}]
    assert s.gets == [{"url": "https://api/y", "params": {"p": 1}, "timeout": 9}]
    assert s.queue == []


def test_fake_session_raises_a_queued_exception():
    s = FakeSession(requests.ConnectionError("down"), requests.Timeout("slow"))
    with pytest.raises(requests.ConnectionError):
        s.post("https://api/x", json={})
    with pytest.raises(requests.Timeout):
        s.get("https://api/x")
    assert len(s.posts) == 1 and len(s.gets) == 1


def test_fake_session_empty_queue_fails_naming_the_call_with_the_token_masked():
    s = FakeSession()
    url = f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage"
    with pytest.raises(AssertionError) as ei:
        s.post(url, json={})
    assert str(ei.value) == "FakeSession: no queued response for POST https://api.telegram.org/bot***/sendMessage"
    with pytest.raises(AssertionError, match=r"^FakeSession: no queued response for GET https://x/f$"):
        s.get("https://x/f")
    assert len(s.posts) == 1 and len(s.gets) == 1      # the call is recorded before it fails


def test_install_fake_session_patches_session_and_token(monkeypatch):
    bot = types.SimpleNamespace(_SESSION="live", TG_TOKEN="real")
    reply = FakeResponse()
    s = install_fake_session(monkeypatch, bot, reply)
    assert bot._SESSION is s and bot.TG_TOKEN == FAKE_TOKEN
    assert s.queue == [reply]
    install_fake_session(monkeypatch, bot, token="1:other")
    assert bot.TG_TOKEN == "1:other" and bot._SESSION is not s
    monkeypatch.undo()
    assert bot._SESSION == "live" and bot.TG_TOKEN == "real"


def test_fake_session_drives_the_shared_client_end_to_end(monkeypatch):
    bot = types.SimpleNamespace(_SESSION="live", TG_TOKEN="real", _truncate=lambda t: t,
                                _redact=str, log=None)
    s = install_fake_session(monkeypatch, bot, FakeResponse(200, {"ok": True, "result": {"message_id": 7}}))
    out = TgClient(lambda: bot).call("sendMessage", chat_id=5, text="hi")
    assert out == {"ok": True, "result": {"message_id": 7}}
    assert s.posts == [{"url": f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage",
                        "json": {"chat_id": 5, "text": "hi"}, "timeout": 40}]


# ---- the update builders ----------------------------------------------------------

def test_cb_update_default_form():
    assert cb_update(42, "x") == {
        "id": "acb", "from": {"id": 42, "first_name": "T"},
        "message": {"message_id": 8, "chat": {"id": 42, "type": "private"}},
        "data": "x"}


def test_cb_update_takes_the_forms_the_suites_use():
    assert cb_update(42, "x", 5, cb_id="cb1", wrap=True) == {"callback_query": {
        "id": "cb1", "from": {"id": 42, "first_name": "T"},
        "message": {"message_id": 5, "chat": {"id": 42, "type": "private"}},
        "data": "x"}}
    assert cb_update(1, "x", 77, cb_id="cb1", with_from=False, wrap=True) == {"callback_query": {
        "id": "cb1", "data": "x",
        "message": {"chat": {"id": 1, "type": "private"}, "message_id": 77}}}
    assert cb_update(-100, "x", chat_type="supergroup", first_name="A",
                     from_extra={"username": "a"}, chat_extra={"title": "G"}) == {
        "id": "acb", "from": {"id": -100, "first_name": "A", "username": "a"},
        "message": {"message_id": 8, "chat": {"id": -100, "type": "supergroup", "title": "G"}},
        "data": "x"}


def test_msg_update_default_form():
    assert msg_update(42, "hi") == {
        "message_id": 1, "chat": {"id": 42, "type": "private"},
        "from": {"id": 42, "first_name": "T"}, "text": "hi"}


def test_msg_update_takes_the_forms_the_suites_use():
    assert msg_update(42, "hi", wrap=True) == {"message": {
        "message_id": 1, "chat": {"id": 42, "type": "private"},
        "from": {"id": 42, "first_name": "T"}, "text": "hi"}}
    assert msg_update(42, "hi", 3, first_name="Tester",
                      from_extra={"username": "tester", "language_code": "en"}) == {
        "message_id": 3, "chat": {"id": 42, "type": "private"},
        "from": {"id": 42, "first_name": "Tester", "username": "tester", "language_code": "en"},
        "text": "hi"}
    assert msg_update(-1, "hi", chat_type="group", chat_extra={"title": "Group X"}, with_from=False) == {
        "message_id": 1, "chat": {"id": -1, "type": "group", "title": "Group X"}, "text": "hi"}


# ---- the guard probe --------------------------------------------------------------

_REPORT = (
    "____ ERROR at teardown of test_leaves_a_network_attempt ____\n"
    "E   Failed: test attempted real network I/O: requests get https://example.invalid/suite-guard-probe\n"
    "E   Failed: the suite reached os._exit: os._exit(0) during "
    "tests/suite_guard_probe.py::test_ends_the_process_from_a_thread (call) (thread probe-exit)\n"
    "3 passed, 2 errors in 0.5s\n"
)


def test_assert_guard_report_accepts_the_standard_verdicts():
    assert assert_guard_report(_REPORT) is None


@pytest.mark.parametrize("missing", [
    "ERROR at teardown of test_leaves_a_network_attempt",
    "https://example.invalid/suite-guard-probe",
    "os._exit(0) during tests/suite_guard_probe.py",
])
def test_assert_guard_report_fails_with_the_whole_report_when_a_verdict_is_missing(missing):
    out = _REPORT.replace(missing, "")
    with pytest.raises(AssertionError) as ei:
        assert_guard_report(out)
    assert str(ei.value) == out


def test_assert_guard_report_can_skip_a_verdict_and_take_another_probe_path():
    network_only = _REPORT.replace("the suite reached os._exit", "")
    assert_guard_report(network_only, hard_exit=False)
    with pytest.raises(AssertionError):
        assert_guard_report(network_only)
    exit_only = _REPORT.replace("ERROR at teardown", "").replace("tests/suite_guard_probe.py", "t/p.py")
    assert_guard_report(exit_only, network=False, probe="t/p.py")
    with pytest.raises(AssertionError):
        assert_guard_report(exit_only, network=False)


def test_run_guard_probe_runs_the_file_under_a_child_pytest(tmp_path):
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "def test_fails(tmp_path):\n"
        "    (tmp_path / 'x').write_text('x')\n"
        "    assert 0, 'on purpose'\n"
        "\n"
        "def test_passes():\n"
        "    assert True\n", encoding="utf-8")
    rc, out = run_guard_probe(probe, cwd=tmp_path, basetemp=tmp_path / "bt")
    assert rc == 1, out
    assert "1 failed, 1 passed" in out, out
    assert "FAILED test_probe.py::test_fails" in out, out
    assert (tmp_path / "bt").is_dir()                       # the child's temp root
    assert not (tmp_path / ".pytest_cache").exists()        # cacheprovider off
    assert not (tmp_path / "__pycache__").exists()          # no bytecode written
