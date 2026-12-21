"""The getUpdates long-poll skeleton a bot's ``main()`` used to inline.

Three pure helpers (``next_offset``, ``backoff_delay``, ``get_updates``), the
startup drain that skips the backlog accumulated while the bot was down, and
``run_long_poll`` — the ``while True`` loop with exponential backoff, the
"not ok" branch and per-update dispatch isolation. What differs between the
consumers is passed in: how a poll is fetched (a plain session GET or the
bot's own transport), how an update is dispatched (a pool or inline), which
exception classes are network noise, and the optional hooks a bot runs per
batch or after each poll.
"""
from __future__ import annotations

import time
from collections.abc import Callable

TELEGRAM_API = "https://api.telegram.org"


def next_offset(offset, update: dict):
    """Advance the getUpdates offset past ``update``. Telegram always includes
    ``update_id``, but a malformed update lacking it would make
    ``offset = u["update_id"] + 1`` raise KeyError and take the whole poll loop
    down with it (production runs without a console, so the bot would just go
    dark). Leave the offset unchanged in that case."""
    uid = update.get("update_id")
    return uid + 1 if uid is not None else offset


def backoff_delay(consec_errors: int, *, base: float = 3, cap: float = 30) -> float:
    """Exponential backoff for consecutive poll failures: base, 2×base, 4×base,
    … capped. ``consec_errors`` counts the failure about to be slept on (1 =
    the first). A clean poll resets the caller's counter, so the ladder
    restarts at the base."""
    # The exponent is clamped: with a float base, ``base * 2 ** 1024`` raises
    # OverflowError on the 1025th consecutive failure (hours of outage).
    return min(base * (2 ** min(consec_errors - 1, 30)), cap)


def get_updates(session, token: str, *, params: dict, http_timeout: float,
                check_status: bool = False) -> dict:
    """One ``getUpdates`` GET → the parsed JSON. ``params`` is the Telegram
    query (``timeout``, ``offset``, ``allowed_updates``); a ``None`` value is
    not sent. ``check_status`` raises ``requests.HTTPError`` on an HTTP error
    instead of returning the ``{"ok": false}`` body."""
    r = session.get(f"{TELEGRAM_API}/bot{token}/getUpdates",
                    params={k: v for k, v in params.items() if v is not None},
                    timeout=http_timeout)
    if check_status:
        r.raise_for_status()
    return r.json()


def _describe(redact: Callable[[object], str], e: BaseException) -> str:
    """``redact(e)`` for a log line. The helpers call it inside an ``except``
    block, so a redactor that raises would replace the error being logged and
    leave the caller's loop; such a line names only the error's type, never its
    text (a transport error can carry the token URL)."""
    try:
        return redact(e)
    except Exception:
        return f"<{type(e).__name__}>"


def drain_backlog(fetch: Callable[[], dict], *, log, redact: Callable[[object], str] = str,
                  attempts: int = 1, retry_sleep: float = 2.0):
    """Skip the updates that arrived while the bot was down, so a restart does
    not replay a stale command. ``fetch()`` performs the drain poll (typically
    ``offset=-1, timeout=0``: Telegram then returns only the newest update).

    Returns ``(offset, updates, ok)``: the offset to start polling from (None
    when nothing was pending or the drain failed), the drained updates, and
    whether the drain succeeded. A failed drain is logged and the caller
    decides — most start from the beginning, one skips the backlog live."""
    for attempt in range(1, attempts + 1):
        try:
            r = fetch()
            if not r.get("ok", True):
                # A {"ok": false} body (409 conflict, 401, a JSON 5xx) is a failed
                # drain, not an empty backlog: raise into the attempts ladder so the
                # caller sees ok=False and skips the backlog instead of replaying
                # it from offset None.
                raise RuntimeError(f"getUpdates not ok: {r.get('error_code')} {r.get('description')}")
            updates = r.get("result") or []
            offset = (updates[-1]["update_id"] + 1) if updates else None
            return offset, updates, True
        except Exception as e:
            if attempts > 1:
                log.warning("startup drain attempt %d/%d failed: %s", attempt, attempts, _describe(redact, e))
            else:
                log.warning("startup drain failed: %s", _describe(redact, e))
            if attempt < attempts:
                time.sleep(retry_sleep)
    return None, [], False


def run_long_poll(fetch: Callable[[object], dict], dispatch: Callable[[dict], None], *,
                  log, offset=None, redact: Callable[[object], str] = str,
                  backoff_base: float = 3, backoff_cap: float = 30,
                  conflict_floor: float | None = None,
                  network_errors: tuple[type[BaseException], ...] = (OSError, ValueError),
                  no_backoff_errors: tuple[type[BaseException], ...] = (),
                  escalate_after: int | None = None,
                  on_batch: Callable[[list], bool | None] | None = None,
                  after_poll: Callable[[], None] | None = None) -> None:
    """Poll forever. ``fetch(offset)`` returns the getUpdates JSON;
    ``dispatch(update)`` handles one update (submit to a pool or run inline).

    Failure handling: an exception from ``fetch`` that is a ``network_errors``
    instance is a warning, anything else a traceback; both back off
    exponentially (``backoff_base``/``backoff_cap``), and after
    ``escalate_after`` failures in a row the warning becomes an error. A
    ``no_backoff_errors`` instance (a transport's read timeout) just re-polls.
    A ``{"ok": false}`` body backs off and escalates the same way; error code
    409 (another instance is polling) additionally honours ``conflict_floor``
    seconds.

    Per batch, the offset is advanced past every update first; then
    ``on_batch(updates)`` may veto dispatching (return False — a bot that skips
    a backlog it could not drain); each update is dispatched with its own
    exception guard; finally ``after_poll()`` runs. KeyboardInterrupt and
    SystemExit propagate so the caller's shutdown block runs."""
    consec_errors = 0
    while True:
        try:
            r = fetch(offset)
        except (KeyboardInterrupt, SystemExit):
            raise
        except no_backoff_errors as e:
            consec_errors = 0
            log.info("getUpdates read timeout, reconnecting: %s", _describe(redact, e))
            continue
        except network_errors as e:
            consec_errors += 1
            delay = backoff_delay(consec_errors, base=backoff_base, cap=backoff_cap)
            if escalate_after and consec_errors >= escalate_after:
                log.error("getUpdates failed (%d in a row), backing off %ds: %s",
                          consec_errors, delay, _describe(redact, e))
            else:
                log.warning("getUpdates failed (%d in a row), backing off %ds: %s",
                            consec_errors, delay, _describe(redact, e))
            time.sleep(delay)
            continue
        except Exception:
            consec_errors += 1
            delay = backoff_delay(consec_errors, base=backoff_base, cap=backoff_cap)
            log.exception("main loop error (%d in a row), backing off %ds", consec_errors, delay)
            time.sleep(delay)
            continue
        if not r.get("ok"):
            consec_errors += 1
            delay = backoff_delay(consec_errors, base=backoff_base, cap=backoff_cap)
            if conflict_floor is not None and r.get("error_code") == 409:
                delay = max(delay, conflict_floor)
            # A refusal that comes as a body (401, 409, a JSON 5xx) does not pass
            # by itself either: the same threshold makes its line an error.
            note = log.error if escalate_after and consec_errors >= escalate_after else log.warning
            note("getUpdates not ok (%d in a row), backing off %ds: %r",
                 consec_errors, delay, r)
            time.sleep(delay)
            continue
        consec_errors = 0
        batch = r.get("result") or []
        for u in batch:
            offset = next_offset(offset, u)
        if on_batch is not None and on_batch(batch) is False:
            continue
        for u in batch:
            try:
                dispatch(u)
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception:
                log.exception("dispatch failed for update_id=%s", u.get("update_id"))
        if after_poll is not None:
            try:
                after_poll()
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception:
                log.exception("after-poll hook failed")
