# run-foreground.ps1 -Bot <name> - run a bot in the console for debugging
# (stdout visible, Ctrl+C to stop). Production runs pythonw via the task.

param(
    [Parameter(Mandatory = $true)][string]$Bot,
    [string]$Manifest
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\_common.ps1"

$m = Read-Manifest (Get-ManifestPath $Manifest)
$e = Get-BotEntry $m $Bot
$py = Get-PythonExe $m 'python.exe'
Push-Location -LiteralPath $e.dir
try { & $py bot.py } finally { Pop-Location }
