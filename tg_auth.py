"""Shared auth-by-code module for Telegram bots.

On top of an ENV-based chat_id whitelist, allows new chat_ids to authenticate
themselves via "/auth <code>". Successful auths are persisted to a JSON file
so they survive bot restarts.

Wrong codes are answered with silence and increment a per-chat counter; after
MAX_AUTH_ATTEMPTS failures within AUTH_BLOCK_SECONDS the chat is silently
blocked for AUTH_BLOCK_SECONDS. The bot never reveals to a stranger that the
/auth feature exists.

Typical usage in handle_message:

    if not AUTH.is_authorized(chat_id):
        reply = AUTH.try_auth(chat_id, raw_text)
        if reply:
            send_message(chat_id, reply)
        else:
            # Never log the /auth argument: a denied text here can be an
            # almost-right (or right-but-still-locked) code, and bot.log ships to
            # a cloud backup. Mask it (every consumer does).
            logged = "/auth ***" if raw_text.startswith("/auth") else raw_text
            log.warning("Denied chat_id=%s text=%r", chat_id, logged)
        return

The prefix mask above covers the exact command only. The right code typed any
other way - bare, as "auth <code>" or "/Auth <code>", inside a sentence, or
carried by the repr of a whole update in another log line - is masked by
value: give the bot's redactor log_redact.mask_value as its `extra`, and
every log record is scrubbed of the code as typed and as %r spells it:

    _redact = make_redactor(TG_TOKEN, extra=mask_value(lambda: AUTH_CODE))

And in handle_callback (callbacks never carry /auth):

    if not AUTH.is_authorized(chat_id):
        answer_callback(cb["id"])  # silent ack, no error text
        return
"""
from __future__ import annotations

import hmac
import html
import json
import logging
import threading
import time
from pathlib import Path

from .tg_util import _retry_held_file, atomic_write_json

log = logging.getLogger("tg-auth")

MAX_AUTH_ATTEMPTS      = 3
AUTH_BLOCK_SECONDS     = 3600    # base soft-block (1h) after first brute-force
AUTH_BLOCK_MAX_SECONDS = 86400   # cap (24h) on the exponential backoff

# Appended to the owner's "revoked" reply when the revoke did not reach the disk.
REVOKE_UNSAVED_NOTE = ("\n⚠️ На диск не записано: после перезапуска бота доступ вернётся. "
                       "Повторите /revoke позже.")


class TgAuth:
    # True while the store on disk exists but could not be read. Until it is read
    # or set aside (_settle_unread), _save must not replace it.
    _unread = False

    def __init__(self, env_whitelist: set[int], auth_code: str, store_path: Path):
        self.env_whitelist = set(env_whitelist)
        self.auth_code     = (auth_code or "").strip()
        self.store_path    = Path(store_path)
        self._lock         = threading.Lock()
        self._dynamic      = self._load()
        self._attempts: dict[int, list[float]] = {}
        self._blocked_until: dict[int, float]  = {}
        # Number of times each chat has been blocked — drives the exponential
        # backoff so a "wait out the hour, retry" sawtooth attack gets ever
        # longer windows. Only reset on a successful auth (in-process; a bot
        # restart clears the in-memory ladder — accepted trade-off).
        self._block_count: dict[int, int]      = {}
        # "" after a revoke that reached the disk, REVOKE_UNSAVED_NOTE after one
        # that did not: handle_admin_cmd and AdminMenu append it to the reply.
        self.last_revoke_note = ""

    # ----- persistence -----

    def _load(self) -> set[int]:
        self._unread = False
        if not self.store_path.exists():
            return set()
        try:
            # On Windows another process may hold the file for a moment. Wait it
            # out: a start that read nothing holds an empty set until the next
            # /auth or /revoke reads the store once more (_settle_unread).
            # utf-8-sig: a store saved by hand (Notepad, PowerShell 5.1) carries a BOM.
            text = _retry_held_file(lambda: self.store_path.read_text(encoding="utf-8-sig"))
            data = json.loads(text)
            raw = data.get("chat_ids", [])
            if not isinstance(raw, list):
                raise ValueError(f"chat_ids is {type(raw).__name__}, not a list")
        except Exception as e:
            log.warning("auth-store load failed (%s): %s", self.store_path, e)
            # The grants in the file were not read: see _settle_unread.
            self._unread = True
            return set()
        # Per-record tolerant: one malformed entry (a hand-edited null / "abc")
        # must not throw away EVERY dynamic /auth grant — skip it with a warning
        # and keep the rest. (Used to be all-or-nothing: a single bad value blew
        # the whole comprehension and the except returned an empty set.)
        out: set[int] = set()
        for x in raw if isinstance(raw, list) else []:
            try:
                out.add(int(x))
            except (TypeError, ValueError, OverflowError):
                log.warning("auth-store: skipping malformed chat_id %r (%s)",
                            x, self.store_path)
        return out

    def _settle_unread(self) -> None:
        """Before the granted set is changed and saved after a start that could
        not read the store: read it once more and merge the grants given before.
        A store that still can not be read is moved aside (never over an earlier
        copy), so the save that follows starts a new file and the old bytes stay
        for the owner. Called under self._lock. Never raises: a store that can be
        neither read nor moved stays flagged, and _save leaves it alone."""
        if not self._unread:
            return
        earlier = self._load()
        if not self._unread:
            self._dynamic |= earlier
            return
        try:
            n = 1
            aside = Path(f"{self.store_path}.unread-{n}")
            while aside.exists():
                n += 1
                aside = Path(f"{self.store_path}.unread-{n}")
            self.store_path.replace(aside)
        except OSError as e:
            log.warning("auth-store could not be set aside (%s): %s", self.store_path, e)
            return
        self._unread = False
        log.warning("auth-store could not be read and is set aside as %s: the grants "
                    "in it are not in the new store", aside)

    def _save(self) -> bool:
        """True when the store was written; a refused write is logged and answered False."""
        try:
            if self._unread:
                # Neither read nor set aside (_settle_unread): the file is still
                # the only copy of the earlier grants - it is not replaced.
                raise OSError("the store on disk was not read; it is left as it is")
            payload = {"chat_ids": sorted(self._dynamic)}
            # Atomic write via the shared helper (unique tmp sibling + fsync +
            # os.replace) — a crash mid-write must not corrupt the store and
            # lose every dynamic /auth grant.
            atomic_write_json(str(self.store_path), payload)
            return True
        except Exception as e:
            log.warning("auth-store save failed (%s): %s", self.store_path, e)
            return False

    # ----- query -----

    def is_authorized(self, chat_id: int) -> bool:
        with self._lock:
            return chat_id in self.env_whitelist or chat_id in self._dynamic

    def list_dynamic(self) -> list[int]:
        with self._lock:
            return sorted(self._dynamic)

    # ----- mutators -----

    def revoke(self, chat_id: int) -> bool:
        with self._lock:
            self._settle_unread()
            if chat_id in self._dynamic:
                self._dynamic.remove(chat_id)
                self.last_revoke_note = "" if self._save() is not False else REVOKE_UNSAVED_NOTE
                log.info("auth revoked chat_id=%s", chat_id)
                return True
            return False

    def is_env(self, chat_id: int) -> bool:
        return chat_id in self.env_whitelist

    def all_chats(self) -> list[int]:
        """Combined ENV ∪ dynamic, deduplicated, sorted."""
        with self._lock:
            return sorted(self.env_whitelist | self._dynamic)

    def notify_all(self, send_func, text: str, *, markup_func=None) -> int:
        """Send `text` to every authorized chat. Returns count delivered.

        send_func(chat_id, text) — per-chat send. Failures are logged but
        don't stop the loop.

        markup_func(chat_id) -> dict | None — optional per-chat reply_markup
        builder (the keyboard differs by admin status). When it returns a
        non-None markup the send is `send_func(cid, text, markup)`; otherwise
        the 2-arg form is used, so callers with 2-arg send_funcs keep working.
        """
        ok = 0
        chats = self.all_chats()
        for cid in chats:
            try:
                rm = markup_func(cid) if markup_func else None
                if rm is not None:
                    send_func(cid, text, rm)
                else:
                    send_func(cid, text)
                ok += 1
            except Exception as e:
                log.warning("notify_all chat=%s failed: %s", cid, e)
        log.info("notify_all sent to %d/%d chats", ok, len(chats))
        return ok

    def notify_all_throttled(self, send_func, text: str, *,
                             marker_path, min_interval_seconds: int = 1800,
                             markup_func=None) -> bool:
        """notify_all() but skipped if last notify was within min_interval_seconds.

        State is persisted in `marker_path` (a single unix-timestamp text file).
        First run (marker missing) → always notifies. Returns True iff sent.

        To force a notify on the next start: delete the marker file.
        """
        mp = Path(marker_path)
        now = time.time()
        last = 0.0
        if mp.exists():
            try:
                last = float(mp.read_text(encoding="utf-8").strip())
            except Exception as e:
                log.warning("startup-notify marker read failed (%s): %s — treating as missing", mp, e)
                last = 0.0
        if last > now + 1:   # >1s ahead = real backward clock skew → treat as missing
            last = 0.0       # (1s slack tolerates the marker's own :.0f rounding)
        if last > 0 and now - last < min_interval_seconds:
            log.info("startup-notify throttled (%ds since last, threshold %ds)",
                     int(now - last), min_interval_seconds)
            return False
        self.notify_all(send_func, text, markup_func=markup_func)
        try:
            mp.write_text(f"{now:.0f}\n", encoding="utf-8")
        except Exception as e:
            log.warning("startup-notify marker write failed (%s): %s", mp, e)
        return True

    def handle_admin_cmd(self, chat_id: int, text: str, *,
                         from_id: int | None = None) -> str | None:
        """Handle /whoami, /revoke and a repeated /auth from an already-authorized chat.

        Returns a reply string, or None if the message isn't one of these
        commands. Caller is expected to call this only after is_authorized().
        ``from_id`` (the sender's user id) is the principal for the /revoke
        owner gate when given; None falls back to chat_id (safe only in
        private chats — do NOT put GROUP ids into the ENV-whitelist of a bot
        that doesn't pass from_id, or every member would pass the gate).
        A repeated ``/auth`` - with a code, without one, or as ``/auth@bot`` -
        from a chat that has access is answered with one fixed line and nothing
        else: the code is not compared, no attempt is counted, nothing is
        stored or logged. A chat without access gets None here: its ``/auth``
        belongs to try_auth().
        """
        if not text:
            return None
        parts = text.split()
        head = parts[0]

        if head.partition("@")[0] == "/auth":
            # The chat is in already, and what follows the command is the access
            # code: it is not compared and must not reach the bot's own handlers.
            with self._lock:
                known = chat_id in self.env_whitelist or chat_id in self._dynamic
            return "✅ Доступ уже есть." if known else None

        if head == "/whoami":
            with self._lock:
                if chat_id in self.env_whitelist:
                    src = "ENV-whitelist (постоянный)"
                elif chat_id in self._dynamic:
                    src = "/auth (можно отозвать командой /revoke)"
                else:
                    src = "неизвестно"
            return (f"🆔 Ваш chat_id: <code>{chat_id}</code>\n"
                    f"Доступ: {src}")

        if head == "/revoke":
            actor = chat_id if from_id is None else from_id
            with self._lock:
                if actor not in self.env_whitelist:
                    return "⛔ /revoke доступен только владельцу бота (ENV-whitelist)."

            if len(parts) < 2:
                dyn = self.list_dynamic()
                if not dyn:
                    return "Список авторизованных через /auth пуст."
                lines = ["<b>Авторизованные через /auth:</b>"]
                lines.extend(f"• <code>{cid}</code>" for cid in dyn)
                lines.append("\nЧтобы отозвать: <code>/revoke &lt;id&gt;</code>")
                return "\n".join(lines)

            try:
                target = int(parts[1])
            except ValueError:
                return f"❌ Неверный chat_id: <code>{html.escape(parts[1][:64])}</code>"

            with self._lock:
                if target in self.env_whitelist:
                    return (f"⛔ <code>{target}</code> в ENV-whitelist — "
                            "отозвать можно только через env var, не через /revoke.")

            if self.revoke(target):
                return f"✅ Отозван <code>{target}</code>." + self.last_revoke_note
            return f"❌ <code>{target}</code> не найден в /auth-списке."

        return None

    def _prune(self, now: float) -> None:
        """Drop expired brute-force bookkeeping so the dicts can't grow without
        bound under a wide-IP (many distinct chat_id) attack. Called under
        self._lock. Keeps _block_count for currently-blocked chats so the
        exponential backoff escalation survives; only sheds it once oversized."""
        for cid in [c for c, t in self._blocked_until.items() if t <= now]:
            del self._blocked_until[cid]
        for cid in [c for c, h in self._attempts.items()
                    if not any(now - t < AUTH_BLOCK_SECONDS for t in h)]:
            del self._attempts[cid]
        if len(self._block_count) > 10000:
            keep = set(self._blocked_until)
            for cid in [c for c in self._block_count if c not in keep]:
                del self._block_count[cid]

    def try_auth(self, chat_id: int, text: str, *, now: float | None = None) -> str | None:
        """Handle an unauthenticated chat's incoming message.

        Returns:
          - a user-visible reply str if /auth succeeded (or chat is already in)
          - None otherwise (do not reply at all — silent denial)

        Caller is expected to invoke this ONLY when is_authorized() is False.
        """
        if not text:
            return None
        if not self.auth_code:
            return None  # feature disabled — never reveal
        if not text.startswith("/auth"):
            return None

        if now is None:
            now = time.time()
        with self._lock:
            self._prune(now)
            # block window
            block_until = self._blocked_until.get(chat_id, 0.0)
            if block_until > now:
                return None  # silent — don't tell them why

            parts = text.split(maxsplit=1)
            if len(parts) < 2:
                return None  # /auth without arg — silent

            provided = parts[1].strip()
            # Compare BYTES: hmac.compare_digest(str, str) raises TypeError on
            # non-ASCII, so a "/auth пароль" probe used to crash out of here
            # before attempt-accounting (no backoff pressure), and a Cyrillic
            # auth_code broke /auth entirely.
            if hmac.compare_digest(provided.encode("utf-8", "replace"),
                                   self.auth_code.encode("utf-8", "replace")):
                self._settle_unread()
                self._dynamic.add(chat_id)
                self._save()
                self._attempts.pop(chat_id, None)
                self._blocked_until.pop(chat_id, None)
                self._block_count.pop(chat_id, None)
                log.info("auth granted chat_id=%s", chat_id)
                return "✅ Доступ выдан."  # "✅ Доступ выдан."

            # wrong code — count attempts within the current base window
            history = [t for t in self._attempts.get(chat_id, []) if now - t < AUTH_BLOCK_SECONDS]
            history.append(now)
            self._attempts[chat_id] = history
            if len(history) >= MAX_AUTH_ATTEMPTS:
                # Exponential backoff: each successive block lasts twice as long
                # (base * 2^prior_blocks), capped, so a "wait it out" sawtooth
                # attack faces ever-growing windows. Reset only on success.
                n = self._block_count.get(chat_id, 0)
                duration = min(AUTH_BLOCK_SECONDS * (2 ** n), AUTH_BLOCK_MAX_SECONDS)
                self._block_count[chat_id] = n + 1
                self._blocked_until[chat_id] = now + duration
                self._attempts.pop(chat_id, None)
                log.warning("auth bruteforce chat_id=%s blocked for %ds (block #%d)",
                            chat_id, duration, n + 1)
            else:
                log.warning("auth fail chat_id=%s attempts=%d/%d",
                            chat_id, len(history), MAX_AUTH_ATTEMPTS)
            return None
