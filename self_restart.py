"""Shared builder for the bots' detached self-restart PowerShell command.

Every bot restarts itself the same way: spawn its self-restart.ps1 DETACHED
via WMI Win32_Process.Create (the parent becomes WmiPrvSE, so the spawn
survives the bot's own process-tree death), and the script waits / restarts
the Scheduled Task / notifies the owner.

The bots' `_trigger_self_restart` wrappers differ ON PURPOSE (return type,
logging, redaction) — what must NOT drift is the command line itself:

* `notify_chat_id` is string-interpolated into a PowerShell command, so it is
  coerced with int() FIRST — any non-numeric value raises ValueError instead
  of building a tainted command (defence-in-depth, same as every bot did).
* The -File path is QUOTED. The audit (G9, 2026-06-10 r2) found 6 of 7 bots
  passing it bare: fine while the path has no spaces, broken the day a bot
  dir lands under one. one consumer had the quoted form (H-ish-1) — this is it,
  promoted to the shared single source of truth.
"""
from __future__ import annotations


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
