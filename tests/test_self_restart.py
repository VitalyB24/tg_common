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
