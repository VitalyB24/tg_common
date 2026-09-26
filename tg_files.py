"""File transfer over the Bot API: multipart uploads (``sendDocument``,
``sendPhoto``, …) and downloads via ``getFile``.

The text transport is ``tg_client`` (its retry, 429 and timeout policy set
per consumer); the multipart edge was the same POST in every bot. ``upload``
returns the parsed Telegram reply and lets the caller keep its contract on
top of it: return a bool, return the reply or None, or
raise on an HTTP error.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable

import requests

TELEGRAM_API = "https://api.telegram.org"


def upload(session, token: str, method: str, field: str, file, *, chat_id,
           caption: str | None = None, caption_limit: int = 1024,
           truncate: Callable[[str, int], str] | None = None,
           parse_mode: str = "HTML", extra_form: dict | None = None,
           http_timeout: float = 60, transient_retries: int = 0,
           retry_backoff: float = 0.5, raise_for_status: bool = False) -> dict:
    """POST ``file`` — a ``(filename, bytes_or_fileobj, content_type)`` tuple as
    ``requests`` takes it — as multipart field ``field`` of Bot-API ``method``.

    A caption is cut to ``caption_limit`` (``truncate(text, limit)`` when
    given, so the cut stays HTML-safe; a plain slice otherwise) and sent with
    ``parse_mode``. ``extra_form`` adds fields such as a JSON ``reply_markup``.

    Returns the parsed JSON reply; a body that is not JSON degrades to
    ``{"ok": False, "description": "non-json response (status N)"}``. With
    ``raise_for_status`` an HTTP 4xx raises ``requests.HTTPError`` at once,
    while a 5xx, a connection error or a timeout is retried
    ``transient_retries`` times (``retry_backoff`` × attempt seconds apart)
    before the last exception is re-raised. Pass ``bytes`` (not a file object)
    when retries are on: a file object cannot be re-read on the second try."""
    form: dict = {"chat_id": str(chat_id)}
    if caption:
        form["caption"] = truncate(caption, caption_limit) if truncate else caption[:caption_limit]
        form["parse_mode"] = parse_mode
    if extra_form:
        form.update(extra_form)
    url = f"{TELEGRAM_API}/bot{token}/{method}"
    attempts = transient_retries + 1
    last: Exception | None = None
    for i in range(attempts):
        try:
            r = session.post(url, data=form, files={field: file}, timeout=http_timeout)
            if raise_for_status:
                r.raise_for_status()
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status is not None and status < 500:
                raise  # 4xx — deterministic, no point retrying
            last = e
        except (requests.ConnectionError, requests.Timeout,
                requests.exceptions.ChunkedEncodingError,
                requests.exceptions.ContentDecodingError) as e:
            last = e
        else:
            try:
                return r.json()
            except ValueError:
                return {"ok": False, "description":
                        f"non-json response (status {getattr(r, 'status_code', '?')})"}
        if i + 1 < attempts:
            time.sleep(retry_backoff * (i + 1))
    assert last is not None
    raise last


def reply_markup_form(reply_markup: dict | None) -> dict:
    """The ``extra_form`` entry for an inline keyboard on a multipart send
    (multipart fields are strings, so the markup travels as JSON)."""
    return {"reply_markup": json.dumps(reply_markup)} if reply_markup is not None else {}


def resolve_file_path(tg_call: Callable[..., dict], file_id: str) -> str | None:
    """``getFile`` → the server-side ``file_path`` of ``file_id``, or None when
    Telegram did not return one (or the call was not ok)."""
    r = tg_call("getFile", file_id=file_id)
    if not r.get("ok", True):
        return None
    return (r.get("result") or {}).get("file_path") or None


def file_url(token: str, file_path: str) -> str:
    """The download URL of a ``getFile`` result."""
    return f"{TELEGRAM_API}/file/bot{token}/{file_path}"


def download_bytes(session, token: str, file_id: str, *, tg_call: Callable[..., dict],
                   http_timeout: float = 40) -> bytes | None:
    """Fetch a Telegram file into memory: ``getFile`` through the bot's own
    ``tg_call``, then a GET of the file URL. None when the file has no path;
    HTTP and network errors propagate for the caller to log. ``getFile`` serves
    files up to 20 MB."""
    fp = resolve_file_path(tg_call, file_id)
    if not fp:
        return None
    resp = session.get(file_url(token, fp), timeout=http_timeout)
    resp.raise_for_status()
    return resp.content


def retry_after_secs(reply, *, default: float = 1.0, cap: float = 60.0) -> float:
    """The ``parameters.retry_after`` of a 429 reply (a dict or its JSON text),
    clamped to ``[0, cap]`` so a bogus huge value cannot wedge a worker;
    ``default`` when absent or malformed."""
    try:
        data = json.loads(reply) if isinstance(reply, (str, bytes)) else reply
        ra = float((data.get("parameters") or {}).get("retry_after"))
    except Exception:
        return default
    return max(0.0, min(ra, cap))
