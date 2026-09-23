# list-users.ps1 [-Bot <name>[,<name>]] - who may talk to each bot: the
# permanent whitelist from the environment and the guests admitted with
# /auth (authorized_chats.json in the bot folder), names resolved through
# the Bot API getChat. Read-only, no administrator rights required.

param(
    [string[]]$Bot,
    [string]$Manifest
)

$ErrorActionPreference = 'Continue'
. "$PSScriptRoot\_common.ps1"

$m = Read-Manifest (Get-ManifestPath $Manifest)
if ($Bot) { $names = @($Bot | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ }) }
else { $names = Get-BotNames $m }

function Resolve-ChatName([string]$Token, [int64]$ChatId) {
    if (-not $Token) { return '' }
    try {
        $r = Invoke-RestMethod -Uri ("https://api.telegram.org/bot" + $Token + "/getChat?chat_id=" + $ChatId) -TimeoutSec 6 -ErrorAction Stop
        if ($r.ok) {
            $c = $r.result
            $parts = @()
            if ($c.first_name) { $parts += $c.first_name }
            if ($c.last_name) { $parts += $c.last_name }
            if ($c.username) { $parts += ('@' + $c.username) }
            if ($c.title) { $parts += $c.title }
            return ($parts -join ' ').Trim()
        }
    } catch { return '' }
    return ''
}

function Write-Ids([string]$Token, $Ids) {
    if (@($Ids).Count -eq 0) { Write-Host '    (none)' -ForegroundColor DarkGray; return }
    foreach ($id in $Ids) {
        $name = Resolve-ChatName $Token ([int64]$id)
        if ($name) { Write-Host ('    {0,-15} {1}' -f $id, $name) } else { Write-Host ('    {0}' -f $id) }
    }
}

foreach ($n in $names) {
    $e = Get-BotEntry $m $n
    Write-Host ''
    Write-Host ('=== ' + $n + ' ===') -ForegroundColor Cyan
    $token = Get-EnvAny $e.env.token
    if (-not $token) { Write-Host ('  (no token in env var ' + $e.env.token + ')') -ForegroundColor Red; continue }
    Write-Host '  Permanent (env whitelist):' -ForegroundColor Yellow
    Write-Ids $token (Get-OwnerChatIds $e)
    Write-Host '  Via /auth (dynamic):' -ForegroundColor Yellow
    $json = Join-Path $e.dir 'authorized_chats.json'
    if (-not (Test-Path -LiteralPath $json)) { Write-Host '    (none)' -ForegroundColor DarkGray; continue }
    try {
        $data = [IO.File]::ReadAllText($json, [Text.Encoding]::UTF8) | ConvertFrom-Json
        Write-Ids $token @($data.chat_ids)
    } catch {
        Write-Host ('    FAIL read ' + $json + ': ' + $_.Exception.Message) -ForegroundColor Red
    }
}
Write-Host ''
