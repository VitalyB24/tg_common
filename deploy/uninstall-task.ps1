# uninstall-task.ps1 -Bot <name> - stop and unregister a bot's Scheduled Task
# and kill any live process of the bot. Requires Administrator.

param(
    [Parameter(Mandatory = $true)][string]$Bot,
    [string]$Manifest
)

$ErrorActionPreference = 'Continue'
. "$PSScriptRoot\_common.ps1"

if (-not (Test-Admin)) {
    Write-Host 'ERROR: run this script as Administrator (UAC elevation required).' -ForegroundColor Red
    exit 1
}

$m = Read-Manifest (Get-ManifestPath $Manifest)
$e = Get-BotEntry $m $Bot
# Taken before the stop: afterwards the children of a pythonw-launched bot have no live parent to be found by.
$kids = @(Get-BotChildren $e)

try {
    Stop-ScheduledTask -TaskName $e.task -ErrorAction Stop
    Write-Host 'Task stopped.'
} catch {
    Write-Host 'Task was not running.'
}
try {
    Unregister-ScheduledTask -TaskName $e.task -Confirm:$false -ErrorAction Stop
    Write-Host ("Task '" + $e.task + "' unregistered.")
} catch {
    Write-Host 'No task to unregister.'
}
Stop-BotProcs $e { param($msg) Write-Host $msg } $kids
Write-Host 'Done.'
