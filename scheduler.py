"""The background tick loop and the throttle stamp: the two idioms the bots
repeat around their periodic work (single source of truth).

The bots share no scheduler - one keeps a queue of one-off jobs, one checks
daily windows against a ledger, one claims rows every minute - but each of
them wraps the work in the same daemon thread (call, log a failure, pause,
repeat) and guards a periodic check with the same "stamp under a lock" test.
Those two pieces live here; what a tick does stays with the bot.

    run_ticker("scheduler", 20, lambda: fire_due(pool), log=log)

    watch = Throttle(600)
    def check(force=False):
        if not watch.due(force=force):
            return              # checked less than 600 s ago
        ...
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable


def run_ticker(name: str, interval: float, fn: Callable[[], object], *, log,
               stop: threading.Event | None = None) -> threading.Thread:
    """Start a daemon thread named `name` that calls fn() every `interval`
    seconds. An exception out of fn() is logged with log.exception and the
    loop goes on; the pause is `stop.wait(interval)`, so stop.set() ends the
    thread within the current call rather than a whole interval later (a
    stop set beforehand runs nothing). Returns the started thread."""
    if stop is None:
        stop = threading.Event()

    def _loop() -> None:
        while not stop.is_set():
            try:
                fn()
            except Exception:
                log.exception("%s tick failed", name)
            stop.wait(interval)

    t = threading.Thread(target=_loop, daemon=True, name=name)
    t.start()
    return t


class Throttle:
    """"At most once per interval" as a stamp under a lock.

    due() reports whether `interval` has passed since the last stamp - the
    first call is always due - and when it has, or when `force` is set,
    stamps `now` and returns True. `now` defaults to clock() (time.time; a
    fake clock makes tests deterministic). reset() forgets the stamp, so the
    next due() is True again. The test and the stamp are one step under the
    lock: two threads asking at the same moment get exactly one True."""

    def __init__(self, interval: float, clock: Callable[[], float] = time.time):
        self.interval = float(interval)
        self._clock = clock
        self._lock = threading.Lock()
        self._last: float | None = None

    @property
    def last(self) -> float | None:
        """The clock value of the last stamp, None before the first."""
        with self._lock:
            return self._last

    def due(self, now: float | None = None, force: bool = False) -> bool:
        if now is None:
            now = self._clock()
        with self._lock:
            if not force and self._last is not None and now - self._last < self.interval:
                return False
            self._last = now
            return True

    def reset(self) -> None:
        with self._lock:
            self._last = None
