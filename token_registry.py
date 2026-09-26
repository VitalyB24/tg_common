"""Short opaque tokens for long callback payloads (single source of truth).

Telegram limits callback_data to 64 bytes, so a bot that needs to put a path,
a command or a session id behind a button mints a short token and keeps the
value in memory. This registry captures the pattern the bots converged on:

  * token = secrets.token_hex(nbytes) by default (2*nbytes hex chars) or the
    string returned by `token_factory` (e.g. secrets.token_urlsafe) - with a
    collision-retry loop, so two values never share a token
  * thread-safe (one lock per registry instance)
  * optional size cap - when set, after each register() the OLDEST entries are
    evicted first (dict preserves insertion order). A click on an evicted token
    just re-renders / re-resolves, so eviction is self-healing
  * resolve by peek() / get() (the token stays - Telegram may re-fire the same
    click) or pop() (consumed once); discard() drops a token without resolving

OWNERSHIP NOTE: per-chat ownership is enforced by the CALLER (it reads the
returned value's "chat_id" field and compares it to the live chat, or keeps one
registry per chat). The class is deliberately ownership-agnostic: it only
mints, stores and resolves opaque tokens. Nothing is persisted - a restart
forgets every token and the bots answer a stale click with their own text.

The eviction cap is read LAZILY from `cap_getter` on every register() so that
tests which monkeypatch the underlying tunable still see the patched value.
Moved here from the first bot that had it (its six registries were byte-for-
byte equivalent to this class); that bot keeps a sys.modules shim.
"""
from __future__ import annotations

import secrets
import threading
from typing import Callable, Optional, TypeVar

_T = TypeVar("_T")


class TokenRegistry:
    """A thread-safe map of short token -> value with collision-retry minting
    and optional oldest-first eviction.

    Args:
      token_nbytes:  bytes of randomness for the default hex token; the token
                     is 2*nbytes hex chars (3 -> 6 chars, 4 -> 8 chars),
                     matching secrets.token_hex(n).
      cap_getter:    callable returning the current max size, or None for an
                     uncapped registry. Read on every register() (lazy) so a
                     monkeypatched tunable is honoured.
      token_factory: optional zero-arg callable returning a token string, used
                     instead of secrets.token_hex (e.g. a urlsafe token). The
                     collision-retry loop applies to it as well.
    """

    def __init__(self, token_nbytes: int,
                 cap_getter: Optional[Callable[[], int]] = None,
                 *, token_factory: Optional[Callable[[], str]] = None):
        self._nbytes = token_nbytes
        self._cap_getter = cap_getter
        self._token_factory = token_factory
        self._store: dict[str, object] = {}
        self._lock = threading.Lock()

    def _mint(self) -> str:
        if self._token_factory is not None:
            return self._token_factory()
        return secrets.token_hex(self._nbytes)

    def register(self, value: _T) -> str:
        """Mint a fresh unique token, store `value` under it, evict oldest if
        over cap, return the token."""
        with self._lock:
            for _ in range(64):
                tok = self._mint()
                if tok not in self._store:
                    break
            else:
                # Spinning here would hold the lock against every other caller.
                raise RuntimeError("token registry: no fresh token after 64 attempts")
            self._store[tok] = value
            if self._cap_getter is not None:
                cap = max(1, self._cap_getter())   # never evict the token just minted
                while len(self._store) > cap:
                    self._store.pop(next(iter(self._store)))
        return tok

    def peek(self, tok: str) -> Optional[_T]:
        """Resolve without removing - the token survives so a re-fired click reuses it."""
        with self._lock:
            return self._store.get(tok)  # type: ignore[return-value]

    def get(self, tok: str, default=None):
        """dict-style peek with a default (for callers that also accept a plain dict)."""
        with self._lock:
            return self._store.get(tok, default)

    def pop(self, tok: str, default=None):
        """Resolve and consume - the token is one-shot; `default` when unknown."""
        with self._lock:
            return self._store.pop(tok, default)

    def discard(self, tok: str) -> None:
        """Drop a token if present, without resolving it (end of its lifetime)."""
        with self._lock:
            self._store.pop(tok, None)

    # --- dict-compatible introspection (facade compatibility; some callers/tests
    #     poke the store directly the way they did when it was a bare dict) ---
    def __contains__(self, tok: str) -> bool:
        with self._lock:
            return tok in self._store

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def __getitem__(self, tok: str):
        with self._lock:
            return self._store[tok]

    def __setitem__(self, tok: str, value) -> None:
        with self._lock:
            self._store[tok] = value

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
