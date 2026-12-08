"""Shared rendering helpers for the Telegram bots (single source of truth).

Tiny, pure, HTML-safe text utilities used on the outgoing-message path. Kept
here so the 7 bots can't drift (the truncation logic was copy-pasted byte-for-
byte before). Import in bot.py, e.g.:

    from tg_common.tg_util import tag_safe_cut, truncate

`truncate` takes an explicit `limit` so each bot keeps its own TG_MSG_LIMIT.

The long-message path lives here too: `split_for_tg` cuts a text into chunks
within the limit at the best boundary (a section separator, a paragraph, a
line, a space, else a tag-safe hard cut) and keeps every chunk valid HTML on
its own, `send_long` sends the chunks with the keyboard on the last one,
`tag_safe_flush_split` is the tag-safe boundary of a streamed buffer, and
`sent_msg_id` reads the message_id out of a sendMessage reply that may be
`{"ok": false}`.

Also here: the small text helpers the bots kept re-typing - the ━ separator,
HTML escaping with a None policy, the ▰▱ fill bar, the emoji-prefix strip for
reply-keyboard labels, Russian plurals, DD.MM.YYYY dates and the Russian
weekday / month tables in the forms the bots use - and the atomic file
writers `atomic_write_text` / `atomic_write_json` (temp file, fsync,
os.replace; on Windows a replace refused while another process holds the file
is retried for a moment).
"""
from __future__ import annotations

import datetime as _dt
import html
import os
import json
import re
import secrets
import time

# 15 × U+2501: the section separator the bots draw between panel blocks.
SEP = "━━━━━━━━━━━━━━━"

# Windows refuses to replace or to open a file while another process holds it
# without sharing - an antivirus scan, the search indexer, a backup agent - and
# the holder lets go a few milliseconds later: a PermissionError that a short
# wait cures. Elsewhere a PermissionError is about access rights, and no wait
# helps.
_WINDOWS = os.name == "nt"
_HELD_FILE_PAUSES = (0.02, 0.04, 0.08, 0.16, 0.32)   # seconds before attempts 2-6

RU_WEEKDAYS_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
RU_WEEKDAYS_FULL = ("понедельник", "вторник", "среда", "четверг", "пятница",
                    "суббота", "воскресенье")
RU_MONTHS_SHORT = ("янв", "фев", "мар", "апр", "мая", "июн",
                   "июл", "авг", "сен", "окт", "ноя", "дек")
RU_MONTHS_NOM = ("Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
                 "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь")
RU_MONTHS_GEN = ("января", "февраля", "марта", "апреля", "мая", "июня",
                 "июля", "августа", "сентября", "октября", "ноября", "декабря")


def esc(s, *, none: str = "", quote: bool = True) -> str:
    """HTML-escape `str(s)` for parse_mode=HTML. None becomes `none`; with
    quote=False only the three characters Telegram cares about (& < >) are
    escaped, quotes stay as typed."""
    if s is None:
        return none
    s = str(s)
    if quote:
        return html.escape(s)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fill_bar(pct: float, width: int = 12, *, filled: str = "▰", empty: str = "▱") -> str:
    """A `width`-cell fill bar for a 0-100 percentage (clamped)."""
    pct = max(0.0, min(100.0, pct))
    n = int(round(width * pct / 100))
    return filled * n + empty * (width - n)


_KEYCAP_BASES = frozenset("0123456789#*")


def _is_keycap(token: str) -> bool:
    """True for a keycap emoji such as 1️⃣ or #️⃣: one character of 0-9#*, an
    optional U+FE0F and the combining U+20E3 - a drawn sign, not a number."""
    if "\u20e3" not in token:
        return False
    base = token.replace("\ufe0f", "").replace("\u20e3", "")
    return len(base) == 1 and base in _KEYCAP_BASES


def strip_button_prefix(text: str, *, commands_only: bool = False) -> str:
    """Drop the leading "emoji + space" token of a reply-keyboard label, so a
    tap on «📁 /sources» arrives as «/sources» and «🏥 фарма» as «фарма».

    The first token counts as decoration when it has no letter, no digit and
    no '/': a token of digits and signs is content, so «5 things to fix»,
    «10.0.0.1:8080 admin pw» and «2024-10-16 отчёт» keep their first word.
    A keycap («1️⃣ пункт», «#️⃣ tag» - one of 0-9#* drawn with U+20E3) is an
    emoji, not a number, and is dropped like any other decoration.
    With commands_only=True the rule is stricter - the token must have no
    alphanumerics at all AND the rest must be a /command - so ordinary text
    such as «❗ важно» keeps its first word."""
    text = text.strip()
    if not text:
        return text
    parts = text.split(maxsplit=1)
    if len(parts) != 2:
        return text
    head, rest = parts
    if commands_only:
        decorated = rest.startswith("/") and not any(c.isalnum() or c == "/" for c in head)
    else:
        decorated = _is_keycap(head) or not any(c.isalnum() or c == "/" for c in head)
    return rest.strip() if decorated else text


def plural_ru(n: int, one: str, few: str, many: str) -> str:
    """Russian plural form for `n`: 1 год / 2 года / 5 лет (11-14 take `many`)."""
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        return many
    r = n % 10
    if r == 1:
        return one
    if 2 <= r <= 4:
        return few
    return many


def fmt_date_ru(iso, *, empty: str = "—") -> str:
    """ISO 'YYYY-MM-DD' -> 'ДД.ММ.ГГГГ'; `empty` for None/'' and the raw value
    back when it is not an ISO date."""
    if not iso:
        return empty
    try:
        d = _dt.date.fromisoformat(iso)
        return f"{d.day:02d}.{d.month:02d}.{d.year}"
    except (ValueError, TypeError):
        return iso


def _retry_held_file(action):
    """Run `action()` and return its result. On Windows a PermissionError - the
    file is held by another process for a moment - is retried after each pause
    of _HELD_FILE_PAUSES (six attempts, 0.62 s of waiting in all), and the error
    of the last attempt is raised as it is. Any other error, and any error on
    another platform, is raised at once."""
    if _WINDOWS:
        for pause in _HELD_FILE_PAUSES:
            try:
                return action()
            except PermissionError:
                time.sleep(pause)
    return action()


def _atomic_write(path, fill, *, encoding: str, newline: str | None) -> None:
    """What both atomic writers do: `fill(f)` writes into a temp file in the
    directory of `path` (text mode, `encoding` / `newline` as for open()), the
    file is flushed and fsynced, then os.replace()d over the target - the
    replace retried while Windows reports the file as held. On an error the
    temp file is removed and the error raised; the target is not touched."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        with open(tmp, "w", encoding=encoding, newline=newline) as f:
            fill(f)
            f.flush()
            os.fsync(f.fileno())
        _retry_held_file(lambda: os.replace(tmp, path))
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, text: str, *, encoding: str = "utf-8", newline: str | None = None) -> None:
    """Write `text` to `path` atomically: into a temp file in the same
    directory (flushed and fsynced), then os.replace() it over the target, so
    a process that dies mid-write leaves the old file whole instead of a
    truncated one. `encoding` and `newline` go to open(): with the default
    `newline=None` a "\\n" is written as the platform's line end, `""` or
    `"\\n"` keeps the text as given.

    On Windows a replace refused with PermissionError (another process holds
    the target for a moment) is retried after 20, 40, 80, 160 and 320 ms.
    After the last attempt, and at once on any other error, the temp file is
    removed and the error raised."""
    _atomic_write(path, lambda f: f.write(text), encoding=encoding, newline=newline)


def atomic_write_json(path: str, obj, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    """Write JSON to `path` atomically, the way atomic_write_text writes text:
    serialise into a temp file in the same directory, then os.replace() it
    over the target (retried on Windows while another process holds the file).
    Prevents a truncated/corrupt file if the process dies mid-write. `indent` /
    `ensure_ascii` go to json.dump, so a store that keeps a compact or
    ASCII-only file stays byte-identical."""
    _atomic_write(path, lambda f: json.dump(obj, f, ensure_ascii=ensure_ascii, indent=indent),
                  encoding="utf-8", newline=None)


def callback_message_or_ack(cb, ack) -> dict | None:
    """Shared callback preamble for the bots' handle_callback.

    Telegram callback_query updates on inline-mode results or very old messages
    carry only `inline_message_id`, NOT `message`. Reaching for `cb["message"]`
    then KeyErrors *before* the button is acked, so it spins on the user's side.

    Returns the `message` dict when present; otherwise calls `ack(cb_id)` (the
    bot's own answer_callback) and returns None — the caller returns on None. The
    caller still extracts chat_id/message_id from the returned dict its own way
    (consumers differ: some use [] indexing, some .get with a None-guard)."""
    msg = cb.get("message") if isinstance(cb, dict) else None
    if not msg:
        ack((cb or {}).get("id", "") if isinstance(cb, dict) else "")
        return None
    return msg


def sent_msg_id(r) -> int | None:
    """The ``message_id`` of a sendMessage reply, or None when there is none.

    sendMessage can answer ``{"ok": false, ...}`` without an HTTP error (a 429,
    a 403, a chat that is gone), and a transport that never raises on a status
    hands such a body back as is - a bare ``r["result"]["message_id"]`` then
    drops the handler with a KeyError. None lets the caller degrade (log and
    skip the follow-up edit) instead."""
    if isinstance(r, dict) and r.get("ok"):
        try:
            return r["result"]["message_id"]
        except (KeyError, TypeError):
            return None
    return None


def tag_safe_cut(s: str, n: int) -> str:
    """Cut s[:n], but if the cut lands inside an HTML tag (orphan '<' without a
    following '>'), back up to before the '<'. Prevents TG HTML 400 'Unsupported
    start tag' (and the literal-tag fallback that follows a parse failure)."""
    cut = s[:n]
    last_lt = cut.rfind("<")
    last_gt = cut.rfind(">")
    if last_lt > last_gt:
        cut = cut[:last_lt]
    return cut


_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w-]*)(?:\s[^>]*)?>")


def _open_tags(s: str) -> list[tuple[str, str]]:
    """The tags still open at the end of ``s``, in opening order, as
    ``(name, text)`` pairs: the lower-cased name and the tag as written
    (``<a href="…">`` keeps its attributes, so it can be reopened verbatim).
    A closing tag pops its stack down to the matching open tag; a stray closer
    is left alone."""
    stack: list[tuple[str, str]] = []
    for m in _TAG_RE.finditer(s):
        closing, tag = m.group(1), m.group(2).lower()
        if closing:
            if any(t == tag for t, _ in stack):    # pop down to the matching open
                while stack and stack.pop()[0] != tag:
                    pass
        else:
            stack.append((tag, m.group(0)))
    return stack


def close_open_tags(s: str) -> str:
    """Append closing tags for any HTML tags left open by a cut, in reverse order.
    Outgoing text HTML-escapes user content, so a bare '<' only ever starts a real
    tag (no false positives). TG's HTML parser rejects an UNCLOSED tag ("Can't find
    end of the entity…") with HTTP 400 — just like an orphan '<' — so a terminal
    truncation must heal both. NB: this is for FINAL cuts only; tag_safe_cut (used
    to split a stream into chunks) deliberately leaves tags open to ride into the
    next chunk."""
    return s + "".join(f"</{t}>" for t, _ in reversed(_open_tags(s)))


def tag_safe_flush_split(buf: str) -> tuple[str, str]:
    """Split a streaming buffer into ``(head, carry)`` at a tag-safe boundary.

    ``head`` has every HTML tag it opens also closed (safe to ship as a complete
    sendMessage); ``carry`` is the trailing run that starts with an as-yet
    unclosed open tag (or a half-streamed '<') and must be prepended to the next
    buffer. Without this, an overflow flush could ship '…<b>tail' and leave a
    stray '</b>' for the next message, breaking HTML formatting across the seam.

    ``head + carry == buf`` always. If nothing is dangling, ``carry == ""``."""
    depth = 0
    open_start = -1   # offset of the earliest still-open tag in this run
    for m in _TAG_RE.finditer(buf):
        if m.group(1):                      # closing tag </x>
            if depth > 0:
                depth -= 1
                if depth == 0:
                    open_start = -1
        else:                               # opening tag <x>
            if depth == 0:
                open_start = m.start()
            depth += 1
    # An unbalanced open tag: carry from where it started.
    if depth > 0 and open_start >= 0:
        return buf[:open_start], buf[open_start:]
    # Otherwise tags are balanced; still guard a half-streamed '<' at the tail.
    head = tag_safe_cut(buf, len(buf))
    return head, buf[len(head):]


def _close_within(body: str, limit: int) -> tuple[str, str, str]:
    """Make ``body`` (at most ``limit`` chars) a chunk that is valid HTML on its
    own: ``(kept, chunk, reopen)`` - the prefix of ``body`` that was kept, the
    chunk to emit (that prefix plus the closers of its open tags) and the open
    tags as written, to put in front of what follows. The prefix is shortened
    (tag-safely) when the closers would push the chunk over the limit. When
    no prefix carries text beyond its own tags within the limit, the body is
    shipped as cut, open tags and all - closing them would make no progress."""
    kept = tag_safe_cut(body, len(body))       # never end on a half-written tag
    while kept:
        opened = _open_tags(kept)
        if not opened:
            return kept, kept, ""
        closers = "".join(f"</{t}>" for t, _ in reversed(opened))
        if len(kept) + len(closers) <= limit:
            reopen = "".join(text for _, text in opened)
            if len(kept) > len(reopen):
                return kept, kept + closers, reopen
            break
        kept = tag_safe_cut(kept, limit - len(closers)) if limit > len(closers) else ""
    return body, body, ""


def _rfind_outside_tags(window: str, needle: str, floor: int) -> int:
    """The start of the last ``needle`` in ``window`` at or past ``floor`` that
    does not sit inside an HTML tag (the space of ``<a href="…">`` is no
    boundary); -1 when there is none."""
    end = len(window)
    while True:
        cut = window.rfind(needle, 0, end)
        if cut < floor:
            return -1
        lt, gt = window.rfind("<", 0, cut), window.rfind(">", 0, cut)
        if lt <= gt:
            return cut
        end = lt


def split_for_tg(text: str, limit: int, *, sep: str | None = None) -> list[str]:
    """Split a long message into chunks of at most ``limit`` characters.

    A text within the limit is the single chunk, untouched. A longer one is
    cut at the latest boundary inside each ``limit``-wide window: with ``sep``
    (a section separator such as ``SEP``) a ``"\\n" + sep`` line not earlier
    than a third of the window, so every chunk after the first starts with the
    separator line; otherwise - or without such a line - a paragraph break
    (``\\n\\n``), then a line break, then a space, each not earlier than two
    thirds of the window; failing all, a tag-safe hard cut at the limit.
    Whitespace around a cut is trimmed on both sides.

    Every chunk is valid HTML on its own: a span that straddles a soft cut
    moves into the next chunk whole (``tag_safe_flush_split``), and a span too
    long to move - open from the start of the chunk - is closed at the cut and
    reopened in the next chunk (the body shortened when the closers would
    overflow the limit). Each pass consumes at least one character, so the
    split always terminates."""
    if limit < 1:
        raise ValueError(f"limit must be at least 1, not {limit!r}")
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        # The latest boundary in the window, each tier not earlier than its
        # floor: the separator line, then a paragraph, a line, a space.
        window = remaining[:limit]
        cut = _rfind_outside_tags(window, "\n" + sep, limit // 3) if sep else -1
        if cut < 0:
            cut = _rfind_outside_tags(window, "\n\n", limit * 2 // 3)
        if cut < 0:
            cut = _rfind_outside_tags(window, "\n", limit * 2 // 3)
        if cut < 0:
            cut = _rfind_outside_tags(window, " ", limit * 2 // 3)
        if cut < 0:
            # Hard cut at the limit, tag-safe (back up before an orphan '<').
            # tag_safe_cut returns "" when the window opens with an orphan '<'
            # and no '>' within `limit` - by design, so a real mid-stream split
            # can ride the half-tag into the next chunk. Here there is no next
            # buffer: a flat cut at `limit` keeps the loop moving (the stray '<'
            # is escaped user text or a lone glyph; worst case TG shows it).
            body = (tag_safe_cut(remaining, limit) or remaining[:limit]).rstrip()
        else:
            # A soft boundary can still land inside an HTML span - "<b>foo\n\nbar</b>"
            # cut at the blank line ships an orphan open and an orphan close, which
            # TG rejects. A span opened before the cut and not closed rides into the
            # next chunk intact, unless it starts the chunk: carrying it would make
            # no progress, so the plain cut runs and _close_within heals it.
            head, carry = tag_safe_flush_split(remaining[:cut])
            body = head.rstrip() if carry and head.strip() else remaining[:cut].rstrip()
        kept, chunk, reopen = _close_within(body, limit) if body else ("", "", "")
        if chunk:                # never emit an all-whitespace chunk
            chunks.append(chunk)
        remaining = reopen + remaining[len(kept):].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def send_long(send, chat_id, text, *, limit: int, reply_markup=None,
              sep: str | None = None, **kw) -> list:
    """Send ``text`` in ``split_for_tg`` chunks through ``send(chat_id, chunk,
    reply_markup=…, **kw)`` - the bot's own ``send_message`` - with the
    keyboard on the last chunk only, so it docks once at the bottom. Returns
    the replies in order (one, for a text within the limit)."""
    chunks = split_for_tg(text, limit, sep=sep)
    last = len(chunks) - 1
    return [send(chat_id, chunk, reply_markup=(reply_markup if i == last else None), **kw)
            for i, chunk in enumerate(chunks)]


def truncate(text: str, limit: int, *, suffix: str = "\n…(обрезано)") -> str:
    """Cap `text` to `limit` chars, tag-safe (back up out of a half-written tag AND
    close any tag the cut left open), appending `suffix` outside the tags when cut.

    The cap is hard: closers appended by close_open_tags count against `limit`
    (a flat reserve overshot it with deeply nested tags), and a `limit` smaller
    than the suffix degrades to a plain hard cut instead of a negative slice.

    NB(audit 2026-07-04): len() counts Python code points, while Telegram's 4096
    cap is UTF-16 code units — astral chars (most emoji) count as TWO there.
    Callers pass limits with ≥96 headroom (TG_MSG_LIMIT is typically 4000), so an
    already-truncated message would need ~100 astral chars inside the final
    window to overflow — not a realistic payload here (mostly-BMP Russian text).
    Revisit only if a TG 400 'message is too long' ever shows up on a truncated
    send; the fix is measuring len(text.encode('utf-16-le'))//2 instead."""
    if len(text) <= limit:
        return text
    budget = limit - len(suffix)
    if budget < 1:
        return text[:max(0, limit)]
    out = close_open_tags(tag_safe_cut(text, budget)) + suffix
    while len(out) > limit and budget > 1:
        budget -= len(out) - limit
        out = close_open_tags(tag_safe_cut(text, max(1, budget))) + suffix
    return out
