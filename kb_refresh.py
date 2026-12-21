"""Re-dock the persistent bottom reply keyboard on start, by fingerprint.

A bot whose bottom ReplyKeyboard depends on state (the current tournament, an
active trip, the admin row, the user's language) must push it again after a
layout change, or the user keeps a stale menu until the next /start. Pushing
on every restart would spam. The compromise both bots converged on: remember
a fingerprint of the keyboard per chat in a JSON file next to the bot, and on
start send the keyboard only to the chats whose fingerprint changed.

The file is a JSON object `str(chat_id) -> fingerprint`, UTF-8 without a BOM,
written atomically. The deploy scripts (tg_common/deploy, "redock":
"fingerprint") drop the owners' entries from it while the bot is stopped, so
the next start re-docks their menu; an unreadable file means "push to
everyone", and the scripts rely on that contract.

    from tg_common.kb_refresh import refresh_reply_keyboards

    refresh_reply_keyboards(
        chat_ids=AUTH.all_chats(),
        build=lambda cid: (kb_main(is_admin=cid in OWNERS), "🔄 <i>Меню обновлено.</i>"),
        send=lambda cid, text, kb: send_message(cid, text, reply_markup=kb),
        prints_path=KB_PRINTS_FILE, log=log)

`build(chat_id)` returns the keyboard and the notice text for that chat (a bot
with per-user languages builds both inside its locale context). `send` returns
a non-None value on success and either returns None or raises on failure: a
failed push is NOT recorded, so the next start tries again.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable

from tg_common.tg_util import _retry_held_file, atomic_write_json


def kb_fingerprint(kb: dict) -> str:
    """Stable hash of a keyboard's content: changes iff the buttons change."""
    blob = json.dumps(kb, sort_keys=True, ensure_ascii=False)
    return hashlib.md5(blob.encode("utf-8")).hexdigest()


def _legacy_equal(stored, fp: str) -> bool:
    """A file written before the fingerprint was hashed holds the keyboard's JSON
    dump itself; treat it as equal when hashing it gives the current fingerprint,
    so the switch to hashes does not push the keyboard to everyone once."""
    return (isinstance(stored, str) and len(stored) != 32
            and hashlib.md5(stored.encode("utf-8")).hexdigest() == fp)


def load_kb_prints(path, *, log=None) -> dict:
    """The stored fingerprints. A missing file is the normal first start and
    gives {} silently; a file that cannot be read or is not a JSON object also
    gives {} (the keyboard then goes to everyone) with a warning in the log.
    On Windows a read refused with PermissionError (another process holds the
    file for a moment) is retried after 20, 40, 80, 160 and 320 ms before it
    counts as unreadable, as in jsonstore.load_json."""
    def read():
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    try:
        data = _retry_held_file(read)
    except FileNotFoundError:
        return {}
    except Exception as e:
        if log is not None:
            log.warning("kb_fingerprints unreadable (%s): keyboard goes to everyone", e)
        return {}
    if not isinstance(data, dict):
        if log is not None:
            log.warning("kb_fingerprints is not an object: keyboard goes to everyone")
        return {}
    return data


def refresh_reply_keyboards(*, chat_ids: Iterable[int],
                            build: Callable[[int], tuple[dict, str]],
                            send: Callable[[int, str, dict], object],
                            prints_path, log, skip_groups: bool = True) -> int:
    """Push the reply keyboard to every chat in `chat_ids` whose fingerprint
    changed since the last push, record the new fingerprints, return how many
    chats got it. Groups (negative ids) are skipped unless `skip_groups` is
    False: a bottom keyboard is a private-chat thing.

    One chat's failure (build or send raising, or send returning None) is
    logged and does not stop the others, and leaves that chat's fingerprint
    as it was. The file is rewritten even when nothing changed."""
    prints = load_kb_prints(prints_path, log=log)
    changed = 0
    for cid in chat_ids:
        if skip_groups and cid < 0:
            continue
        key = str(cid)
        try:
            kb, text = build(cid)
            fp = kb_fingerprint(kb)
            stored = prints.get(key)
            if stored == fp:
                continue
            if _legacy_equal(stored, fp):
                prints[key] = fp
                continue
            r = send(cid, text, kb)
            if r is None or (isinstance(r, dict) and not r.get("ok", True)):
                # A failed send (None, or a {"ok": false} body from a client that
                # does not raise on status) must not record the fingerprint, or
                # the next start would compare equal and the user never gets the
                # push; one more push on a later start is the cheaper failure.
                log.warning("kb_refresh: push to chat=%s failed (%s), will retry on the next start",
                            cid, "no reply" if r is None else r.get("description", "not ok"))
                continue
            prints[key] = fp
            changed += 1
        except Exception:
            log.exception("kb_refresh failed for chat=%s", cid)
    try:
        # Atomic (temp + os.replace): a crash mid-write must not leave a
        # truncated file, which would re-push the keyboard to everyone.
        atomic_write_json(str(prints_path), prints)
    except Exception:
        log.warning("kb_fingerprints write failed")
    log.info("kb_refresh: pushed to %d changed chats (rest unchanged)", changed)
    return changed
