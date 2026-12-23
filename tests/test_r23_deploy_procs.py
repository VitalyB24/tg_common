"""The deploy scripts: which processes they take for the bot, how a stop ends
the bot's children, and what they print and log on the way.

The scripts in deploy/ are Windows PowerShell 5.1 scripts, so these tests run
on Windows only. Nothing on the machine is touched: one PowerShell run
dot-sources deploy/_common.ps1 and then defines functions named like every
command that would reach the system - the process table (Get-CimInstance), the
kills (Stop-Process, taskkill.exe), the Task Scheduler cmdlets, the Bot API
request and the read of machine variables. PowerShell resolves a function
before a cmdlet or a program, and the run stops before its first check when one
of the names is not replaced. The "processes" are rows in memory with odd ids,
which no Windows process has. The stop sequences, the lines that announce a
synced variable and the task settings are the scripts' own lines, cut out of
their text.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tg_common.self_restart import deploy_script

POWERSHELL = shutil.which("powershell") if sys.platform == "win32" else None
pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="the deploy scripts need Windows PowerShell")

PY = r'"C:\Python313\python.exe"'
PYW = r'"C:\Python313\pythonw.exe"'
CMD = r"C:\Windows\System32\cmd.exe"

# What a bot in C:\bots\some-bot runs as: key -> (process name, command line).
BOT_FORMS = {
    "task_action": ("pythonw.exe", PYW + r' "C:\bots\some-bot\bot.py"'),
    "unquoted": ("pythonw.exe", r"C:\Python313\pythonw.exe C:\bots\some-bot\bot.py"),
    "interpreter_folder_with_a_space": ("pythonw.exe", r'"C:\Program Files\Python313\pythonw.exe" "C:\bots\some-bot\bot.py"'),
    "interpreter_folder_with_a_space_unquoted": ("pythonw.exe", r'C:\Program Files\Python313\pythonw.exe "C:\bots\some-bot\bot.py"'),
    "interpreter_switches": ("python.exe", PY + r' -u -X utf8 "C:\bots\some-bot\bot.py"'),
    "other_letter_case": ("pythonw.exe", r'"c:\python313\PYTHONW.EXE" "c:\BOTS\Some-Bot\bot.py"'),
    "script_in_a_subfolder": ("python.exe", PY + r' "C:\bots\some-bot\tools\job.py"'),
    "cmd_wrapper": ("cmd.exe", CMD + r' /c "C:\bots\some-bot\start-bot.cmd"'),
    "cmd_wrapper_doubled_quotes": ("cmd.exe", '"' + CMD + r'" /c ""C:\bots\some-bot\start-bot.cmd" "'),
    # As the bots are really started: a wrapper puts two blanks after the interpreter,
    # may carry another file name and doubled quotes, or runs under a quoted cmd.
    "two_blanks_before_the_script": ("pythonw.exe", PYW + r'  "C:\bots\some-bot\bot.py"'),
    "cmd_wrapper_under_another_name": ("cmd.exe", r'C:\WINDOWS\SYSTEM32\cmd.exe /c ""C:\bots\some-bot\start-later.cmd""'),
    "cmd_wrapper_quoted_cmd": ("cmd.exe", '"' + CMD + r'" /c "C:\bots\some-bot\start-bot.cmd"'),
}
# Not the bot, though the folder name or a path into the folder is in the command line.
LOOK_ALIKES = {
    "second_clone": ("python.exe", PY + r' "D:\repos\some-bot\bot.py"'),
    "second_clone_cmd_wrapper": ("cmd.exe", CMD + r' /c "D:\repos\some-bot\start-bot.cmd"'),
    "pytest_given_a_path": ("python.exe", PY + r" -m pytest C:\bots\some-bot\tests"),
    "ide_runner": ("python.exe", r'python.exe "C:\Program Files\IDE\helpers\runner.py" --path C:\bots\some-bot\tests\test_x.py'),
    "cmd_copying_a_wrapper": ("cmd.exe", r'cmd.exe /c copy "D:\backup\start-bot.cmd" "C:\bots\some-bot\start-bot.cmd"'),
}
# Never the bot: its folder name is only a part of theirs.
NEIGHBOURS = {
    "name_with_a_suffix": ("python.exe", PY + r' "C:\bots\some-bot-2\bot.py"'),
    "name_with_a_prefix": ("python.exe", PY + r' "C:\bots\a-some-bot\bot.py"'),
}
# The ids of the rows the scenario builds: the bot under a cmd wrapper, the bot's
# child with a subprocess of its own, and a process of the child's name that is
# nobody's child here.
CHILD, GRANDCHILD, STRANGER, WRAPPED = "1000003", "1000005", "1000007", "1000009"
ENV_VALUES = {"SOME_TG_AUTH_CODE": "4821", "SOME_DB_DSN": "Zx9Zx9Zx9Zx9Zx9", "SOME_TG_TOKEN": "775533:Zx9Zx9Zx9Zx9"}
CHAT = "987654321"

CASE = {
    "bots": {
        "some-bot": {"dir": r"C:\bots\some-bot", "task": "SomeBotTask"},
        "kids-bot": {"dir": r"C:\bots\kids-bot", "task": "KidsBotTask", "child_processes": ["pg_restore.exe"],
                     "env": {"token": "KIDS_TG_TOKEN", "chat_id": "KIDS_TG_CHAT_ID"}},
    },
    "rows": [{"key": key, "kind": kind, "name": name, "cmd": cmd}
             for kind, table in (("bot", BOT_FORMS), ("look_alike", LOOK_ALIKES), ("neighbour", NEIGHBOURS))
             for key, (name, cmd) in table.items()],
    "env_values": [{"name": name, "value": value} for name, value in ENV_VALUES.items()],
}

SCENARIO = r'''
param([string]$Deploy, [string]$Case)
$ErrorActionPreference = 'Continue'
. (Join-Path $Deploy '_common.ps1')

function Out-Fact([string]$Key, $Value) { [Console]::Out.WriteLine('FACT|' + $Key + '=' + $Value) }

# ---- the machine, in memory: every command below shadows the real one ----
$script:table = New-Object System.Collections.ArrayList
$script:killed = New-Object System.Collections.ArrayList
$script:lines = New-Object System.Collections.ArrayList
$script:printed = New-Object System.Collections.ArrayList
$script:onStop = { }
$script:requestFails = $false
function Add-Row([int]$Id, [int]$Parent, [string]$Name, [string]$CommandLine, [string]$Born = '2026-01-01') {
    [void]$script:table.Add([pscustomobject]@{
            ProcessId = $Id; ParentProcessId = $Parent; Name = $Name; CommandLine = $CommandLine; CreationDate = [datetime]$Born })
}
function Remove-Row([int]$Id) {
    foreach ($r in @($script:table | Where-Object { $_.ProcessId -eq $Id })) { $script:table.Remove($r) }
}
function Reset-Machine { $script:table.Clear(); $script:killed.Clear(); $script:lines.Clear() }
function Get-CimInstance { param($ClassName, $Filter, $ErrorAction)
    $rows = @($script:table)
    if ($Filter -match '^ProcessId=(\d+)$') { $id = [int]$Matches[1]; return @($rows | Where-Object { $_.ProcessId -eq $id }) }
    if ($Filter) { return @($rows | Where-Object { $Filter -like ("*Name='" + $_.Name + "'*") }) }
    return $rows
}
function Stop-Process { param($Id, [switch]$Force, $ErrorAction) [void]$script:killed.Add([int]$Id); Remove-Row $Id }
${function:taskkill.exe} = {
    # taskkill /PID n /T /F: the process and everything below it
    $gone = @([int]$args[1])
    [void]$script:killed.Add($gone[0])
    foreach ($pass in 1..5) {
        foreach ($r in @($script:table)) {
            if (($gone -contains $r.ParentProcessId) -and ($gone -notcontains $r.ProcessId)) { $gone += $r.ProcessId }
        }
    }
    foreach ($id in $gone) { Remove-Row $id }
}
function Stop-ScheduledTask { param($TaskName, $ErrorAction) & $script:onStop }
function Unregister-ScheduledTask { param($TaskName, $Confirm, $ErrorAction) }
function Start-ScheduledTask { param($TaskName, $ErrorAction) }
function Register-ScheduledTask { }
function Set-ScheduledTask { }
function Start-Sleep { param($Seconds, $Milliseconds) }
function Write-Host { param($Object, $ForegroundColor) [void]$script:printed.Add([string]$Object) }
function Get-MachineEnv([string]$Name) { return '000000:TEST' }
function Invoke-RestMethod { param($Method, $Uri, $Body, $ContentType, $TimeoutSec)
    if ($script:requestFails) { throw 'The operation has timed out.' }
}
function Log($msg) { [void]$script:lines.Add([string]$msg) }

$names = @('Get-CimInstance', 'Stop-Process', 'taskkill.exe', 'Stop-ScheduledTask', 'Unregister-ScheduledTask',
    'Start-ScheduledTask', 'Register-ScheduledTask', 'Set-ScheduledTask', 'Start-Sleep', 'Write-Host', 'Get-MachineEnv',
    'Invoke-RestMethod')
$real = @($names | Where-Object { (Get-Command $_ | Select-Object -First 1).CommandType -ne 'Function' })
Out-Fact 'not_replaced' ($real -join ',')
if ($real.Count -gt 0) { exit 3 }

$m = Read-Manifest $Case
$bot = Get-BotEntry $m 'some-bot'
$kidsBot = Get-BotEntry $m 'kids-bot'

# ---- which process is the bot's: one row at a time ----
foreach ($row in @($m.rows)) {
    Reset-Machine
    Add-Row 1000001 1000099 $row.name $row.cmd
    Out-Fact ('selected_' + $row.key) (@(Get-BotProcs $bot).Count -eq 1)
}

# ---- only look-alikes run, nothing from the bot folder ----
Reset-Machine
$id = 1000001
foreach ($row in @($m.rows | Where-Object { $_.kind -eq 'look_alike' })) { Add-Row $id 1000099 $row.name $row.cmd; $id += 2 }
Out-Fact 'look_alikes_taken_for_a_started_bot' (@(Wait-BotProc $bot 1 0).Count)
Stop-BotProcs $bot ${function:Log}
Out-Fact 'look_alikes_killed' $script:killed.Count
Out-Fact 'look_alikes_log_lines' $script:lines.Count

# ---- the stop sequences of the scripts ----
function Get-StopSequence([string]$Script, [string]$After) {
    # the script's own lines, from the one after $After up to its Stop-BotProcs call
    $src = [IO.File]::ReadAllLines((Join-Path $Deploy $Script))
    $from = -1
    for ($i = 0; $i -lt $src.Length; $i++) {
        if ($from -lt 0) { if ($src[$i] -match $After) { $from = $i + 1 } }
        elseif ($src[$i] -match 'Stop-BotProcs \$e') { return ($src[$from..$i] -join "`n") }
    }
    return $null
}
function Invoke-StopSequence([string]$Key, [string]$Script, [string]$After) {
    $seq = Get-StopSequence $Script $After
    if ($seq) { $e = $kidsBot; Invoke-Expression $seq } else { Out-Fact ($Key + '_sequence') 'not-found' }
    Out-Fact ($Key + '_left') (@($script:table | ForEach-Object { $_.ProcessId }) -join ',')
    Out-Fact ($Key + '_killed') (@($script:killed) -join ',')
}
function Set-PythonwBot {
    # the task's root process is the bot's own python; a restore step runs under it with a subprocess of its own
    Reset-Machine
    Add-Row 1000001 1000099 'pythonw.exe' '"C:\Python313\pythonw.exe" "C:\bots\kids-bot\bot.py"'
    Add-Row 1000003 1000001 'pg_restore.exe' 'pg_restore.exe --dbname=demo'
    Add-Row 1000005 1000003 'conhost.exe' 'conhost.exe 0x4'
    Add-Row 1000007 1000097 'pg_restore.exe' 'pg_restore.exe --dbname=other'
}
$after = @{ 'restart-task' = 'Wait-BotIdle \$e'; 'self-restart' = 'Wait-BotIdle \$e'; 'uninstall-task' = '^\$e = Get-BotEntry' }
foreach ($name in @('restart-task', 'self-restart', 'uninstall-task')) {
    Set-PythonwBot
    $script:onStop = { Remove-Row 1000001 }
    Invoke-StopSequence ('pythonw_' + $name) ($name + '.ps1') $after[$name]
}

# the task's root process is a cmd wrapper: the bot's python outlives the stop of the task
Reset-Machine
Add-Row 1000001 1000099 'cmd.exe' 'C:\Windows\System32\cmd.exe /c "C:\bots\kids-bot\start-bot.cmd"'
Add-Row 1000009 1000001 'pythonw.exe' '"C:\Python313\pythonw.exe" "C:\bots\kids-bot\bot.py"'
Add-Row 1000003 1000009 'pg_restore.exe' 'pg_restore.exe --dbname=demo'
Add-Row 1000007 1000097 'pg_restore.exe' 'pg_restore.exe --dbname=other'
$script:onStop = { Remove-Row 1000001 }
Invoke-StopSequence 'wrapper' 'restart-task.ps1' $after['restart-task']

# the child ended by itself while the task was being stopped, and its id went to another process
Set-PythonwBot
$script:onStop = {
    Remove-Row 1000001; Remove-Row 1000003; Remove-Row 1000005
    Add-Row 1000003 1000095 'pg_restore.exe' 'pg_restore.exe --dbname=third' '2026-01-02'
}
Invoke-StopSequence 'reused_id' 'restart-task.ps1' $after['restart-task']

# ---- install-task.ps1: the lines that announce a variable copied to the machine scope ----
$install = [IO.File]::ReadAllLines((Join-Path $Deploy 'install-task.ps1'))
$announce = $null; $from = -1
for ($i = 0; $i -lt $install.Length; $i++) {
    if ($from -lt 0) { if ($install[$i] -match 'SetEnvironmentVariable\(\$n, \$userVal') { $from = $i + 1 } }
    elseif ($install[$i] -match '^\s*\} else \{') { if ($i -gt $from) { $announce = ($install[$from..($i - 1)] -join "`n") }; break }
}
if ($announce -match 'Environment') { $announce = $null }   # only the print is run, never a write
function Show-Announce($n, $userVal) { Invoke-Expression $announce }
foreach ($pair in @($m.env_values)) {
    $script:printed.Clear()
    if ($announce) { Show-Announce $pair.name $pair.value }
    Out-Fact ('announced_' + $pair.name) ($script:printed -join ' / ')
}

# ---- the notice: what the log says about the chat ----
$script:lines.Clear()
Send-BotMessage $kidsBot 987654321 'Back online' $null ${function:Log}
Out-Fact 'notice_sent' ($script:lines -join ' / ')

Out-Fact 'errors' $Error.Count
if ($Error.Count -gt 0) { Out-Fact 'first_error' (([string]$Error[$Error.Count - 1]) -replace '[^\x20-\x7E]', '?') }

$script:lines.Clear(); $script:requestFails = $true
Send-BotMessage $kidsBot 987654321 'Back online' $null ${function:Log}
Out-Fact 'notice_failed' ($script:lines -join ' / ')

# ---- install-task.ps1: the task settings, as an object in memory (nothing is registered) ----
$statement = $null; $from = -1
for ($i = 0; $i -lt $install.Length; $i++) {
    if ($from -lt 0) { if ($install[$i] -match '^\$settings = New-ScheduledTaskSettingsSet') { $from = $i } else { continue } }
    if ($install[$i] -notmatch '`\s*$') { $statement = ($install[$from..$i] -join "`n"); break }
}
if ($statement -match 'Register-|Set-Scheduled|Start-Scheduled') { $statement = $null }
function Get-TaskSettings { Invoke-Expression $statement; return $settings }
$built = $null
if ($statement) { $built = Get-TaskSettings }
if ($built) {
    Out-Fact 'starts_on_battery' (-not $built.DisallowStartIfOnBatteries)
    Out-Fact 'keeps_running_on_battery' (-not $built.StopIfGoingOnBatteries)
} elseif ($statement) {
    Out-Fact 'starts_on_battery' 'unknown'
    Out-Fact 'keeps_running_on_battery' 'unknown'
} else {
    Out-Fact 'starts_on_battery' 'no-settings-statement'
    Out-Fact 'keeps_running_on_battery' 'no-settings-statement'
}
'''


@pytest.fixture(scope="module")
def facts(tmp_path_factory):
    work = tmp_path_factory.mktemp("deploy_scripts")
    scenario = work / "scenario.ps1"
    scenario.write_text(SCENARIO, encoding="ascii")
    case = work / "case.json"
    case.write_text(json.dumps(CASE), encoding="ascii")
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(scenario),
         "-Deploy", os.path.dirname(deploy_script("_common.ps1")), "-Case", str(case)],
        capture_output=True, timeout=120)
    out = done.stdout.decode("ascii", "replace")
    found = dict(line[5:].split("=", 1) for line in out.splitlines() if line.startswith("FACT|"))
    tail = (out + done.stderr.decode("ascii", "replace"))[-1500:]
    assert found.get("not_replaced") == "", f"a real command was not replaced, nothing was run:\n{tail}"
    assert found.get("errors") == "0", f"the scenario did not run clean: {found.get('first_error')}\n{tail}"
    return found


# ---- which processes are the bot's ----

@pytest.mark.parametrize("key", sorted(BOT_FORMS))
def test_the_bot_is_recognised_in_every_form_it_is_started_in(facts, key):
    assert facts["selected_" + key] == "True"


@pytest.mark.parametrize("key", sorted(LOOK_ALIKES))
def test_a_command_line_that_only_mentions_the_bot_folder_is_not_the_bot(facts, key):
    assert facts["selected_" + key] == "False"


@pytest.mark.parametrize("key", sorted(NEIGHBOURS))
def test_a_folder_named_almost_like_the_bots_is_not_the_bot(facts, key):
    assert facts["selected_" + key] == "False"


def test_look_alikes_do_not_confirm_that_the_bot_has_started(facts):
    # on this count a restart reports "OK" and sends the "back online" notice
    assert facts["look_alikes_taken_for_a_started_bot"] == "0"


def test_look_alikes_are_not_killed_as_leftovers_of_the_bot(facts):
    assert (facts["look_alikes_killed"], facts["look_alikes_log_lines"]) == ("0", "0")


# ---- the children of a stopped bot ----

@pytest.mark.parametrize("script", ["restart-task", "self-restart", "uninstall-task"])
def test_children_named_in_the_manifest_end_with_a_bot_that_is_the_task_root(facts, script):
    left = facts[f"pythonw_{script}_left"].split(",")
    assert CHILD not in left and GRANDCHILD not in left, "the bot's child outlived the stop of the task"
    assert left == [STRANGER]  # a process of the same name that is not the bot's child stays


def test_children_of_a_bot_started_through_a_wrapper_end_as_before(facts):
    assert facts["wrapper_left"].split(",") == [STRANGER]
    assert facts["wrapper_killed"].split(",") == [WRAPPED, CHILD]


def test_a_child_id_taken_over_by_another_process_is_not_killed(facts):
    assert facts["reused_id_killed"] == ""
    assert CHILD in facts["reused_id_left"].split(",")


# ---- what the scripts print and log ----

@pytest.mark.parametrize("name", sorted(ENV_VALUES))
def test_a_variable_copied_to_the_machine_scope_is_announced_without_its_value(facts, name):
    line = facts["announced_" + name]
    assert name in line
    assert ENV_VALUES[name][:3] not in line


def test_the_log_names_the_notified_chat_by_the_tail_of_its_id(facts):
    assert facts["notice_sent"].startswith("notified chat ")
    assert facts["notice_failed"].startswith("notify failed for chat ")
    for line in (facts["notice_sent"], facts["notice_failed"]):
        assert CHAT not in line
        assert "*" + CHAT[-4:] in line


# ---- the task settings ----

def test_the_task_starts_and_keeps_running_on_battery_power(facts):
    if facts["starts_on_battery"] == "unknown":
        pytest.skip("no task settings object on this machine")
    assert (facts["starts_on_battery"], facts["keeps_running_on_battery"]) == ("True", "True")


# ---- processes the manifest keeps, a task installed again, the notice of a start that did not happen ----
#
# A second PowerShell run over the same machine in memory: the lines of SCENARIO
# up to its first step are used as they are, the steps are the ones below.

KEPT = "side_job.py"
SIDE = "C:\\bots\\keeper-bot\\" + KEPT
# The side process of C:\bots\keeper-bot in the forms it is started in: key -> (process name, command line).
KEPT_FORMS = {
    "started_by_the_bot": ("python.exe", PY + " " + SIDE + " comment match 42"),
    "quoted": ("pythonw.exe", PYW + ' "' + SIDE + '"'),
    "quoted_with_arguments": ("python.exe", PY + ' "' + SIDE + '" --once "a b"'),
    "interpreter_switches": ("python.exe", PY + " -u -X utf8 " + SIDE),
    "other_letter_case": ("python.exe", r'"c:\python313\PYTHON.EXE" "c:\BOTS\Keeper-Bot\SIDE_JOB.PY"'),
}
# Still processes of the bot: the listed name is only a part of the script's path, or is not the script at all.
NOT_KEPT_FORMS = {
    "name_with_a_prefix": ("python.exe", PY + r' "C:\bots\keeper-bot\my_side_job.py"'),
    "name_with_a_suffix": ("python.exe", PY + r" C:\bots\keeper-bot\side_job.py.old --once"),
    "same_name_in_a_subfolder": ("python.exe", PY + r' "C:\bots\keeper-bot\tools\side_job.py"'),
    "name_given_as_an_argument": ("pythonw.exe", PYW + r' "C:\bots\keeper-bot\bot.py" side_job.py'),
    "the_bot_itself": ("pythonw.exe", PYW + r' "C:\bots\keeper-bot\bot.py"'),
    "the_cmd_wrapper_of_the_bot": ("cmd.exe", CMD + r' /c "C:\bots\keeper-bot\start-bot.cmd"'),
}
# What keep_processes may not be: key -> the value in the manifest.
BAD_KEEP = {
    "a_number": 5,
    "an_object": {KEPT: True},
    "a_list_in_a_list": [[KEPT]],
    "a_number_in_the_list": [KEPT, 7],
    "an_empty_name_in_the_list": [KEPT, ""],
    "an_empty_string": "",
}
WAITING = "Not up yet - see the log."
BACK_ONLINE = "Back online."
ROOT = "1000001"
MORE_BOTS = {
    "keeper-bot": {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask", "keep_processes": [KEPT]},
    "plain-bot": {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask"},
    "one-name-bot": {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask", "keep_processes": KEPT},
    "empty-list-bot": {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask", "keep_processes": []},
    "subfolder-bot": {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask", "keep_processes": [r"tools\side_job.py"]},
    "quiet-bot": {"dir": r"C:\bots\quiet-bot", "task": "QuietBotTask", "env": {"token": "QUIET_TG_TOKEN"}},
    "worded-bot": {"dir": r"C:\bots\worded-bot", "task": "WordedBotTask", "env": {"token": "WORDED_TG_TOKEN"},
                   "notify": {"back_online": BACK_ONLINE, "waiting": WAITING}},
    "muted-bot": {"dir": r"C:\bots\muted-bot", "task": "MutedBotTask", "env": {"token": "MUTED_TG_TOKEN"},
                  "notify": {"back_online": BACK_ONLINE, "waiting": ""}},
    "tokenless-bot": {"dir": r"C:\bots\tokenless-bot", "task": "TokenlessBotTask",
                      "env": {"token": "NO_TOKEN_OF_THIS_BOT"}},
}

MORE_STEPS = r'''
# ---- the second run: its own shadows on top of the machine in memory ----
$script:sent = New-Object System.Collections.ArrayList
$script:onUnregister = { }
function Unregister-ScheduledTask { param($TaskName, $Confirm, $ErrorAction) & $script:onUnregister }
function Get-MachineEnv([string]$Name) { if ($Name -like 'NO_*') { return $null }; return '000000:TEST' }
function Invoke-RestMethod { param($Method, $Uri, $Body, $ContentType, $TimeoutSec)
    $payload = [Text.Encoding]::UTF8.GetString($Body) | ConvertFrom-Json
    [void]$script:sent.Add(([string]$payload.chat_id) + ':' + $payload.text)
}
function Get-Left { return (@($script:table | ForEach-Object { $_.ProcessId }) -join ',') }
$script:groupKeys = New-Object System.Collections.ArrayList
function Out-Fact([string]$Key, $Value) {
    [void]$script:groupKeys.Add($Key)
    [Console]::Out.WriteLine('FACT|' + $Key + '=' + $Value)
}
function Close-Steps {
    # A group of steps that left an error record has no facts: every key of the group then reads
    # 'steps failed: <the first error>', so its own tests fail and the other groups are not touched.
    if ($Error.Count -gt 0) {
        $first = 'steps failed: ' + (([string]$Error[$Error.Count - 1]) -replace '[^\x20-\x7E]', '?')
        foreach ($key in @($script:groupKeys)) { [Console]::Out.WriteLine('FACT|' + $key + '=' + $first) }
    }
    $script:groupKeys.Clear(); $Error.Clear()
}
Close-Steps

$keeper = Get-BotEntry $m 'keeper-bot'
$plain = Get-BotEntry $m 'plain-bot'
$side = '"C:\Python313\python.exe" C:\bots\keeper-bot\side_job.py comment match 42'
$own = '"C:\Python313\pythonw.exe" "C:\bots\keeper-bot\bot.py"'

# ---- keep_processes: one row at a time, for the bot that lists the script and for the same bot without the key ----
foreach ($row in @($m.rows)) {
    Reset-Machine
    Add-Row 1000001 1000099 $row.name $row.cmd
    Out-Fact ('keeper_selects_' + $row.key) (@(Get-BotProcs $keeper).Count -eq 1)
    Out-Fact ('plain_selects_' + $row.key) (@(Get-BotProcs $plain).Count -eq 1)
}

# only the side process runs
Reset-Machine
Add-Row 1000003 1000099 'python.exe' $side
Out-Fact 'one_name_selects_the_side_process' (@(Get-BotProcs (Get-BotEntry $m 'one-name-bot')).Count -eq 1)
Out-Fact 'empty_list_selects_the_side_process' (@(Get-BotProcs (Get-BotEntry $m 'empty-list-bot')).Count -eq 1)
Out-Fact 'keeper_side_process_taken_for_a_started_bot' (@(Wait-BotProc $keeper 1 0).Count)
Out-Fact 'plain_side_process_taken_for_a_started_bot' (@(Wait-BotProc $plain 1 0).Count)

# a script in a subfolder is listed by its path below the bot folder; the same name in the bot folder stays the bot's
Reset-Machine
Add-Row 1000003 1000099 'python.exe' '"C:\Python313\python.exe" "C:\bots\keeper-bot\tools\side_job.py"'
Add-Row 1000005 1000099 'python.exe' $side
Out-Fact 'selected_with_a_subfolder_script_listed' (@(Get-BotProcs (Get-BotEntry $m 'subfolder-bot') | ForEach-Object { $_.ProcessId }) -join ',')

# the listed name runs from another folder, next to the bot itself
Reset-Machine
Add-Row 1000001 1000099 'pythonw.exe' $own
Add-Row 1000003 1000099 'python.exe' '"C:\Python313\python.exe" "C:\bots\other-bot\side_job.py"'
Out-Fact 'keeper_selected_beside_a_namesake' (@(Get-BotProcs $keeper | ForEach-Object { $_.ProcessId }) -join ',')

# the bot is stopped while its side process works
foreach ($who in @('keeper', 'plain')) {
    Reset-Machine
    Add-Row 1000001 1000099 'pythonw.exe' $own
    Add-Row 1000003 1000001 'python.exe' $side
    if ($who -eq 'keeper') { Stop-BotProcs $keeper ${function:Log} } else { Stop-BotProcs $plain ${function:Log} }
    Out-Fact ($who + '_stop_killed') (@($script:killed) -join ',')
    Out-Fact ($who + '_stop_left') (Get-Left)
    Out-Fact ($who + '_stop_log') ($script:lines -join ' / ')
}

# the idle wait: this bot's folder is a real one, with a busy flag in it
$idle = Get-BotEntry $m 'idle-bot'
$idleSide = '"C:\Python313\python.exe" "' + $idle.dir + '\side_job.py"'
Reset-Machine
Add-Row 1000003 1000099 'python.exe' $idleSide
Wait-BotIdle $idle 3 ${function:Log}
Out-Fact 'idle_with_only_the_side_process' ($script:lines -join ' / ')
Reset-Machine
Add-Row 1000001 1000099 'pythonw.exe' ('"C:\Python313\pythonw.exe" "' + $idle.dir + '\bot.py"')
Add-Row 1000003 1000001 'python.exe' $idleSide
Wait-BotIdle $idle 3 ${function:Log}
Out-Fact 'idle_with_the_bot_running' ($script:lines -join ' / ')
Close-Steps

# ---- install-task.ps1: the old task is removed while the bot works ----
function Set-RestoringBot {
    # as in the first run: the task's root process is the bot's own python, a restore step runs under it
    Reset-Machine
    Add-Row 1000001 1000099 'pythonw.exe' '"C:\Python313\pythonw.exe" "C:\bots\kids-bot\bot.py"'
    Add-Row 1000003 1000001 'pg_restore.exe' 'pg_restore.exe --dbname=demo'
    Add-Row 1000005 1000003 'conhost.exe' 'conhost.exe 0x4'
    Add-Row 1000007 1000097 'pg_restore.exe' 'pg_restore.exe --dbname=other'
}
function Get-ReinstallSequence {
    # the script's own lines around the removal of the old task: the block of lines
    # that holds Unregister-ScheduledTask, up to its Stop-BotProcs call
    $src = [IO.File]::ReadAllLines((Join-Path $Deploy 'install-task.ps1'))
    $at = -1
    for ($i = 0; $i -lt $src.Length; $i++) {
        if ($src[$i] -match 'Unregister-ScheduledTask -TaskName \$e\.task') { $at = $i; break }
    }
    if ($at -lt 0) { return $null }
    $from = $at
    while ($from -gt 0 -and $src[$from - 1].Trim() -ne '') { $from-- }
    for ($i = $at; $i -lt $src.Length; $i++) {
        if ($src[$i] -match 'Stop-BotProcs \$e') { return ($src[$from..$i] -join "`n") }
    }
    return $null
}
function Invoke-Reinstall([string]$Key) {
    $seq = Get-ReinstallSequence
    if ($seq -match 'Environment|New-ScheduledTask|Start-ScheduledTask') { $seq = $null }   # the removal and the kill only
    $script:printed.Clear()
    if ($seq) { $e = $kidsBot; Invoke-Expression $seq } else { Out-Fact ($Key + '_sequence') 'not-found' }
    Out-Fact ($Key + '_left') (Get-Left)
    Out-Fact ($Key + '_killed') (@($script:killed) -join ',')
    Out-Fact ($Key + '_printed') ($script:printed -join ' / ')
}
Set-RestoringBot
$script:onUnregister = { Remove-Row 1000001 }
Invoke-Reinstall 'reinstall_root_gone'
Set-RestoringBot
$script:onUnregister = { }
Invoke-Reinstall 'reinstall_root_alive'
Close-Steps

# ---- self-restart.ps1: what the chat that asked for the restart is told ----
function Get-AfterStart {
    # the script's own lines: from its wait for the new process up to the line before the fingerprint copy is dropped
    $src = [IO.File]::ReadAllLines((Join-Path $Deploy 'self-restart.ps1'))
    $from = -1
    for ($i = 0; $i -lt $src.Length; $i++) {
        if ($from -lt 0) { if ($src[$i] -match '^\$proc = @\(Wait-BotProc \$e\)') { $from = $i } }
        elseif ($src[$i] -match 'Remove-FingerprintCopy') { return ($src[$from..($i - 1)] -join "`n") }
    }
    return $null
}
function Invoke-AfterStart([string]$Key, [string]$Name, [long]$Chat, [bool]$Started) {
    $e = Get-BotEntry $m $Name
    Reset-Machine
    $script:sent.Clear()
    if ($Started) { Add-Row 1000001 1000099 'pythonw.exe' ('"C:\Python313\pythonw.exe" "' + $e.dir + '\bot.py"') }
    $NotifyChatId = $Chat
    $seq = Get-AfterStart
    if ($seq -match 'Scheduled|Environment') { $seq = $null }   # the wait and the notice only
    if ($seq) { Invoke-Expression $seq } else { Out-Fact ($Key + '_sequence') 'not-found' }
    Out-Fact ($Key + '_sent') ($script:sent -join ' / ')
    Out-Fact ($Key + '_log') ($script:lines -join ' / ')
}
Invoke-AfterStart 'no_start_quiet' 'quiet-bot' 987654321 $false
Invoke-AfterStart 'no_start_worded' 'worded-bot' 987654321 $false
Invoke-AfterStart 'no_start_muted' 'muted-bot' 987654321 $false
Invoke-AfterStart 'no_start_no_chat' 'quiet-bot' 0 $false
Invoke-AfterStart 'no_start_tokenless' 'tokenless-bot' 987654321 $false
Invoke-AfterStart 'started_worded' 'worded-bot' 987654321 $true
Invoke-AfterStart 'started_quiet' 'quiet-bot' 987654321 $true

Close-Steps

# ---- a keep_processes that is neither a name nor a list of names (every refusal is an error record of its own) ----
foreach ($key in @($m.bad)) {
    try { [void](Get-BotEntry $m ('bad-' + $key)); Out-Fact ('entry_' + $key) 'accepted' }
    catch { Out-Fact ('entry_' + $key) ('refused: ' + $_) }
}
'''


@pytest.fixture(scope="module")
def more_facts(tmp_path_factory):
    head, marker, _ = SCENARIO.partition("# ---- which process is the bot's: one row at a time ----")
    assert marker, "the first step of SCENARIO is not where it was: the second run has no machine to work on"
    work = tmp_path_factory.mktemp("deploy_scripts_more")
    idle_dir = work / "idle-bot"
    idle_dir.mkdir()
    (idle_dir / "busy.flag").write_text("", encoding="ascii")
    bots = dict(CASE["bots"], **MORE_BOTS)
    bots["idle-bot"] = {"dir": str(idle_dir), "task": "IdleBotTask", "busy_flag": "busy.flag",
                        "keep_processes": [KEPT]}
    for key, value in BAD_KEEP.items():
        bots["bad-" + key] = {"dir": r"C:\bots\keeper-bot", "task": "KeeperBotTask", "keep_processes": value}
    case = work / "case.json"
    case.write_text(json.dumps({
        "bots": bots,
        "rows": [{"key": key, "name": name, "cmd": cmd}
                 for table in (KEPT_FORMS, NOT_KEPT_FORMS) for key, (name, cmd) in table.items()],
        "bad": sorted(BAD_KEEP),
    }), encoding="ascii")
    scenario = work / "scenario.ps1"
    scenario.write_text(head + MORE_STEPS, encoding="ascii")
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(scenario),
         "-Deploy", os.path.dirname(deploy_script("_common.ps1")), "-Case", str(case)],
        capture_output=True, timeout=120)
    out = done.stdout.decode("ascii", "replace")
    found = dict(line[5:].split("=", 1) for line in out.splitlines() if line.startswith("FACT|"))
    tail = (out + done.stderr.decode("ascii", "replace"))[-1500:]
    assert found.get("not_replaced") == "", f"a real command was not replaced, nothing was run:\n{tail}"
    return found


def _lines(fact):
    return fact.split(" / ") if fact else []


# ---- processes the manifest tells the scripts to keep ----

@pytest.mark.parametrize("key", sorted(KEPT_FORMS))
def test_a_script_listed_in_keep_processes_is_not_a_process_of_the_bot(more_facts, key):
    assert more_facts["keeper_selects_" + key] == "False"


@pytest.mark.parametrize("key", sorted(KEPT_FORMS))
def test_without_keep_processes_the_same_process_is_the_bots_as_before(more_facts, key):
    assert more_facts["plain_selects_" + key] == "True"


@pytest.mark.parametrize("key", sorted(NOT_KEPT_FORMS))
def test_a_listed_name_that_is_not_the_whole_script_path_keeps_nothing(more_facts, key):
    assert more_facts["keeper_selects_" + key] == "True"


def test_a_single_name_in_keep_processes_works_as_a_list_of_one(more_facts):
    assert more_facts["one_name_selects_the_side_process"] == "False"


def test_an_empty_keep_processes_list_changes_nothing(more_facts):
    assert more_facts["empty_list_selects_the_side_process"] == "True"


def test_a_script_in_a_subfolder_is_kept_when_listed_by_its_path_below_the_bot_folder(more_facts):
    # two rows: tools\side_job.py, which the list names, and side_job.py of the bot folder, which it does not
    assert more_facts["selected_with_a_subfolder_script_listed"] == "1000005"


def test_a_listed_name_run_from_another_folder_does_not_change_the_selection(more_facts):
    assert more_facts["keeper_selected_beside_a_namesake"] == ROOT


def test_a_kept_process_survives_the_stop_of_the_bot(more_facts):
    assert more_facts["keeper_stop_killed"] == ROOT
    assert more_facts["keeper_stop_left"] == CHILD
    assert _lines(more_facts["keeper_stop_log"]) == ["killing leftover pythonw.exe PID " + ROOT]


def test_without_keep_processes_the_side_process_ends_with_the_bot_as_before(more_facts):
    assert more_facts["plain_stop_killed"] == ROOT + "," + CHILD
    assert more_facts["plain_stop_left"] == ""


def test_a_kept_process_does_not_confirm_that_the_bot_has_started(more_facts):
    assert more_facts["keeper_side_process_taken_for_a_started_bot"] == "0"


def test_without_keep_processes_the_side_process_confirms_a_start_as_before(more_facts):
    assert more_facts["plain_side_process_taken_for_a_started_bot"] == "1"


def test_a_kept_process_alone_does_not_hold_the_idle_wait(more_facts):
    assert _lines(more_facts["idle_with_only_the_side_process"]) == ["bot process gone - proceeding"]


def test_the_idle_wait_still_waits_for_a_bot_that_runs_beside_its_kept_process(more_facts):
    assert _lines(more_facts["idle_with_the_bot_running"]) == ["WARN: idle-wait cap 3s hit, forcing restart"]


@pytest.mark.parametrize("key", sorted(BAD_KEEP))
def test_a_keep_processes_that_is_not_a_name_or_a_list_of_names_is_refused_with_the_manifest(more_facts, key):
    assert more_facts["entry_" + key].startswith(f"refused: bot 'bad-{key}': 'keep_processes' must be ")


# ---- a task installed again over a working bot ----

def test_children_named_in_the_manifest_end_when_the_task_of_a_working_bot_is_installed_again(more_facts):
    left = more_facts["reinstall_root_gone_left"].split(",")
    assert CHILD not in left and GRANDCHILD not in left, "the bot's child outlived the removal of the task"
    assert left == [STRANGER]  # a process of the same name that is not the bot's child stays
    assert f"killing the bot's pg_restore.exe PID {CHILD} with its subprocesses" in _lines(
        more_facts["reinstall_root_gone_printed"])


def test_a_bot_that_outlives_the_removal_of_its_task_ends_with_its_children_as_before(more_facts):
    assert more_facts["reinstall_root_alive_left"].split(",") == [STRANGER]
    assert more_facts["reinstall_root_alive_killed"].split(",") == [ROOT, CHILD]


# ---- the notice of a start that did not happen ----

def test_a_start_that_did_not_happen_is_told_with_the_built_in_text_when_the_manifest_has_none(more_facts):
    chat, _, text = more_facts["no_start_quiet_sent"].partition(":")
    assert chat == CHAT, "nothing was sent to the chat that asked for the restart"
    assert text and text.isascii() and not set("<>&") & set(text)   # the notice goes out as HTML
    assert "self-restart.log" in text
    assert "WARN: no bot process after ~60s" in _lines(more_facts["no_start_quiet_log"])


def test_the_waiting_text_of_the_manifest_replaces_the_built_in_one(more_facts):
    assert more_facts["no_start_worded_sent"] == CHAT + ":" + WAITING


def test_an_empty_waiting_text_switches_the_notice_off_and_the_log_says_so(more_facts):
    assert more_facts["no_start_muted_sent"] == ""
    assert "notify skipped: notify.waiting is empty in the manifest" in _lines(more_facts["no_start_muted_log"])


def test_a_failed_start_with_no_chat_to_notify_leaves_a_line_in_the_log(more_facts):
    assert more_facts["no_start_no_chat_sent"] == ""
    assert "notify skipped: no chat to notify" in _lines(more_facts["no_start_no_chat_log"])


def test_a_failed_start_of_a_bot_without_a_token_names_the_missing_variable_in_the_log(more_facts):
    assert more_facts["no_start_tokenless_sent"] == ""
    assert "notify skipped: no NO_TOKEN_OF_THIS_BOT in Machine env" in _lines(more_facts["no_start_tokenless_log"])


def test_a_confirmed_start_sends_the_back_online_text_as_before(more_facts):
    assert more_facts["started_worded_sent"] == CHAT + ":" + BACK_ONLINE
    log = _lines(more_facts["started_worded_log"])
    assert log[0] == "restarted OK, new PID(s): " + ROOT
    assert not [line for line in log if line.startswith("notify skipped")]


def test_a_confirmed_start_without_a_back_online_text_stays_silent_as_before(more_facts):
    assert more_facts["started_quiet_sent"] == ""
    assert _lines(more_facts["started_quiet_log"]) == ["restarted OK, new PID(s): " + ROOT]
