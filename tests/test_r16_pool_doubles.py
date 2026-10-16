"""Tests for the thread-pool doubles in tg_common.testing: DummyPool.submit hands
out a real Future that drain() completes (done-callbacks fire, result() and
exception() answer for the task, a read before drain() fails loudly instead of
blocking forever, one failing task does not stop its generation), and
SyncPool.submit returns the completed Future of the inline run."""
import os
import sys
from concurrent.futures import CancelledError, Future

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.testing import DummyPool, SyncPool


def _boom():
    raise RuntimeError("task failed")


# ---- DummyPool ------------------------------------------------------------------

def test_dummy_pool_submit_returns_a_real_future():
    pool = DummyPool()
    fut = pool.submit(lambda: 1)
    assert isinstance(fut, Future)
    assert not fut.done()


def test_dummy_pool_runs_done_callbacks_on_drain():
    pool = DummyPool()
    seen = []
    fut = pool.submit(lambda: 7)
    fut.add_done_callback(seen.append)
    assert seen == []                               # nothing ran yet
    assert pool.drain() == [7]
    assert seen == [fut]                            # once, with the same Future
    pool.drain()
    assert seen == [fut]


def test_dummy_pool_future_result_is_the_task_result_after_drain():
    pool = DummyPool()
    fut = pool.submit(lambda x, *, k: (x, k), 1, k=2)
    fn, args, kwargs = pool.raw[0]                  # the recorded shape is unchanged
    assert args == (1,) and kwargs == {"k": 2}
    assert pool.drain() == [(1, 2)]
    assert fut.result() == (1, 2)
    assert fut.done()
    assert fut.exception() is None


def test_dummy_pool_drain_raises_and_the_future_carries_the_same_exception():
    pool = DummyPool()
    seen = []
    fut = pool.submit(_boom)
    fut.add_done_callback(seen.append)
    with pytest.raises(RuntimeError, match="task failed") as ei:
        pool.drain()
    assert seen == [fut]                            # the callback saw the failure
    assert fut.exception() is ei.value
    with pytest.raises(RuntimeError, match="task failed"):
        fut.result()


def test_dummy_pool_drain_runs_the_whole_generation_after_a_failure():
    """Like the pool it stands in for: a failing task does not stop the others
    of its generation; all of them run and every Future completes, and drain()
    re-raises the first failure once the generation is done."""
    pool = DummyPool()
    ran = []
    failed = pool.submit(_boom)
    later = pool.submit(lambda: ran.append("later") or "ok")
    with pytest.raises(RuntimeError, match="task failed"):
        pool.drain()
    assert ran == ["later"]
    assert later.result() == "ok"
    assert isinstance(failed.exception(), RuntimeError)
    assert pool.raw == []


def test_dummy_pool_result_before_drain_fails_loudly_instead_of_blocking():
    """Nothing but drain() ever completes the Future, so waiting on it would
    hang the test: result() / exception() before drain() raise a RuntimeError
    naming drain(), with or without a timeout."""
    pool = DummyPool()
    fut = pool.submit(lambda: 1)
    with pytest.raises(RuntimeError, match=r"call drain\(\) first"):
        fut.result()
    with pytest.raises(RuntimeError, match=r"call drain\(\) first"):
        fut.result(timeout=5)
    with pytest.raises(RuntimeError, match=r"call drain\(\) first"):
        fut.exception()
    assert not fut.done()
    assert pool.drain() == [1]
    assert fut.result() == 1


def test_dummy_pool_skips_a_task_cancelled_before_drain():
    pool = DummyPool()
    ran = []
    fut = pool.submit(lambda: ran.append("ran"))
    assert fut.cancel() is True
    assert pool.drain() == []
    assert ran == []
    assert fut.cancelled()
    with pytest.raises(CancelledError):
        fut.result()


# ---- SyncPool -------------------------------------------------------------------

def test_sync_pool_submit_returns_the_completed_future_of_the_inline_run():
    ran = []
    fut = SyncPool().submit(lambda x: ran.append(x) or x * 2, 3)
    assert ran == [3]                               # ran inline, before submit returned
    assert isinstance(fut, Future) and fut.done()
    assert fut.result() == 6
    assert fut.exception() is None


def test_sync_pool_future_carries_the_task_exception():
    fut = SyncPool().submit(_boom)
    assert isinstance(fut.exception(), RuntimeError)
    with pytest.raises(RuntimeError, match="task failed"):
        fut.result()


def test_sync_pool_runs_done_callbacks_immediately():
    seen = []
    fut = SyncPool().submit(lambda: 1)
    fut.add_done_callback(seen.append)
    assert seen == [fut]
    failed = SyncPool().submit(_boom)
    failed.add_done_callback(seen.append)
    assert seen == [fut, failed]
