"""Shared Telegram outbound transport (single source of truth).

Several bots carry a byte-identical Bot-API call layer: a JSON ``tg()`` POST with
a 2-attempt transient-retry policy, a thin ``send_message``, an ``edit_message``
with a not-modified→None / not-found→send fallback, ``delete_message`` (is the
message gone: deleted now or absent already), ``answer_callback``, the
best-effort ``send_chat_action`` and ``resolve_chat_name`` (the first name,
last name and @username of a user, the title of a group). ``TgClient`` is that
layer, extracted once. ``error_description`` reads the Bot API's own
description of a refused call out of the error the client raised — the one
place that knows where a reply keeps it.

What is shared is the MECHANISM — the POST, the HTTP timeout, the transient
retries, the wait on a 429, the non-JSON body — and every consumer sets it
through the constructor and per-call knobs, whose defaults are the 2-attempt
policy above:
  * ``call(..., http_timeout=, retries=)`` — a per-call timeout and attempt
    budget, threaded through send/edit and the edit→send fallback. A long-job
    driver passes a short heartbeat timeout from the thread draining a
    subprocess's stdout, so a Telegram outage cannot stall it.
  * ``on_429=Retry429(...)`` — sleep the reply's ``retry_after`` (clamped) and
    retry a 429 on a budget of its own, before any status handling.
  * ``backoff="exponential"`` with ``backoff_cap`` — ``retry_backoff × 2**i``
    between transient attempts; a live-stream sender waits 1, 2, 4 s.
  * ``raise_on_status=False`` — no ``raise_for_status``: every status returns
    the parsed body and a non-JSON body degrades to ``{"ok": False, ...}``, so
    an unattended runner judges replies by ``r.get("ok")`` and never catches.
    Network errors still raise (after the transient retries).
The POLICY stays in the consumer's thin wrappers: message splitting, a
parse_mode-strip retry, a "never raises" dict contract, an edit that must NOT
fall back to a fresh send because it edits a live bubble. A consumer may adopt
the client partially — tg/send/answer from here, its own edit where a per-call
timeout in the fallback or a not-ok body deciding the fallback (no exceptions
on this path) needs custom logic; the edit here already treats a gone target
in every spelling Telegram uses (``message to edit not found``, ``message
can't be edited``, ``MESSAGE_ID_INVALID``). A consumer keeps its own transport
only for a contract the knobs do not cover: a high-volume broadcaster whose
resilience lives in send (429 flood control plus a parse_mode strip, None on
failure) over the standard library's HTTP client, with tests pinning that
contract.

MONKEYPATCH CONTRACT (load-bearing): the per-bot test suites patch ``bot._SESSION``
/ ``bot.tg`` / ``bot.send_message`` and expect every cross-call to honour the
patch. So a TgClient is bound to the bot MODULE via ``bot_ref()`` and resolves
``bot.TG_TOKEN`` / ``_SESSION`` / ``_truncate`` / ``log`` / ``_redact`` (given the
exception as a string, so a bot whose scrubber takes text only works) AND the cross-call entry
points ``bot.tg`` / ``bot.send_message`` at CALL time — never caching them. The
bot keeps thin module-level ``tg`` / ``send_message`` / … that delegate here, so
``bot.X`` resolves unchanged and stays patchable. (``send_message`` dispatches
through ``bot.tg``, and ``edit_message``'s fallback through ``bot.send_message`` —
the patchable surfaces, NOT ``self``.) The per-call knobs travel the same way,
as the reserved kwargs ``http_timeout`` / ``retries`` of ``bot.tg``, and only
when given — a wrapper or test double that takes none sees the payload alone.
The sleeps go through the ``time`` module, so a suite that patches
``time.sleep`` (via ``bot.time``) sees every wait.
"""
from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests

from tg_common.tg_files import retry_after_secs

_BACKOFFS = ("fixed", "exponential")

# answerCallbackQuery.text takes 0-200 characters (Bot API): a longer toast is a
# 400 the method would swallow, leaving the button spinning on the user's side.
_ACK_TEXT_LIMIT = 200

# deleteMessage on a message that is no longer there: nothing is left to delete.
_DELETE_GONE = "message to delete not found"


def error_description(e: BaseException) -> str:
    """The Bot API's own description of a refused call, out of the error the
    client raised for it (the HTTPError of a 4xx carries the reply): the
    ``description`` of the reply's JSON body, else the raw body text, else
    ``""``. An error without a reply — a network failure, a bug — has none.
    Never raises, so a handler can look for a marker in it without a guard:
    ``if "chat not found" in error_description(e): ...``."""
    reply = getattr(e, "response", None)
    if reply is None:
        return ""
    try:
        body = reply.json()
        if isinstance(body, dict) and body.get("description"):
            return str(body["description"])
    except Exception:
        pass
    try:
        return str(reply.text or "")
    except Exception:
        return ""


def _markup_rows(reply_markup: Any) -> int:
    """The inline-keyboard rows of a ``reply_markup``, 0 when it has none: a
    figure for a log line, so whatever the caller passed it never raises."""
    try:
        return len(reply_markup.get("inline_keyboard") or ())
    except Exception:
        return 0


@dataclass(frozen=True)
class Retry429:
    """How ``TgClient.call`` treats an HTTP 429: sleep the reply's
    ``parameters.retry_after`` — ``default`` when absent or malformed, never
    above ``cap`` nor below ``floor`` — and retry, at most ``max_retries``
    times per call on a budget of its own (a 429 does not consume a transient
    attempt). Once the budget is spent the 429 takes the normal status path:
    an ``HTTPError`` with ``raise_on_status``, the parsed body without."""
    max_retries: int
    cap: float
    floor: float = 0.0
    default: float = 1.0

    def wait(self, body: Any) -> float:
        return max(self.floor, retry_after_secs(body, default=self.default, cap=self.cap))


def _knobs(http_timeout: float | None, retries: int | None) -> dict[str, Any]:
    """The per-call transport kwargs to forward through ``bot.tg`` — only the
    ones given, so a wrapper (or a test double) that takes none sees the
    payload alone."""
    k: dict[str, Any] = {}
    if http_timeout is not None:
        k["http_timeout"] = http_timeout
    if retries is not None:
        k["retries"] = retries
    return k


class TgClient:
    def __init__(self, bot_ref: Callable[[], Any], *, default_timeout: float = 40,
                 transient_retries: int = 1, retry_backoff: float = 0.5,
                 backoff: str = "fixed", backoff_cap: float = 8.0,
                 on_429: Retry429 | None = None,
                 raise_on_status: bool = True) -> None:
        """``bot_ref()`` returns the live bot module (resolved per call → honours
        monkeypatch). ``transient_retries`` = extra attempts after the first on a
        5xx / connection / timeout / non-JSON-200 failure (0 disables); a 4xx
        always raises immediately. ``default_timeout`` is the HTTP timeout for
        ``session.post``; ``call(http_timeout=, retries=)`` overrides both for
        one call. ``retry_backoff`` is the pause between attempts — as is with
        ``backoff="fixed"``, doubled per attempt up to ``backoff_cap`` with
        ``"exponential"``. ``on_429`` adds a wait-and-retry on a 429 (see
        ``Retry429``); without it a 429 is a 4xx. ``raise_on_status=False``
        returns the parsed body of ANY status instead of raising (a body that is
        not JSON becomes ``{"ok": False, "description": "non-json response
        (status N)"}``), and then only network failures are retried or raised; a
        reply that is not ok is logged at WARNING ("message is not modified" and
        "message to delete not found" at INFO) and returned all the same."""
        if backoff not in _BACKOFFS:
            raise ValueError(f"backoff must be one of {_BACKOFFS}, not {backoff!r}")
        self._bot_ref = bot_ref
        self._default_timeout = default_timeout
        self._transient_retries = transient_retries
        self._retry_backoff = retry_backoff
        self._backoff = backoff
        self._backoff_cap = backoff_cap
        self._on_429 = on_429
        self._raise_on_status = raise_on_status

    def _delay(self, i: int) -> float:
        """The pause after transient attempt ``i`` (0-based) failed."""
        if self._backoff == "exponential":
            return min(self._retry_backoff * 2 ** i, self._backoff_cap)
        return self._retry_backoff

    def _flood_wait(self, b: Any, method: str, body: Any, used: int) -> None:
        assert self._on_429 is not None
        wait = self._on_429.wait(body)
        b.log.warning("tg %s: 429 flood, sleeping %.1fs then retrying (%d/%d)",
                      method, wait, used, self._on_429.max_retries)
        time.sleep(wait)

    def call(self, method: str, *, http_timeout: float | None = None,
             retries: int | None = None, **payload: Any) -> dict:
        """POST a Telegram method. Retries on a transient (5xx / connection /
        timeout / 200-with-non-JSON-body) failure with the configured backoff; a
        4xx is deterministic and raises immediately so the caller's fallback (e.g.
        parse_mode strip) can run. ``http_timeout`` and ``retries`` are reserved
        transport kwargs, never part of the JSON payload (no Bot API method takes
        fields of those names); ``None`` means the client's default.

        With ``raise_on_status=False`` no HTTP status raises or retries: the parsed
        body of any status (4xx and 5xx included) comes back as the dict it is, for
        the callers that judge a reply by ``.get("ok")``. An ``ok=false`` body
        leaves one log line (INFO for the benign "message is not modified" and
        "message to delete not found", WARNING for the rest, the description
        redacted); a 429 waits per ``on_429`` and
        retries while that budget lasts, then its body is returned like any other;
        a non-JSON page (a proxy / CDN error) degrades to ``{"ok": False,
        "description": "non-json response (status N)"}`` with a WARNING. A
        connection / timeout failure still retries and raises as above."""
        b = self._bot_ref()
        url = f"https://api.telegram.org/bot{b.TG_TOKEN}/{method}"
        timeout = self._default_timeout if http_timeout is None else http_timeout
        attempts = (self._transient_retries if retries is None else retries) + 1
        flood_left = self._on_429.max_retries if self._on_429 is not None else 0
        last: Exception | None = None
        i = 0
        while True:
            try:
                r = b._SESSION.post(url, json=payload, timeout=timeout)
                status = getattr(r, "status_code", None)
                if not self._raise_on_status:
                    try:
                        data = r.json()
                    except ValueError:
                        # A proxy / CDN error page is HTML, not JSON. Callers on
                        # this path judge replies by .get("ok") — give them that.
                        b.log.warning("tg %s: non-JSON response (status %s)", method, status)
                        return {"ok": False,
                                "description": f"non-json response (status {status})"}
                    if status == 429 and flood_left > 0:
                        flood_left -= 1
                        self._flood_wait(b, method, data,
                                         self._on_429.max_retries - flood_left)
                        continue
                    if isinstance(data, dict) and not data.get("ok"):
                        # The caller on this path judges the reply by .get("ok")
                        # and may drop a failure without a word: leave one line.
                        # The benign "message is not modified" of an unchanged
                        # edit is INFO (edit_message treats it so), and so is a
                        # message already gone when its deletion is asked
                        # (delete_message answers True); the rest WARNING.
                        desc = str(data.get("description") or data)
                        benign = "message is not modified" in desc or _DELETE_GONE in desc
                        note = b.log.info if benign else b.log.warning
                        note("tg %s: ok=false %s %.300s", method,
                             data.get("error_code", status), b._redact(desc))
                    return data
                if status == 429 and flood_left > 0:
                    try:
                        body = r.json()
                    except ValueError:
                        body = None
                    flood_left -= 1
                    self._flood_wait(b, method, body,
                                     self._on_429.max_retries - flood_left)
                    continue
                r.raise_for_status()
                return r.json()
            except requests.HTTPError as e:
                status = getattr(e.response, "status_code", None)
                if status is not None and status < 500:
                    raise  # 4xx — deterministic, no point retrying
                last, what = e, f"HTTP {status}"
            except (requests.ConnectionError, requests.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                    requests.exceptions.ContentDecodingError) as e:
                # A body cut or corrupted mid-transfer is network noise like a
                # dropped connection: retry it.
                last, what = e, type(e).__name__
            except requests.JSONDecodeError as e:
                # A 200 whose body isn't JSON (middlebox/proxy HTML) is
                # transient in nature — retry it like a 5xx.
                last, what = e, "non-JSON body"
            i += 1
            if i >= attempts:
                raise last
            delay = self._delay(i - 1)
            b.log.warning("tg %s transient (attempt %d/%d): %s, retry in %.1fs",
                          method, i, attempts, what, delay)
            time.sleep(delay)

    def send_message(self, chat_id: int, text: str, *,
                     reply_markup: dict[str, Any] | None = None,
                     reply_to: int | None = None,
                     entities: list[dict[str, Any]] | None = None,
                     http_timeout: float | None = None,
                     retries: int | None = None) -> dict:
        """sendMessage with HTML, truncation and preview off. ``entities`` (e.g. a
        server-side ``text_mention``) is authoritative — when given, parse_mode is
        dropped (you can't combine them), and entities that no longer fit a
        truncated text entirely are dropped (TG would 400 the whole send
        otherwise). ``reply_to`` links the message but still sends if the target
        is gone (allow_sending_without_reply). ``http_timeout`` / ``retries``
        ride through ``bot.tg`` to ``call`` for this send only."""
        b = self._bot_ref()
        truncated = b._truncate(text)
        payload: dict[str, Any] = {"chat_id": chat_id, "text": truncated,
                                   "disable_web_page_preview": True}
        if entities is not None:
            if truncated != text:
                # An entity reaching past the truncated end makes TG reject the
                # WHOLE send with a 400 (and the send path has no fallback).
                # Entity offsets and lengths are UTF-16 code units (Bot API), so
                # the cut text is measured the same way, not in code points.
                end_units = len(truncated.encode("utf-16-le")) // 2
                kept = [e for e in entities
                        if e.get("offset", 0) + e.get("length", 0) <= end_units]
                if len(kept) != len(entities):
                    b.log.warning("send_message: dropped %d/%d entities beyond "
                                  "the truncated text",
                                  len(entities) - len(kept), len(entities))
                payload["entities"] = kept
            else:
                payload["entities"] = entities
        else:
            payload["parse_mode"] = "HTML"
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_to is not None:
            payload["reply_to_message_id"] = reply_to
            payload["allow_sending_without_reply"] = True
        return b.tg("sendMessage", **payload, **_knobs(http_timeout, retries))

    def edit_message(self, chat_id: int, msg_id: int, text: str, *,
                     reply_markup: dict[str, Any] | None = None,
                     http_timeout: float | None = None,
                     retries: int | None = None) -> dict | None:
        """editMessageText with graceful handling. The reply of the edit comes
        back when it went through. ``None`` covers three outcomes the caller
        cannot tell apart by it, so it is no reason to send the text again: a
        benign "not modified" (nothing is logged), any other refusal (a WARNING
        with the API's description and the size of the edit: ``text-len``, the
        length of ``text`` as given, and ``markup-rows``, the rows of its inline
        keyboard) and a call or a fallback send that failed (an ERROR with the
        traceback; for the call it names the same sizes). A gone/uneditable
        target falls back to a fresh send_message, so the content still lands:
        the reply is then the one of the NEW message, an INFO line names the old
        one, and a caller that edits again must adopt the new ``message_id`` -
        with the old id every later edit would send one more message. The
        refusal is read through ``error_description``. ``http_timeout`` /
        ``retries`` apply to the edit AND the fallback send (a consumer that
        passes them must accept them in its ``send_message`` wrapper)."""
        b = self._bot_ref()
        knobs = _knobs(http_timeout, retries)
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": msg_id,
                                   "text": b._truncate(text), "parse_mode": "HTML",
                                   "disable_web_page_preview": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return b.tg("editMessageText", **payload, **knobs)
        except requests.HTTPError as e:
            body = error_description(e)
            if "message is not modified" in body:
                return None
            if ("message to edit not found" in body
                    or "message can't be edited" in body
                    or "MESSAGE_ID_INVALID" in body):
                try:
                    sent = b.send_message(chat_id, text, reply_markup=reply_markup, **knobs)
                except Exception:
                    b.log.exception("edit fallback send failed")
                    return None
                # The caller gets the reply of a NEW message: say so once, or a
                # caller that keeps the old id sends one more on every later edit.
                b.log.info("editMessageText: target gone, sent a new message (was msg=%s)", msg_id)
                return sent
            b.log.warning("editMessageText HTTPError: %s body=%s text-len=%d markup-rows=%s",
                          b._redact(str(e)), body[:300], len(text), _markup_rows(reply_markup))
            return None
        except Exception:
            b.log.exception("editMessageText unexpected error text-len=%d markup-rows=%s",
                            len(text), _markup_rows(reply_markup))
            return None

    def delete_message(self, chat_id: int, msg_id: int) -> bool:
        """deleteMessage, best-effort: is the message gone? True when this call
        deleted it or it was absent already ("message to delete not found" -
        nothing is left to delete). False, with a WARNING, when Telegram refuses
        (a bot may delete its own message for 48 hours only, anybody else's
        only as an admin) or the call fails; never raises. Both reply paths are
        read: the HTTPError of a raising client and the ``ok=false`` body of a
        client with ``raise_on_status=False``."""
        b = self._bot_ref()
        try:
            reply = b.tg("deleteMessage", chat_id=chat_id, message_id=msg_id)
        except Exception as e:
            why = error_description(e)
            if _DELETE_GONE in why:
                return True
            why = why or str(e)
        else:
            if isinstance(reply, dict):
                if reply.get("ok"):
                    return True
                why = str(reply.get("description") or reply)
                if _DELETE_GONE in why:
                    return True
            else:
                why = f"unexpected reply {reply!r}"
        b.log.warning("deleteMessage failed msg=%s: %.300s", msg_id, b._redact(why))
        return False

    def answer_callback(self, cb_id: str, text: str = "") -> None:
        """answerCallbackQuery, best-effort: a failure is logged (a refusal with
        the API's own description, read through ``error_description``) and never
        raised into the handler. ``text`` (the toast) is capped at the Bot API's 200
        characters — 199 code points plus an ellipsis — so an over-long toast
        arrives shortened instead of as a 400 that leaves the button spinning."""
        b = self._bot_ref()
        if isinstance(text, str) and len(text) > _ACK_TEXT_LIMIT:
            text = text[:_ACK_TEXT_LIMIT - 1] + "…"
        try:
            b.tg("answerCallbackQuery", callback_query_id=cb_id, text=text)
        except Exception as e:
            # The status line of an HTTPError is the same for every 400: the API's
            # description tells a stale button press from any other refusal.
            why = error_description(e)
            shown = f"{e} body={why[:300]}" if why else str(e)
            b.log.warning("answerCallbackQuery failed: %s", b._redact(shown))

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        """sendChatAction, best-effort: the "typing…" / "uploading…" hint is
        cosmetic, so a failure is logged at debug (with the traceback) and
        never raised into the handler."""
        b = self._bot_ref()
        try:
            b.tg("sendChatAction", chat_id=chat_id, action=action)
        except Exception:
            b.log.debug("sendChatAction failed", exc_info=True)

    def resolve_chat_name(self, cid: int) -> str:
        """getChat → a display name: first name, last name and @username of a
        user, the title of a group or channel (a private chat has none);
        empty on a not-ok reply or a transport error (logged at debug)."""
        b = self._bot_ref()
        try:
            r = b.tg("getChat", chat_id=cid)
            if r.get("ok"):
                c = r.get("result") or {}
                parts = []
                if c.get("first_name"):
                    parts.append(c["first_name"])
                if c.get("last_name"):
                    parts.append(c["last_name"])
                if c.get("username"):
                    parts.append(f"@{c['username']}")
                if c.get("title"):
                    parts.append(c["title"])
                return " ".join(parts).strip()
        except Exception as e:
            b.log.debug("resolve_chat_name(%s) failed: %s", cid, b._redact(str(e)))
        return ""
