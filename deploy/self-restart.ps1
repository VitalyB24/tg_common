# self-restart.ps1 -Bot <name> - detached delayed restart of a bot's Scheduled Task.
#
# A bot cannot restart itself directly: killing its own process aborts the
# reply it is sending. So the bot spawns this script DETACHED (WMI
# Win32_Process.Create -> the parent is WmiPrvSE, the spawn survives the death
# of the bot's process tree; tg_common.self_restart builds the command line),
# and the script: sleeps so the in-flight reply flushes; waits for the bot's
# busy flag to clear (if the manifest names one); stops the task; kills the
# leftover python and the bot's own child processes; resets the keyboard
# fingerprints of a "redock": "fingerprint" bot while it is stopped, so its
# owners get the bottom menu re-docked on start; logs the code the bot is
# started on (checkout ids, see Get-CodeStamp); starts the task; waits for
# the new process; sends the "back online" notice (text and optional reply
# keyboard from the manifest) to -NotifyChatId. When no process shows up in
# about a minute, the notice says that instead: notify.waiting of the manifest
# or, without the key, a built-in text (an empty notify.waiting sends nothing).
#
# Runs under the task's account (SYSTEM), so no elevation is needed. ASCII only.

param(
    [Parameter(Mandatory = $true)][string]$Bot,
    [int]$DelaySeconds = 8,
    [long]$NotifyChatId = 0,
    [int]$MaxWaitSeconds = 600,
    [string]$Manifest
)

$ErrorActionPreference = 'Continue'
. "$PSScriptRoot\_common.ps1"

# Until the manifest names the bot folder, log under the temp dir: a failure in
# the two lines below used to leave no file and no notice while the bot had
# already logged "self-restart spawn ok".
$logFile = Join-Path $env:TEMP ("self-restart-" + $Bot + ".log")
function Log($msg) { Add-Content -Path $logFile -Value ("{0} {1}" -f (Get-Date -Format s), $msg) -Encoding utf8 }
try {
    $m = Read-Manifest (Get-ManifestPath $Manifest)
    $e = Get-BotEntry $m $Bot
} catch {
    Log ("FATAL before the bot log exists: " + $_)
    throw
}
$logFile = Join-Path $e.dir 'self-restart.log'

Log "=== self-restart requested; sleeping ${DelaySeconds}s to flush reply ==="
Start-Sleep -Seconds $DelaySeconds
Wait-BotIdle $e $MaxWaitSeconds ${function:Log}
Start-Sleep -Seconds 2

# Taken before the stop: afterwards the children of a pythonw-launched bot have no live parent to be found by.
$kids = @(Get-BotChildren $e)
Log ("stopping " + $e.task)
try { Stop-ScheduledTask -TaskName $e.task -ErrorAction Stop } catch { Log "stop failed: $_" }
Start-Sleep -Seconds 2
Stop-BotProcs $e ${function:Log} $kids
if ($e.redock -eq 'fingerprint') { Reset-KeyboardFingerprints $e ${function:Log} }
Start-Sleep -Seconds 1

Log ('code: ' + (Get-CodeStamp $e))
Log ("starting " + $e.task)
try { Start-ScheduledTask -TaskName $e.task -ErrorAction Stop } catch { Log "start failed: $_" }

$proc = @(Wait-BotProc $e)
if ($proc.Count -gt 0) {
    Log ("restarted OK, new PID(s): " + (($proc | ForEach-Object { $_.ProcessId }) -join ','))
    $kb = Get-BotKeyboard $m $e ${function:Log}
    Send-BotMessage $e $NotifyChatId $e.notify.back_online $kb ${function:Log}
} else {
    Log "WARN: no bot process after ~60s"
    # The chat that asked for the restart is told that the bot did not come up:
    # in the words of notify.waiting when the manifest has the key (an empty
    # string switches the notice off), in the built-in ones otherwise. Nothing
    # waits for the bot after this line, so the built-in text promises no start.
    # A notice that is not sent leaves a line with the reason in the log.
    $text = 'The bot has not come up within a minute after the restart. See self-restart.log and bot.log in the bot folder.'
    if ($e.notify -and $e.notify.PSObject.Properties['waiting']) { $text = [string]$e.notify.waiting }
    if ($NotifyChatId -eq 0) { Log 'notify skipped: no chat to notify' }
    elseif (-not $text) { Log 'notify skipped: notify.waiting is empty in the manifest' }
    else { Send-BotMessage $e $NotifyChatId $text $null ${function:Log} }
}
if ($e.redock -eq 'fingerprint') { Remove-FingerprintCopy $e ($proc.Count -gt 0) ${function:Log} }
Log "=== self-restart done ==="
