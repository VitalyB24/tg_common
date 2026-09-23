"""Tests for tg_common.dispatch: per-chat locks and the serialized dispatch."""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.dispatch import chat_lock, chat_of, run_serialized


class _Log:
    def __init__(self):
        self.records = []

    def exception(self, msg, *a, **k):
        self.records.append(msg % a if a else msg)


def test_chat_lock_identity_per_chat():
    reg, guard = {}, threading.Lock()
    assert chat_lock(reg, guard, 100000001) is chat_lock(reg, guard, 100000001)
    assert chat_lock(reg, guard, 100000001) is not chat_lock(reg, guard, 100000002)
    assert set(reg) == {100000001, 100000002}


def test_chat_lock_unregistered_is_throwaway():
    reg, guard = {}, threading.Lock()
    a = chat_lock(reg, guard, 31337, register=False)
    b = chat_lock(reg, guard, 31337, register=False)
    assert a is not b
    assert reg == {}


def test_chat_of_message_and_callback():
    assert chat_of({"message": {"chat": {"id": 1, "type": "private"}}}) == {"id": 1, "type": "private"}
    cb = {"callback_query": {"message": {"chat": {"id": -5, "type": "supergroup"}}}}
    assert chat_of(cb) == {"id": -5, "type": "supergroup"}


def test_chat_of_malformed_or_chatless():
    assert chat_of({"callback_query": {"id": "x"}}) is None       # inline-mode callback
    assert chat_of({"poll_answer": {}}) is None
    assert chat_of({"message": None}) is None


def _harness(authorized=True):
    reg, guard = {}, threading.Lock()
    calls = []
    log = _Log()

    def run(update, crash_message="update handler crashed"):
        run_serialized(update,
                       lock_for=lambda cid, reg_: chat_lock(reg, guard, cid, register=reg_),
                       is_authorized=lambda cid: authorized,
                       on_message=lambda m: calls.append(("message", m)),
                       on_callback=lambda u: calls.append(("callback", u)),
                       log=log, crash_message=crash_message)
    return run, reg, calls, log


def test_run_serialized_routes_message_and_registers_authorized_lock():
    run, reg, calls, log = _harness(authorized=True)
    run({"message": {"chat": {"id": 424242, "type": "private"}, "text": "hi"}})
    assert calls == [("message", {"chat": {"id": 424242, "type": "private"}, "text": "hi"})]
    assert 424242 in reg and not reg[424242].locked()


def test_run_serialized_routes_callback_with_whole_update():
    run, reg, calls, log = _harness()
    u = {"callback_query": {"id": "c", "message": {"chat": {"id": 1, "type": "private"}}}}
    run(u)
    assert calls == [("callback", u)]


def test_run_serialized_unauthorized_leaves_no_lock_residue():
    run, reg, calls, log = _harness(authorized=False)
    run({"message": {"chat": {"id": 31337, "type": "private"}, "text": "/auth x"}})
    assert calls and reg == {}


def test_run_serialized_handler_crash_logged_and_lock_released():
    reg, guard = {}, threading.Lock()
    log = _Log()

    def boom(m):
        raise RuntimeError("handler")

    run_serialized({"message": {"chat": {"id": 9, "type": "private"}}},
                   lock_for=lambda cid, r: chat_lock(reg, guard, cid, register=r),
                   is_authorized=lambda cid: True, on_message=boom,
                   on_callback=lambda u: None, log=log, crash_message="worker crashed")
    assert log.records == ["worker crashed"]
    assert not reg[9].locked()


def test_run_serialized_without_chat_dispatches_unlocked():
    run, reg, calls, log = _harness()
    run({"message": {"text": "no chat"}})
    assert calls == [("message", {"text": "no chat"})]
    assert reg == {}
