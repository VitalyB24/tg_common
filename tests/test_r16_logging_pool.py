"""Tests for tg_common.bot_runtime.LoggingPool: a thread pool whose workers'
exceptions reach the log.

A plain ThreadPoolExecutor catches whatever a task raises and parks it in the
Future; the thread hook installed by install_crash_logging never fires for it,
so a bot that submits fire-and-forget loses the exception without a trace.
LoggingPool.submit wraps the call: the exception is logged first (with its
traceback and the task's name), then reported through the optional notify
callback best-effort, and raised again so the Future still carries it."""
import functools
import logging
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common import bot_runtime
from tg_common import testing as tg_testing
from tg_common.bot_runtime import install_crash_logging

no_real_network = tg_testing.no_real_network   # registers the shared fixture in this module


@pytest.fixture(autouse=True)
def _offline(no_real_network):
    """Every test of this module runs behind the shared network guard."""
    yield


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def log():
    """A private logger with a list handler: the records the worker threads
    emit land here without touching the root logger."""
    logger = logging.Logger("logging-pool-under-test")
    handler = _ListHandler()
    logger.addHandler(handler)
    return logger, handler.records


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


def _make_pool(logger, **kwargs):
    """The pool under test, resolved at call time so this module still imports
    on a tree that lacks the class."""
    return bot_runtime.LoggingPool(logger, **kwargs)


def _formatted(record) -> str:
    return logging.Formatter().format(record)


def boom_task(*args, **kwargs):
    raise RuntimeError("boom")


# ---- why the pool exists: the plain executor hides a task's exception ------

def test_plain_executor_task_errors_bypass_the_thread_hook(tmp_path, _restore_hooks, log):
    """A plain ThreadPoolExecutor catches a task's exception itself and parks it
    in the Future, so the thread hook of install_crash_logging never fires: the
    log stays empty, whereas a thread dying of the same error is logged CRITICAL."""
    logger, records = log
    install_crash_logging(logger, tmp_path / "crash.log")

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(boom_task)
        assert isinstance(fut.exception(timeout=5), RuntimeError)
    assert records == []

    t = threading.Thread(target=boom_task, name="plain-thread")
    t.start()
    t.join(5)
    assert [r.levelname for r in records] == ["CRITICAL"]
    assert "plain-thread" in records[0].getMessage()


# ---- LoggingPool: the exception is logged, reported and kept in the Future --

def test_pool_task_exception_is_logged_with_traceback(log):
    """A task that raises leaves one ERROR-or-worse record carrying the
    exception and its traceback, with the task's name in the message."""
    logger, records = log
    with _make_pool(logger, max_workers=1) as pool:
        fut = pool.submit(boom_task, 1, 2)
        exc = fut.exception(timeout=5)
    assert isinstance(exc, RuntimeError)
    assert len(records) == 1
    rec = records[0]
    assert rec.levelno >= logging.ERROR
    assert rec.exc_info is not None and rec.exc_info[1] is exc
    assert "boom_task" in rec.getMessage()
    text = _formatted(rec)
    assert "Traceback (most recent call last)" in text and "RuntimeError: boom" in text


def test_pool_task_exception_reaches_notify_once(log):
    """notify(exc, name, args, kwargs) is called exactly once per failed task,
    with the exception object and the call it came from."""
    logger, records = log
    calls = []
    with _make_pool(logger, max_workers=1, notify=lambda *a: calls.append(a)) as pool:
        fut = pool.submit(boom_task, 7, key="v")
        exc = fut.exception(timeout=5)
    assert calls == [(exc, "boom_task", (7,), {"key": "v"})]


def test_pool_future_still_carries_the_task_exception(log):
    """Logging does not consume the exception: result() raises it again and
    exception() returns the same object, as with a plain executor."""
    logger, records = log
    with _make_pool(logger, max_workers=1) as pool:
        fut = pool.submit(boom_task)
        with pytest.raises(RuntimeError, match="boom"):
            fut.result(timeout=5)
        assert fut.exception(timeout=5) is records[0].exc_info[1]


def test_failing_notify_does_not_lose_the_log_line(log):
    """The log record is written before notify runs; a notify that raises adds
    a WARNING with its own traceback and the Future keeps the task's exception."""
    logger, records = log

    def notify(exc, name, args, kwargs):
        raise ValueError("chat is down")

    with _make_pool(logger, max_workers=1, notify=notify) as pool:
        fut = pool.submit(boom_task)
        exc = fut.exception(timeout=5)
    assert isinstance(exc, RuntimeError)
    assert [r.levelname for r in records] == ["ERROR", "WARNING"]
    assert records[0].exc_info[1] is exc
    assert isinstance(records[1].exc_info[1], ValueError)
    assert "boom_task" in records[1].getMessage()


def test_submit_returns_a_future_whose_done_callbacks_fire(log):
    """submit() answers a real Future: add_done_callback fires for a finished
    task, whether it returned or raised."""
    logger, records = log
    done, failed = threading.Event(), threading.Event()
    with _make_pool(logger, max_workers=1) as pool:
        fut = pool.submit(lambda: 7)
        fut.add_done_callback(lambda f: done.set())
        assert done.wait(5)
        assert fut.result(timeout=5) == 7
        fut2 = pool.submit(boom_task)
        fut2.add_done_callback(lambda f: failed.set())
        assert failed.wait(5)
    assert isinstance(fut2.exception(timeout=5), RuntimeError)


def test_successful_task_leaves_the_log_empty(log):
    """A task that returns is passed through untouched: its arguments reach it,
    its result comes back, nothing is logged and notify is not called."""
    logger, records = log
    calls = []

    def add(a, b=0):
        return a + b

    with _make_pool(logger, max_workers=1, notify=lambda *a: calls.append(a)) as pool:
        assert pool.submit(add, 40, b=2).result(timeout=5) == 42
    assert records == [] and calls == []


def test_keyboard_interrupt_in_a_task_passes_through_unlogged(log):
    """KeyboardInterrupt is not a worker defect: like the thread hook, the pool
    neither logs nor reports it; the Future carries it as a plain executor would."""
    logger, records = log
    calls = []

    def interrupted():
        raise KeyboardInterrupt

    with _make_pool(logger, max_workers=1, notify=lambda *a: calls.append(a)) as pool:
        fut = pool.submit(interrupted)
        exc = fut.exception(timeout=5)
    assert isinstance(exc, KeyboardInterrupt)
    assert records == [] and calls == []


def test_system_exit_in_a_task_is_logged_and_kept_in_the_future(log):
    """SystemExit inside a pool task does not end the process (the executor
    parks it in the Future), so it is logged and reported like any other error
    and stays in the Future."""
    logger, records = log
    calls = []

    def exiting():
        raise SystemExit(3)

    with _make_pool(logger, max_workers=1, notify=lambda *a: calls.append(a)) as pool:
        fut = pool.submit(exiting)
        exc = fut.exception(timeout=5)
    assert isinstance(exc, SystemExit) and exc.code == 3
    assert [r.levelno >= logging.ERROR for r in records] == [True]
    assert records[0].exc_info[1] is exc
    assert len(calls) == 1 and calls[0][0] is exc


def test_executor_options_pass_through_to_the_pool(log):
    """LoggingPool is a ThreadPoolExecutor: max_workers and thread_name_prefix
    are handed to it unchanged."""
    logger, records = log
    assert issubclass(bot_runtime.LoggingPool, ThreadPoolExecutor)
    with _make_pool(logger, max_workers=1, thread_name_prefix="job") as pool:
        assert pool._max_workers == 1
        name = pool.submit(lambda: threading.current_thread().name).result(timeout=5)
    assert name.startswith("job")
    assert records == []


def test_nameless_task_is_logged_by_its_repr(log):
    """A callable without __name__ (a functools.partial) is still identifiable
    in the log line, by its repr."""
    logger, records = log
    with _make_pool(logger, max_workers=1) as pool:
        fut = pool.submit(functools.partial(boom_task, 1))
        assert isinstance(fut.exception(timeout=5), RuntimeError)
    assert len(records) == 1 and "partial" in records[0].getMessage()
