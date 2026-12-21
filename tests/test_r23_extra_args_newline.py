"""Tests for the check of `extra_args` in tg_common.self_restart.build_self_restart_ps_cmd.

A name and a value are checked to the very end of the string: a trailing line
break is refused like any other character outside the allowed set, so it never
rides into the command line."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.self_restart import build_self_restart_ps_cmd

PS1 = r"C:\bots\demo\self-restart.ps1"


@pytest.mark.parametrize("extra", [{"Bot": "demo\n"}, {"Bot\n": "demo"}], ids=["value", "name"])
def test_extra_args_that_end_with_a_line_break_are_refused(extra):
    with pytest.raises(ValueError):
        build_self_restart_ps_cmd(PS1, 0, extra_args=extra)


@pytest.mark.parametrize("extra", [{"Bot": "demo\r"}, {"Bot": "de\nmo"}, {"Bot": "\ndemo"}],
                         ids=["carriage-return", "inside", "leading"])
def test_extra_args_with_a_line_break_elsewhere_are_refused(extra):
    with pytest.raises(ValueError):
        build_self_restart_ps_cmd(PS1, 0, extra_args=extra)


def test_extra_args_of_the_allowed_characters_reach_the_command():
    command = build_self_restart_ps_cmd(PS1, 0, extra_args={"Bot": "demo-bot_1.2"})
    assert "demo-bot_1.2" in command and "\n" not in command
