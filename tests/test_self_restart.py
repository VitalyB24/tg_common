"""Tests for tg_common.self_restart.build_self_restart_ps_cmd (G9)."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.self_restart import build_self_restart_ps_cmd


def test_path_is_quoted_even_with_spaces():
    cmd = build_self_restart_ps_cmd(r"C:\my dir\self-restart.ps1", 555)
    assert '-File "C:\\my dir\\self-restart.ps1"' in cmd
    assert "-NotifyChatId 555" in cmd
    assert "Win32_Process" in cmd


def test_non_numeric_chat_id_raises_not_injects():
    with pytest.raises(ValueError):
        build_self_restart_ps_cmd(r"C:\x\self-restart.ps1", "1; calc")


def test_emit_return_value_tail():
    cmd = build_self_restart_ps_cmd(r"C:\x\r.ps1", 0, emit_return_value=True)
    assert cmd.startswith("$r = ")
    assert "Write-Output $r.ReturnValue" in cmd
    assert cmd.endswith("exit $r.ReturnValue")


def test_plain_form_has_no_tail():
    cmd = build_self_restart_ps_cmd(r"C:\x\r.ps1", 1)
    assert "ReturnValue" not in cmd


# ---- T12: edges of the id coercion --------------------------------------------

def test_negative_group_chat_id_builds():
    cmd = build_self_restart_ps_cmd(r"C:\x\r.ps1", -1001234567890)
    assert "-NotifyChatId -1001234567890" in cmd


def test_float_chat_id_pins_int_coercion():
    # int() truncation of a float id is current (accepted) behavior — pin it.
    cmd = build_self_restart_ps_cmd(r"C:\x\r.ps1", 555.9)
    assert "-NotifyChatId 555'" in cmd


# ---- R3: quotes in ps1_path must refuse loudly, not build a broken command ----

def test_single_quote_in_path_raises_instead_of_silent_breakage():
    """R3: a quote inside ps1_path silently produced a PowerShell command with
    parse errors — the restart never fired and the bot died without a signal.
    Refuse at build time instead, same posture as int(notify_chat_id)."""
    with pytest.raises(ValueError):
        build_self_restart_ps_cmd(r"C:\bots\o'brien\r.ps1", 555)


def test_double_quote_in_path_raises_instead_of_silent_breakage():
    with pytest.raises(ValueError):
        build_self_restart_ps_cmd('C:\\bots\\evil"dir\\r.ps1', 555)
