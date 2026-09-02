"""Shared Telegram outbound transport (single source of truth).

Several bots carry a byte-identical Bot-API call layer: a JSON ``tg()`` POST with
a 2-attempt transient-retry policy, a thin ``send_message``, an ``edit_message``
with a not-modified→None / not-found→send fallback, ``answer_callback`` and
``resolve_chat_name``. ``TgClient`` is that layer, extracted once.

USED BY the consumers whose transport is GENUINELY identical; a consumer may
also adopt it partially — tg/send/answer from here, its own edit/resolve where
MESSAGE_ID_INVALID or group-title handling needs custom logic. A consumer with
*load-bearing* divergence deliberately keeps its own transport rather than be
forced through a flag for every difference (that would be parameter-sprawl,
not simplification). Divergences seen so far:
  * a live-stream sender — message splitting, media groups, exponential/429
    retry, and NO edit→send fallback (it edits a live bubble).
  * a high-volume broadcaster — send_message does 429 flood-control plus a
    parse_mode-strip retry and returns None on failure (its resilience lives in
    send, not tg).
  * an unattended runner — tg() never raises: a 429 flood-retry ladder, and
    non-JSON (a proxy 502 HTML page) degraded to {ok:False} so callers judge by
    r.get("ok").
  * a long-job driver — threads a per-call HTTP timeout into send/edit so a
    Telegram outage cannot stall the thread draining a subprocess's stdout.

MONKEYPATCH CONTRACT (load-bearing): the per-bot test suites patch ``bot._SESSION``
/ ``bot.tg`` / ``bot.send_message`` and expect every cross-call to honour the
patch. So a TgClient is bound to the bot MODULE via ``bot_ref()`` and resolves
``bot.TG_TOKEN`` / ``_SESSION`` / ``_truncate`` / ``log`` AND the cross-call entry
points ``bot.tg`` / ``bot.send_message`` at CALL time — never caching them. The
bot keeps thin module-level ``tg`` / ``send_message`` / … that delegate here, so
``bot.X`` resolves unchanged and stays patchable. (``send_message`` dispatches
through ``bot.tg``, and ``edit_message``'s fallback through ``bot.send_message`` —
the patchable surfaces, NOT ``self``.)
"""
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import requests


class TgClient:
    def __init__(self, bot_ref: Callable[[], Any], *, default_timeout: float = 40,
                 transient_retries: int = 1, retry_backoff: float = 0.5) -> None:
        """``bot_ref()`` returns the live bot module (resolved per call → honours
        monkeypatch). ``transient_retries`` = extra attempts after the first on a
        5xx / connection / timeout / non-JSON-200 failure (0 disables); a 4xx
        always raises immediately. ``default_timeout`` is the HTTP timeout for
        ``session.post``."""
        self._bot_ref = bot_ref
        self._default_timeout = default_timeout
        self._transient_retries = transient_retries
        self._retry_backoff = retry_backoff

    def call(self, method: str, **payload: Any) -> dict:
        """POST a Telegram method. Retries on a transient (5xx / connection /
        timeout / 200-with-non-JSON-body) failure with a fixed backoff; a 4xx is
        deterministic and raises immediately so the caller's fallback (e.g.
        parse_mode strip) can run."""
        b = self._bot_ref()
        url = f"https://api.telegram.org/bot{b.TG_TOKEN}/{method}"
        attempts = self._transient_retries + 1
        last: Exception | None = None
        for i in range(attempts):
            try:
                r = b._SESSION.post(url, json=payload, timeout=self._default_timeout)
                r.raise_for_status()
                return r.json()
            except requests.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status is not None and status < 500:
                    raise  # 4xx — deterministic, no point retrying
                last = e
            except (requests.ConnectionError, requests.Timeout) as e:
                last = e
            except requests.JSONDecodeError as e:
                # A 200 whose body isn't JSON (middlebox/proxy HTML) is
                # transient in nature — retry it like a 5xx.
                last = e
            if i + 1 < attempts:
                time.sleep(self._retry_backoff)
        assert last is not None
        raise last

    def send_message(self, chat_id: int, text: str, *,
                     reply_markup: dict[str, Any] | None = None,
                     reply_to: int | None = None,
                     entities: list[dict[str, Any]] | None = None) -> dict:
        """sendMessage with HTML, truncation and preview off. ``entities`` (e.g. a
        server-side ``text_mention``) is authoritative — when given, parse_mode is
        dropped (you can't combine them), and entities that no longer fit a
        truncated text entirely are dropped (TG would 400 the whole send
        otherwise). ``reply_to`` links the message but still sends if the target
        is gone (allow_sending_without_reply)."""
        b = self._bot_ref()
        truncated = b._truncate(text)
        payload: dict[str, Any] = {"chat_id": chat_id, "text": truncated,
                                   "disable_web_page_preview": True}
        if entities is not None:
            if truncated != text:
                # An entity reaching past the truncated end makes TG reject the
                # WHOLE send with a 400 (and the send path has no fallback).
                kept = [e for e in entities
                        if e.get("offset", 0) + e.get("length", 0) <= len(truncated)]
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
        return b.tg("sendMessage", **payload)

    def edit_message(self, chat_id: int, msg_id: int, text: str, *,
                     reply_markup: dict[str, Any] | None = None) -> dict | None:
        """editMessageText with graceful handling: a benign "not modified" → None;
        a gone/uneditable target → fall back to a fresh send_message (so the content
        still lands); any other HTTPError → warn + None."""
        b = self._bot_ref()
        payload: dict[str, Any] = {"chat_id": chat_id, "message_id": msg_id,
                                   "text": b._truncate(text), "parse_mode": "HTML",
                                   "disable_web_page_preview": True}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            return b.tg("editMessageText", **payload)
        except requests.HTTPError as e:
            body = ""
            try:
                body = e.response.text if e.response is not None else ""
            except Exception:
                pass
            if "message is not modified" in body:
                return None
            if ("message to edit not found" in body
                    or "message can't be edited" in body):
                try:
                    return b.send_message(chat_id, text, reply_markup=reply_markup)
                except Exception:
                    b.log.exception("edit fallback send failed")
                    return None
            b.log.warning("editMessageText HTTPError: %s body=%s",
                          b._redact(e), body[:300])
            return None
        except Exception:
            b.log.exception("editMessageText unexpected error")
            return None

    def answer_callback(self, cb_id: str, text: str = "") -> None:
        b = self._bot_ref()
        try:
            b.tg("answerCallbackQuery", callback_query_id=cb_id, text=text)
        except Exception as e:
            b.log.warning("answerCallbackQuery failed: %s", b._redact(e))

    def resolve_chat_name(self, cid: int) -> str:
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
                return " ".join(parts).strip()
        except Exception as e:
            b.log.debug("resolve_chat_name(%s) failed: %s", cid, b._redact(e))
        return ""
