"""Update dispatch shared by the bots that serialize work per chat.

A bot that keeps wizard state per chat must not let two updates from the same
chat run concurrently on the worker pool (a read-modify-write of that state
would race), while updates of different chats should still run in parallel.
The convention: one lock per chat, registered in a dict — but only for
authorized chats, so a stream of updates from arbitrary unauthorized chat ids
cannot grow the registry without bound (a stranger gets a throwaway lock).

The consumers keep their own module-level registry and guard (their tests
patch and inspect them); ``chat_lock`` operates on whatever dict they hold.
"""
from __future__ import annotations

import threading
from collections.abc import Callable


def chat_lock(registry: dict, guard: threading.Lock, chat_id, *,
              register: bool = True) -> threading.Lock:
    """The lock serializing ``chat_id``. With ``register`` the lock lives in
    ``registry`` so every update of that chat shares it; without, a fresh lock
    is returned and nothing is stored (the unauthorized-chat case)."""
    if not register:
        return threading.Lock()
    with guard:
        lk = registry.get(chat_id)
        if lk is None:
            lk = registry[chat_id] = threading.Lock()
        return lk


def chat_of(update: dict) -> dict | None:
    """The ``chat`` object an update belongs to (message or callback query),
    or None for updates without one or with a malformed shape."""
    try:
        if "callback_query" in update:
            return update["callback_query"]["message"]["chat"]
        if "message" in update:
            return update["message"]["chat"]
    except (KeyError, TypeError):
        return None
    return None


def run_serialized(update: dict, *, lock_for: Callable[[int, bool], threading.Lock],
                   is_authorized: Callable[[int], bool],
                   on_message: Callable[[dict], None],
                   on_callback: Callable[[dict], None], log,
                   crash_message: str = "update handler crashed") -> None:
    """Dispatch one private-chat update under its chat lock.

    ``lock_for(chat_id, register)`` returns the lock (the bot's own registry
    wrapper); a lock is registered only when ``is_authorized(chat_id)``. A
    callback query goes to ``on_callback(update)`` (the whole update, as the
    consumers' handlers take it), a message to ``on_message(message)``. A
    handler exception is logged with ``crash_message`` and swallowed: one bad
    update must not take the worker down."""
    chat = chat_of(update)
    chat_id = chat.get("id") if chat else None
    lock = lock_for(chat_id, is_authorized(chat_id)) if chat_id is not None else None
    if lock is not None:
        lock.acquire()
    try:
        if "callback_query" in update:
            on_callback(update)
        elif "message" in update:
            on_message(update["message"])
    except Exception:
        log.exception(crash_message)
    finally:
        if lock is not None:
            lock.release()
