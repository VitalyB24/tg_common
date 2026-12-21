"""A restart that was not started must reach the owner.

The admin menu shows "restarting" before it calls the bot's restart function,
so a refusal has to come back to it: as an exception, or as an explicit False.
The shared trigger can turn every launcher refusal into an exception
(check=True), and the command it builds never waits for input in a hidden
window.
"""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.self_restart import build_self_restart_ps_cmd, trigger_self_restart
from tg_common.tg_admin import AdminMenu

OWNER = 42
PS1 = r"C:\bots\demo\self-restart.ps1"


class _Log:
    def __init__(self):
        self.records = []

    def _add(self, level, msg, a):
        self.records.append((level, msg % a if a else msg))

    def info(self, msg, *a, **k):
        self._add("info", msg, a)

    def warning(self, msg, *a, **k):
        self._add("warning", msg, a)

    def error(self, msg, *a, **k):
        self._add("error", msg, a)


def _menu(restart_fn):
    sends, edits = [], []
    auth = SimpleNamespace(env_whitelist={OWNER}, list_dynamic=lambda: [], is_env=lambda cid: cid == OWNER)
    menu = AdminMenu(auth=auth,
                     send=lambda chat_id, text, reply_markup=None: sends.append(text),
                     edit=lambda chat_id, msg_id, text, reply_markup=None: edits.append(text),
                     answer_cb=lambda cb_id, text="": None,
                     restart_fn=restart_fn)
    return menu, sends, edits


def _launcher(monkeypatch, outcome) -> dict:
    """The launcher is a double: it answers with `outcome` or raises it. Nothing is spawned."""
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd[-1]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(subprocess, "run", run)
    return seen


REFUSALS = [
    pytest.param(OSError("no powershell"), "error", id="not-run"),
    pytest.param(subprocess.TimeoutExpired("powershell", 15), "error", id="timeout"),
    pytest.param(SimpleNamespace(returncode=8, stdout="8", stderr=""), "warning", id="create-refused"),
    pytest.param(None, "warning", id="no-return-code"),
]


# ---- the menu reads the answer of the restart function ------------------------

def test_menu_reports_a_restart_function_that_answers_false():
    menu, sends, edits = _menu(lambda chat_id: False)
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb")
    assert any("Перезапускаюсь" in t for t in edits)
    assert len(sends) == 1 and "Не смог" in sends[0]


@pytest.mark.parametrize("answer", [None, True, 0], ids=["none", "true", "zero"])
def test_menu_takes_any_answer_but_false_as_accepted(answer):
    menu, sends, edits = _menu(lambda chat_id: answer)
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb")
    assert any("Перезапускаюсь" in t for t in edits)
    assert sends == []


def test_menu_reports_a_raising_restart_function_once():
    def refuse(chat_id):
        raise RuntimeError("launcher down")

    menu, sends, edits = _menu(refuse)
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb")
    assert len(sends) == 1 and "Не смог" in sends[0]


# ---- the shared trigger: check=True raises on a refusal -----------------------

def test_checked_trigger_returns_the_process_of_an_accepted_spawn(monkeypatch):
    seen = _launcher(monkeypatch, SimpleNamespace(returncode=0, stdout="0", stderr=""))
    log = _Log()
    res = trigger_self_restart(PS1, 555, log=log, extra_args={"Bot": "demo"}, check=True)
    assert res.returncode == 0
    assert seen["cmd"].endswith("exit $r.ReturnValue")     # the return code carries the answer of Create
    assert log.records == [("info", "self-restart spawn ok")]


@pytest.mark.parametrize("outcome, level", REFUSALS)
def test_checked_trigger_raises_on_every_launcher_refusal(monkeypatch, outcome, level):
    _launcher(monkeypatch, outcome)
    log = _Log()
    with pytest.raises(RuntimeError):
        trigger_self_restart(PS1, 555, log=log, redact=lambda e: "<r>", check=True)
    assert [lv for lv, _ in log.records] == [level]         # the log line stays, the exception is added


def test_checked_trigger_error_carries_the_redacted_launcher_error(monkeypatch):
    _launcher(monkeypatch, OSError("raw launcher text"))
    with pytest.raises(RuntimeError) as err:
        trigger_self_restart(PS1, 555, log=_Log(), redact=lambda e: "<r>", check=True)
    assert "<r>" in str(err.value) and "raw launcher text" not in str(err.value)


@pytest.mark.parametrize("outcome, level", REFUSALS)
def test_unchecked_trigger_answers_a_refusal_instead_of_raising(monkeypatch, outcome, level):
    seen = _launcher(monkeypatch, outcome)
    log = _Log()
    res = trigger_self_restart(PS1, 555, log=log, redact=lambda e: "<r>")
    assert res is (None if isinstance(outcome, BaseException) else outcome)
    assert [lv for lv, _ in log.records] == [level]
    assert "ReturnValue" not in seen["cmd"]                 # the default command is the plain one


@pytest.mark.parametrize("outcome, level", REFUSALS)
def test_menu_wired_to_the_checked_trigger_reports_every_refusal(monkeypatch, outcome, level):
    seen = _launcher(monkeypatch, outcome)
    menu, sends, edits = _menu(lambda chat_id: trigger_self_restart(PS1, chat_id, log=_Log(), check=True))
    menu.handle_callback(OWNER, 1, "adm:restart_yes", "cb")
    assert "cmd" in seen                                    # the refusal is the launcher's own
    assert len(sends) == 1 and "Не смог" in sends[0]


# ---- the command never waits for input ----------------------------------------

@pytest.mark.parametrize("kw", [{}, {"emit_return_value": True}, {"extra_args": {"Bot": "demo"}}],
                         ids=["plain", "return-value", "extra-args"])
def test_built_command_runs_the_script_non_interactive(kw):
    cmd = build_self_restart_ps_cmd(PS1, 555, **kw)
    launch, _, script_args = cmd.partition("-File")
    assert "-NonInteractive" in launch                      # a switch of powershell, not of the script
    assert "-NotifyChatId 555" in script_args
