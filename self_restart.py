"""Shared building blocks for the bots' self-restart — one per platform.

Windows (Scheduled Task deployment): the bot spawns its self-restart.ps1
DETACHED via WMI Win32_Process.Create (the parent becomes WmiPrvSE, so the
spawn survives the bot's own process-tree death), and the script waits /
restarts the Scheduled Task / notifies the owner. `build_self_restart_ps_cmd`
builds that command line.

POSIX (supervised deployment: systemd `Restart=always`, docker `--restart`):
there is nothing to spawn — the bot writes a restart marker
(`write_restart_marker`) and simply exits; the supervisor brings it back, and
on the next startup the bot calls `consume_restart_marker` and sends the
"back online" notice itself.

The bots' `_trigger_self_restart` wrappers differ ON PURPOSE (return type,
logging, redaction) — what must NOT drift is the command line and the marker
file format:

* `notify_chat_id` is string-interpolated into a PowerShell command, so it is
  coerced with int() FIRST — any non-numeric value raises ValueError instead
  of building a tainted command (defence-in-depth, same as every bot did).
  The marker writer applies the same coercion for the same reason.
* The -File path is QUOTED. The audit (G9, 2026-06-10 r2) found 6 of 7 bots
  passing it bare: fine while the path has no spaces, broken the day a bot
  dir lands under one. one consumer had the quoted form (H-ish-1) — this is it,
  promoted to the shared single source of truth.
"""
from __future__ import annotations

import json
import os


def build_self_restart_ps_cmd(ps1_path, notify_chat_id, *,
                              emit_return_value: bool = False) -> str:
    """Return the PowerShell -Command string that detached-spawns `ps1_path`.

    Raises ValueError if `notify_chat_id` isn't numeric or if `ps1_path`
    contains a quote — either would silently produce a command with PS parse
    errors, and the restart would never fire.

    emit_return_value=True appends a tail that surfaces the
    WMI Create ReturnValue (0 = ok) on stdout AND as the exit code, so a
    caller checking returncode catches a failed Create even though the outer
    powershell itself exits 0.
    """
    nid = int(notify_chat_id)
    if "'" in str(ps1_path) or '"' in str(ps1_path):
        # Either quote breaks the quoted -File argument / the single-quoted PS
        # string around it → 3 parse errors, silent no-op restart. Refuse
        # loudly at build time (same posture as the int() coercion above).
        raise ValueError(f"ps1_path must not contain quotes: {ps1_path!r}")
    create = (
        "([wmiclass]'Win32_Process').Create("
        "'powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden "
        f'-File \"{ps1_path}\" -NotifyChatId {nid}\')'
    )
    if emit_return_value:
        return f"$r = {create}; Write-Output $r.ReturnValue; exit $r.ReturnValue"
    return create


def write_restart_marker(marker_path, notify_chat_id) -> None:
    """Persist a restart request for the NEXT process (POSIX self-restart).

    The bot writes this, exits, and the freshly supervised process consumes it
    to send the "back online" notice. int() coercion first — same posture as
    the PowerShell builder. Written atomically (tg_util.atomic_write_json) so
    dying mid-write can't leave a torn file for the next startup to choke on.
    """
    nid = int(notify_chat_id)
    from tg_common.tg_util import atomic_write_json
    atomic_write_json(str(marker_path), {"notify_chat_id": nid})


def consume_restart_marker(marker_path):
    """Read-and-delete the restart marker; return the chat id to notify, else None.

    None for: no marker (a normal start), chat id 0 (restart without a notify),
    or a corrupt/foreign file. The marker is deleted in every one of those
    cases too — it must never survive to re-fire the notice on every later
    start; the notice itself is best-effort (the restart already happened).
    utf-8-sig tolerates a BOM in case the file was ever written by hand from
    PowerShell.
    """
    try:
        with open(marker_path, encoding="utf-8-sig") as f:
            nid = int(json.load(f)["notify_chat_id"])
    except FileNotFoundError:
        return None
    except Exception:
        nid = 0
    try:
        os.remove(marker_path)
    except OSError:
        pass
    return nid or None
