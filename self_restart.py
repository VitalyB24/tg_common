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
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

_ARG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*\Z")
_ARG_VALUE_RE = re.compile(r"^[A-Za-z0-9_.-]+\Z")


def deploy_script(name: str) -> str:
    """Absolute path of a script in this package's ``deploy/`` folder (the
    shared Windows Scheduled-Task scripts), e.g. ``self-restart.ps1``."""
    return str(Path(__file__).resolve().parent / "deploy" / name)


def build_self_restart_ps_cmd(ps1_path, notify_chat_id, *,
                              emit_return_value: bool = False,
                              extra_args: Mapping[str, object] | None = None) -> str:
    """Return the PowerShell -Command string that detached-spawns `ps1_path`.

    Raises ValueError if `notify_chat_id` isn't numeric or if `ps1_path`
    contains a quote — either would silently produce a command with PS parse
    errors, and the restart would never fire.

    The spawned powershell runs -NonInteractive: a script that would prompt (a
    missing mandatory parameter, say) fails at once instead of waiting for input
    in a hidden window forever.

    emit_return_value=True appends a tail that surfaces the
    WMI Create ReturnValue (0 = ok) on stdout AND as the exit code, so a
    caller checking returncode catches a failed Create even though the outer
    powershell itself exits 0.

    extra_args adds further ``-Name value`` switches (the shared deploy script
    takes the bot's manifest name as ``-Bot <name>``). Names must be
    identifiers and values a safe token (letters, digits, ``_.-``): anything
    else is refused rather than interpolated into the command.
    """
    nid = int(notify_chat_id)
    if "'" in str(ps1_path) or '"' in str(ps1_path):
        # Either quote breaks the quoted -File argument / the single-quoted PS
        # string around it → 3 parse errors, silent no-op restart. Refuse
        # loudly at build time (same posture as the int() coercion above).
        raise ValueError(f"ps1_path must not contain quotes: {ps1_path!r}")
    tail = ""
    for name, value in (extra_args or {}).items():
        if not _ARG_NAME_RE.match(str(name)):
            raise ValueError(f"extra_args: bad switch name {name!r}")
        if not _ARG_VALUE_RE.match(str(value)):
            raise ValueError(f"extra_args: bad value for {name!r}: {value!r}")
        tail += f" -{name} {value}"
    create = (
        "([wmiclass]'Win32_Process').Create("
        "'powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden "
        f'-File \"{ps1_path}\" -NotifyChatId {nid}{tail}\')'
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


def trigger_self_restart(ps1_path, notify_chat_id, *, log, redact=str,
                         emit_return_value: bool = False,
                         extra_args: Mapping[str, object] | None = None,
                         timeout: float = 15, check: bool = False):
    """Spawn the detached self-restart script (Windows) and log the outcome.

    Returns the launcher's ``CompletedProcess`` — the restart itself is
    detached, so a return code of 0 means "spawn accepted", not "restarted" —
    or None when the launcher could not even be run. A non-zero return code is
    a warning carrying the launcher's stderr/stdout (truncated); the bots'
    wrappers turn this into their own contract (a bool, or the process).
    ``ValueError`` from the command builder (bad chat id / path / extra args)
    propagates: a tainted command must never be spawned.

    check=True makes a refused launch an exception instead of an answer the
    caller has to read: the command is built with emit_return_value=True (so
    the return code carries the WMI Create ReturnValue), and a launcher that
    could not be run, timed out, gave no return code or returned non-zero
    raises RuntimeError after the same log line. A wrapper that passes it can
    go into AdminMenu(restart_fn=...) as it is: the menu reports the exception
    to the owner."""
    ps_cmd = build_self_restart_ps_cmd(ps1_path, notify_chat_id,
                                       emit_return_value=emit_return_value or check,
                                       extra_args=extra_args)
    try:
        # powershell.exe writes a pipe in the OEM code page; text=True would decode
        # it as ANSI (mojibake, and a byte undefined there kills the reader thread
        # and loses the output). Decode as OEM, never raise on a stray byte.
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd],
                             timeout=timeout, capture_output=True,
                             encoding="oem" if os.name == "nt" else "utf-8", errors="replace")
    except Exception as e:
        try:
            shown = redact(e)
        except Exception:
            # A raising redactor must not replace the launcher error; the type
            # name alone carries no secret.
            shown = f"<{type(e).__name__}>"
        log.error("self-restart spawn exception: %s", shown, exc_info=True)
        if check:
            raise RuntimeError(f"self-restart launcher could not be run: {shown}") from e
        return None
    rc = getattr(res, "returncode", None)
    if rc is None:
        # A launcher double without a return code (test seams do this): the
        # command was issued, nothing more is known.
        log.warning("self-restart launcher gave no return code")
    elif rc != 0:
        log.warning("self-restart spawn returned %s: %s",
                    rc, (getattr(res, "stderr", "") or getattr(res, "stdout", "") or "").strip()[:300])
    else:
        log.info("self-restart spawn ok")
    if check and rc != 0:
        raise RuntimeError(f"self-restart was not started: launcher return code {rc}")
    return res
