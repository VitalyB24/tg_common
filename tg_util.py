"""Shared rendering helpers for the Telegram bots (single source of truth).

Tiny, pure, HTML-safe text utilities used on the outgoing-message path. Kept
here so the 7 bots can't drift (the truncation logic was copy-pasted byte-for-
byte before). Import in bot.py, e.g.:

    from tg_common.tg_util import tag_safe_cut, truncate

`truncate` takes an explicit `limit` so each bot keeps its own TG_MSG_LIMIT.

Also here: the small text helpers the bots kept re-typing - the ━ separator,
HTML escaping with a None policy, the ▰▱ fill bar, the emoji-prefix strip for
reply-keyboard labels, Russian plurals, DD.MM.YYYY dates and the Russian
weekday / month tables in the forms the bots use.
"""
from __future__ import annotations

import datetime as _dt
import html
import os
import json
import re
import secrets

# 15 × U+2501: the section separator the bots draw between panel blocks.
SEP = "━━━━━━━━━━━━━━━"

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


def strip_button_prefix(text: str, *, commands_only: bool = False) -> str:
    """Drop the leading "emoji + space" token of a reply-keyboard label, so a
    tap on «📁 /sources» arrives as «/sources» and «🏥 фарма» as «фарма».

    The first token counts as decoration when it has no letter and no '/'.
    With commands_only=True the rule is stricter - the token must have no
    alphanumerics at all AND the rest must be a /command - so ordinary text
    such as «5 things to fix» or «❗ важно» keeps its first word."""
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
        decorated = not any(c.isalpha() or c == "/" for c in head)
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


def atomic_write_json(path: str, obj, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    """Write JSON to `path` atomically: serialise to a temp file in the same
    directory, then os.replace() it over the target. Prevents a truncated/corrupt
    file if the process dies mid-write. `indent` / `ensure_ascii` go to json.dump,
    so a store that keeps a compact or ASCII-only file stays byte-identical."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    tmp = os.path.join(d, f".{os.path.basename(path)}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=ensure_ascii, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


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


def close_open_tags(s: str) -> str:
    """Append closing tags for any HTML tags left open by a cut, in reverse order.
    Outgoing text HTML-escapes user content, so a bare '<' only ever starts a real
    tag (no false positives). TG's HTML parser rejects an UNCLOSED tag ("Can't find
    end of the entity…") with HTTP 400 — just like an orphan '<' — so a terminal
    truncation must heal both. NB: this is for FINAL cuts only; tag_safe_cut (used
    to split a stream into chunks) deliberately leaves tags open to ride into the
    next chunk."""
    stack: list[str] = []
    for m in _TAG_RE.finditer(s):
        closing, tag = m.group(1), m.group(2).lower()
        if closing:
            if tag in stack:                       # pop down to the matching open
                while stack and stack.pop() != tag:
                    pass
        else:
            stack.append(tag)
    return s + "".join(f"</{t}>" for t in reversed(stack))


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
