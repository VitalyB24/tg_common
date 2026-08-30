"""Tests for tg_common.self_restart: the Windows PS command builder (G9) and
the POSIX restart-marker round-trip."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.self_restart import (build_self_restart_ps_cmd,
                                    consume_restart_marker,
                                    write_restart_marker)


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


# ---- POSIX restart marker: write → (supervisor restart) → consume -------------

def test_marker_roundtrip_and_deletes(tmp_path):
    p = tmp_path / "restart_notify.json"
    write_restart_marker(p, 555)
    assert consume_restart_marker(p) == 555
    assert not p.exists()


def test_marker_negative_group_chat_id(tmp_path):
    p = tmp_path / "m.json"
    write_restart_marker(p, -1001234567890)
    assert consume_restart_marker(p) == -1001234567890


def test_marker_zero_means_no_notify(tmp_path):
    # NotifyChatId 0 = "restart without a notice" on Windows; same contract here.
    p = tmp_path / "m.json"
    write_restart_marker(p, 0)
    assert consume_restart_marker(p) is None
    assert not p.exists()


def test_marker_float_id_pins_int_coercion(tmp_path):
    p = tmp_path / "m.json"
    write_restart_marker(p, 555.9)
    assert consume_restart_marker(p) == 555


def test_marker_non_numeric_id_raises_not_writes(tmp_path):
    p = tmp_path / "m.json"
    with pytest.raises(ValueError):
        write_restart_marker(p, "1; rm -rf /")
    assert not p.exists()


def test_consume_missing_marker_is_none(tmp_path):
    assert consume_restart_marker(tmp_path / "absent.json") is None


def test_consume_corrupt_marker_deletes_and_returns_none(tmp_path):
    """A torn/foreign marker must not survive to re-fire on every later start."""
    p = tmp_path / "m.json"
    p.write_text("{not json", encoding="utf-8")
    assert consume_restart_marker(p) is None
    assert not p.exists()


def test_consume_bom_marker_tolerated(tmp_path):
    p = tmp_path / "m.json"
    p.write_bytes(b'\xef\xbb\xbf{"notify_chat_id": 42}')
    assert consume_restart_marker(p) == 42
    assert not p.exists()
