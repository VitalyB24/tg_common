# restart-task.ps1 -Bot <name>[,<name>...] | -All  [-Redock] [-NoCompile]
#
# Human-driven restart of one or more bots after a code change. The tasks run
# as SYSTEM, so administrator rights are needed: started without them the
# script re-launches itself elevated (one UAC prompt) and prints the report the
# elevated run wrote to -ReportFile, since that window's output is not visible
# to the caller.
#
# Per bot: a syntax check of bot.py (a broken file must not take a working bot
# down); the task is looked up first and the bot is left alone when it is
# missing (never leave a bot dead with no way to relaunch it); the busy flag,
# if the manifest names one, is honoured up to -BusyWaitSeconds (600 s; a flag
# without a live child process from child_processes counts as stale); stop,
# kill leftovers, start, wait for the new process, task state and log tail.
# The bot's block opens with the code it is restarted on: the checkout id of
# the bot folder (or its newest .py file when it is not a checkout) and the
# ids of the shared tg_common and tg-calendar checkouts.
# While the elevated run works, its report is echoed line by line, so a long
# wait for a busy bot is visible rather than a hang.
# -Redock re-attaches the owners' bottom reply keyboard after the start: a bot
# with "redock": "send" gets a notice with its keyboard, one with
# "redock": "fingerprint" gets its fingerprint file reset while stopped (the
# copy taken before the reset is removed once the new process is confirmed).

param(
    [string[]]$Bot,
    [switch]$All,
    [switch]$Redock,
    [switch]$NoCompile,
    [int]$BusyWaitSeconds = 600,
    [string]$Manifest,
    [string]$ReportFile,
    [switch]$NoElevate
)

$ErrorActionPreference = 'Continue'
. "$PSScriptRoot\_common.ps1"

function Write-ReportTail([string]$Path, [int]$Shown) {
    # Print the report lines not shown yet; returns the new count. The read
    # shares the file with the elevated writer (Read-ReportLines), so this echo
    # never makes one of its appends fail; a read that cannot open the file at
    # all just waits for the next tick.
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $Shown }
    try { $lines = @(Read-ReportLines $Path) } catch { return $Shown }
    if ($lines.Count -gt $Shown) {
        $lines[$Shown..($lines.Count - 1)] | ForEach-Object { Write-Host $_ }
        return $lines.Count
    }
    return $Shown
}

$m = Read-Manifest (Get-ManifestPath $Manifest)
# Invoked with -File, "-Bot a,b" arrives as one string: split it here.
if ($All) { $names = Get-BotNames $m }
else { $names = @($Bot | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
if ($names.Count -eq 0) { throw 'give -Bot <name>[,<name>] or -All' }
foreach ($n in $names) { [void](Get-BotEntry $m $n) }   # fail on a typo before touching anything

if (-not (Test-Admin)) {
    if ($NoElevate) { throw 'administrator rights are required (the tasks run as SYSTEM)' }
    if (-not $ReportFile) {
        $ReportFile = Join-Path $env:TEMP ('tg-restart-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.txt')
    }
    $argList = @('-NoProfile', '-ExecutionPolicy', 'RemoteSigned', '-File', ('"' + $PSCommandPath + '"'),
                 '-ReportFile', ('"' + $ReportFile + '"'), '-NoElevate', '-BusyWaitSeconds', $BusyWaitSeconds)
    if ($All) { $argList += '-All' } else { $argList += @('-Bot', ($names -join ',')) }
    if ($Redock) { $argList += '-Redock' }
    if ($NoCompile) { $argList += '-NoCompile' }
    if ($Manifest) { $argList += @('-Manifest', ('"' + $Manifest + '"')) }
    # Hidden: a visible console invites a click, and a console in QuickEdit
    # selection mode blocks every write of the script until Esc is pressed.
    # The report file carries the output anyway.
    try {
        $proc = Start-Process -FilePath powershell -Verb RunAs -PassThru -WindowStyle Hidden -ArgumentList $argList
    } catch {
        Write-Host ('elevation declined or failed: ' + $_)
        exit 1
    }
    # Echo the report as it grows: the elevated window is hidden, and a bot
    # finishing its turn can keep the run waiting for minutes.
    $shown = 0
    while (-not $proc.HasExited) {
        Start-Sleep -Seconds 1
        $shown = Write-ReportTail $ReportFile $shown
    }
    Start-Sleep -Milliseconds 500
    $shown = Write-ReportTail $ReportFile $shown
    if ($shown -eq 0) { Write-Host 'no report written (UAC declined or the elevated run failed early)' }
    exit
}

function Log($msg) {
    $line = '{0} {1}' -f (Get-Date -Format 'HH:mm:ss'), $msg
    Write-Host $line
    # Retried append: the caller reads the report while this run writes it.
    if ($ReportFile) { [void](Add-ReportLine $ReportFile $line) }
}

Log ("elevated as " + (whoami))
foreach ($n in $names) {
    $e = Get-BotEntry $m $n
    Log ("=== " + $n + " (" + $e.task + ") ===")
    Log ('code: ' + (Get-CodeStamp $e))
    if (-not $NoCompile) {
        $py = Get-PythonExe $m 'python.exe'
        & $py -m py_compile (Join-Path $e.dir 'bot.py') 2>&1 | ForEach-Object { Log ('  ' + $_) }
        if ($LASTEXITCODE -ne 0) { Log 'SYNTAX CHECK FAILED - bot left running on the old code'; continue }
        Log 'syntax OK'
    }
    $task = Get-ScheduledTask -TaskName $e.task -ErrorAction SilentlyContinue
    if (-not $task) { Log ('ABORT: task ' + $e.task + ' not found - not killing anything'); continue }
    Wait-BotIdle $e $BusyWaitSeconds ${function:Log}
    # Taken before the stop: afterwards the children of a pythonw-launched bot have no live parent to be found by.
    $kids = @(Get-BotChildren $e)
    Log 'stopping task'
    Stop-ScheduledTask -TaskName $e.task -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
    Stop-BotProcs $e ${function:Log} $kids
    if ($Redock -and $e.redock -eq 'fingerprint') { Reset-KeyboardFingerprints $e ${function:Log} }
    Start-Sleep -Seconds 1
    Log 'starting task'
    Start-ScheduledTask -TaskName $e.task -ErrorAction SilentlyContinue
    $p = @(Wait-BotProc $e)
    if ($p.Count -gt 0) {
        $first = $p | Select-Object -First 1
        Log ('OK new PID(s): ' + (($p | ForEach-Object { $_.ProcessId }) -join ',') + ' started ' + $first.CreationDate)
    } else {
        Log 'WARN: no bot process after ~60s (a launcher waiting for the network, or a start failure - see the log tail)'
    }
    if ($Redock -and $e.redock -eq 'fingerprint') { Remove-FingerprintCopy $e ($p.Count -gt 0) ${function:Log} }
    Write-TaskState $e ${function:Log}
    if ($Redock -and $e.redock -eq 'send' -and $p.Count -gt 0) {
        Start-Sleep -Seconds 3
        $kb = Get-BotKeyboard $m $e ${function:Log}
        foreach ($cid in Get-OwnerChatIds $e) { Send-BotMessage $e $cid $e.notify.back_online $kb ${function:Log} }
    }
}
Log '=== done ==='
