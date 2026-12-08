"""JSON files next to a bot: tolerant loading and atomic saving (single source
of truth).

The bots keep small state files - preferences, caches, queues - as JSON. The
loader treats a missing file as the normal first start, and a file it cannot
read (corrupt, wrong type, permission) as "start from the default" with a log
line; the saver is tg_util.atomic_write_json (temp file, fsync, os.replace),
so a crash mid-write never leaves a truncated file. On Windows both sides wait
out a file that another process holds for a moment (a PermissionError retried
for up to 0.62 s) before the read falls back or the save fails. JsonStore
wraps one file with a lock and a lazily loaded cache:

    prefs = JsonStore(PREFS_FILE, dict, expect=dict, log=log)
    prefs.load()["model"]          # the cached object, loaded on first use
    prefs.update(lambda d: d.update(model="opus"))   # read-modify-write, saved
"""
from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from pathlib import Path

from tg_common.tg_util import _retry_held_file, atomic_write_json


def _say(log, level: str | None, msg: str, *args) -> None:
    if log is not None and level:
        getattr(log, level)(msg, *args)


def load_json(path, default, *, expect: type | tuple[type, ...] | None = None, log=None,
              level: str | None = "warning"):
    """Read `path` as JSON. A missing file gives a copy of `default` silently;
    an unreadable, corrupt or wrong-type file (when `expect` is given) gives
    the copy too, logged at `level` (None keeps it silent). A leading BOM is
    tolerated. On Windows a read refused with PermissionError (another process
    holds the file for a moment) is retried after 20, 40, 80, 160 and 320 ms
    before it counts as unreadable."""
    try:
        text = _retry_held_file(lambda: Path(path).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return copy.deepcopy(default)
    except Exception as e:
        _say(log, level, "%s unreadable (%s): using the default", path, e)
        return copy.deepcopy(default)
    try:
        data = json.loads(text)
    except Exception as e:    # ValueError normally; a pathological file must not crash the bot
        _say(log, level, "%s is not valid JSON (%s): using the default", path, e)
        return copy.deepcopy(default)
    if expect is not None and not isinstance(data, expect):
        _say(log, level, "%s holds %s, not %s: using the default", path,
             type(data).__name__, getattr(expect, "__name__", expect))
        return copy.deepcopy(default)
    return data


class JsonStore:
    """One JSON file with a lock, a lazily loaded cache and atomic saves.

    load() returns the cached object (read on first use; a fresh default when
    the file is missing or unreadable). save(obj) writes atomically and only
    then replaces the cache, so a failed write leaves the last good state in
    memory; the failure is logged at `save_level` and re-raised only with
    `raise_on_save_error`. update(fn) runs fn(obj) under the lock and saves.
    reset() drops the cache so the next load() reads the file again."""

    def __init__(self, path, default_factory: Callable[[], object] = dict, *,
                 expect: type | tuple[type, ...] | None = None, log=None,
                 load_level: str | None = "warning", save_level: str | None = "exception",
                 raise_on_save_error: bool = False, indent: int | None = 2,
                 ensure_ascii: bool = False):
        self.path = Path(path)
        self._default_factory = default_factory
        self._expect = expect
        self._log = log
        self._load_level = load_level
        self._save_level = save_level
        self._raise = raise_on_save_error
        self._indent = indent
        self._ensure_ascii = ensure_ascii
        self._lock = threading.RLock()
        self._cache = None
        self._loaded = False

    def load(self):
        with self._lock:
            if not self._loaded:
                self._cache = load_json(self.path, self._default_factory(), expect=self._expect,
                                        log=self._log, level=self._load_level)
                self._loaded = True
            return self._cache

    def save(self, obj) -> bool:
        with self._lock:
            try:
                atomic_write_json(str(self.path), obj, indent=self._indent,
                                  ensure_ascii=self._ensure_ascii)
            except Exception:
                _say(self._log, self._save_level, "%s save failed", self.path)
                if self._raise:
                    raise
                return False
            self._cache = obj
            self._loaded = True
            return True

    def update(self, fn: Callable[[object], object | None]) -> bool:
        """fn(obj) mutates a copy of the cached object in place (or returns a
        replacement); the result is saved and, on success, becomes the cache.
        Returns whether the save succeeded."""
        with self._lock:
            # fn works on a copy: a failed save leaves the cache at the last good
            # (saved) state, as promised; save() installs the copy on success.
            obj = copy.deepcopy(self.load())
            new = fn(obj)
            return self.save(obj if new is None else new)

    def reset(self) -> None:
        with self._lock:
            self._cache = None
            self._loaded = False
