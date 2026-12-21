# install-task.ps1 -Bot <name> - register (or re-register) a bot's Scheduled Task.
#
#   principal: SYSTEM (LogonType ServiceAccount, RunLevel Highest)
#   triggers:  AtStartup (the bot is up before any user logs in) + a 2-minute
#              repeating trigger as a watchdog: with -MultipleInstances IgnoreNew
#              a live bot makes the re-start a no-op and a dead one is revived
#              within two minutes (RestartCount alone proved unreliable after a
#              native crash)
#   action:    pythonw.exe bot.py (no console window), or a cmd wrapper from the
#              bot folder when the manifest says "launcher": {"type": "cmd", ...}
#
# Environment: the values in "env_sync" are copied from User to Machine scope
# (a SYSTEM process does not see User-scope variables); the values in
# "env_require" must already exist in Machine scope. Requires Administrator.

param(
    [Parameter(Mandatory = $true)][string]$Bot,
    [string]$Manifest
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\_common.ps1"

if (-not (Test-Admin)) {
    Write-Host 'ERROR: run this script as Administrator (UAC elevation required).' -ForegroundColor Red
    exit 1
}

$m = Read-Manifest (Get-ManifestPath $Manifest)
$e = Get-BotEntry $m $Bot
$botPy = Join-Path $e.dir 'bot.py'
if (-not (Test-Path -LiteralPath $botPy)) { throw "bot.py not found at $botPy" }

Write-Host '=== environment ==='
foreach ($n in @($e.env_sync)) {
    if (-not $n) { continue }
    $userVal = [Environment]::GetEnvironmentVariable($n, 'User')
    if (-not $userVal) { Write-Host "  WARN: $n not in User scope; the bot will not work until you set it"; continue }
    $machVal = [Environment]::GetEnvironmentVariable($n, 'Machine')
    if ($machVal -ne $userVal) {
        [Environment]::SetEnvironmentVariable($n, $userVal, 'Machine')
        # The value itself is never printed, whatever the name: a short code would
        # show whole, and a secret is not always called TOKEN, CODE, KEY or PASS.
        Write-Host ("  set Machine $n (" + $userVal.Length + " chars)")
    } else {
        Write-Host "  Machine $n already current"
    }
}
$missing = @()
foreach ($n in @($e.env_require)) {
    if (-not $n) { continue }
    if ([Environment]::GetEnvironmentVariable($n, 'Machine')) { Write-Host "  OK      $n" -ForegroundColor Green }
    else { Write-Host "  MISSING $n" -ForegroundColor Red; $missing += $n }
}
if ($missing.Count -gt 0) {
    Write-Host ("ERROR: missing Machine-scope env vars: {0}" -f ($missing -join ', ')) -ForegroundColor Red
    exit 1
}

if ($e.launcher -and $e.launcher.type -eq 'cmd') {
    $wrapper = Join-Path $e.dir $e.launcher.file
    if (-not (Test-Path -LiteralPath $wrapper)) { throw "launcher wrapper not found: $wrapper" }
    $exe = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $argument = '/c "' + $wrapper + '"'
} else {
    $exe = Get-PythonExe $m 'pythonw.exe'
    $argument = '"' + $botPy + '"'
}

# Taken before the task is removed: afterwards the children of a pythonw-launched bot have no live parent to be found by.
$kids = @(Get-BotChildren $e)
try {
    Unregister-ScheduledTask -TaskName $e.task -Confirm:$false -ErrorAction Stop
    Write-Host 'Old task removed.'
} catch {
    Write-Host 'No previous task.'
}
Stop-BotProcs $e { param($msg) Write-Host $msg } $kids

$action = New-ScheduledTaskAction -Execute $exe -Argument $argument -WorkingDirectory $e.dir
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
# On battery power (a laptop, or a UPS the system shows as a battery) the scheduler's
# defaults refuse to start a task and stop a running one; the bot must do neither.
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 3650) `
    -MultipleInstances IgnoreNew
if ($e.description) { $description = $e.description } else { $description = $Bot + ' (SYSTEM, AtStartup)' }
$task = New-ScheduledTask -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description $description
Register-ScheduledTask -TaskName $e.task -InputObject $task | Out-Null
Write-Host ("Task '" + $e.task + "' registered as SYSTEM (AtStartup, RunLevel=Highest).")

try {
    # Applied AFTER registration: repetition baked into the trigger can be dropped at Register time.
    $bootTrigger = New-ScheduledTaskTrigger -AtStartup
    $repTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
        -RepetitionInterval (New-TimeSpan -Minutes 2) -RepetitionDuration (New-TimeSpan -Days 3650)
    Set-ScheduledTask -TaskName $e.task -Trigger @($bootTrigger, $repTrigger) | Out-Null
    Write-Host 'Added the 2-minute watchdog trigger (IgnoreNew prevents duplicates).'
} catch {
    Write-Host "WARN: could not add the watchdog trigger: $_" -ForegroundColor Yellow
}

Start-ScheduledTask -TaskName $e.task
Start-Sleep -Seconds 8
Write-TaskState $e { param($msg) Write-Host $msg }
Write-Host '--- process owner ---'
Get-BotProcs $e | Where-Object { $_.Name -ne 'cmd.exe' } | ForEach-Object {
    $own = Invoke-CimMethod -InputObject $_ -MethodName GetOwner -ErrorAction SilentlyContinue
    if ($own) { $u = "$($own.Domain)\$($own.User)" } else { $u = '?' }
    Write-Host ('  PID ' + $_.ProcessId + '  owner=' + $u + '  start=' + $_.CreationDate)
}
