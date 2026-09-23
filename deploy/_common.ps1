# Shared helpers for the deploy scripts in this folder. Dot-source it:
#   . "$PSScriptRoot\_common.ps1"
# Windows PowerShell 5.1 compatible, ASCII only (no BOM). Every bot is one entry
# of the manifest (bots.json, see bots.example.json); the scripts take the
# entry's name with -Bot and never hard-code a task name, a folder or a token.
# Any user-facing text (the "back online" notice) comes from the manifest too,
# so the scripts themselves stay ASCII.

$script:DeployDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Get-ManifestPath([string]$Override) {
    if ($Override) { return $Override }
    if ($env:TG_BOTS_MANIFEST) { return $env:TG_BOTS_MANIFEST }
    # The folder above tg_common holds the bot folders; the manifest lives there too.
    $parent = Split-Path (Split-Path $script:DeployDir -Parent) -Parent
    return (Join-Path $parent 'bots.json')
}

function Read-Manifest([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) {
        throw "manifest not found: $Path (copy bots.example.json next to the bot folders and fill it in)"
    }
    $text = [IO.File]::ReadAllText($Path, [Text.Encoding]::UTF8)
    $m = $text | ConvertFrom-Json
    if (-not $m.bots) { throw "manifest has no 'bots' object: $Path" }
    return $m
}

function Get-BotNames($Manifest) {
    return @($Manifest.bots.PSObject.Properties | ForEach-Object { $_.Name })
}

function Get-BotEntry($Manifest, [string]$Name) {
    $prop = $Manifest.bots.PSObject.Properties[$Name]
    if (-not $prop) {
        throw ("unknown bot '{0}'; the manifest lists: {1}" -f $Name, ((Get-BotNames $Manifest) -join ', '))
    }
    $e = $prop.Value
    foreach ($req in @('dir', 'task')) {
        if (-not $e.$req) { throw "bot '$Name': '$req' is required in the manifest" }
    }
    $e | Add-Member -NotePropertyName name -NotePropertyValue $Name -Force
    return $e
}

function Get-BotLeaf($Entry) { return (Split-Path $Entry.dir -Leaf) }

function Get-BotProcs($Entry) {
    # python/pythonw running anything from the bot folder, plus a cmd.exe launcher wrapper of it
    $leaf = Get-BotLeaf $Entry
    $pyPat = '*\' + $leaf + '\*'
    $cmdPat = '*\' + $leaf + '\*.cmd*'
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='cmd.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and (
                ($_.Name -ne 'cmd.exe' -and $_.CommandLine -like $pyPat) -or
                ($_.Name -eq 'cmd.exe' -and $_.CommandLine -like $cmdPat)
            )
        }
}

function Get-ChildKills($Entry, $BotProcs) {
    # Processes named in child_processes whose parent is a bot process. Collected
    # BEFORE the stop: afterwards their parent id points at a dead process.
    if (-not $Entry.child_processes) { return @() }
    $ids = @($BotProcs | ForEach-Object { $_.ProcessId })
    if ($ids.Count -eq 0) { return @() }
    $names = @($Entry.child_processes)
    return @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { ($names -contains $_.Name) -and ($ids -contains $_.ParentProcessId) })
}

function Stop-BotProcs($Entry, $Log) {
    # Stop-ScheduledTask only stops the task's root process; the python child and
    # the bot's own children survive it and keep polling. Kill them by folder.
    $procs = @(Get-BotProcs $Entry)
    $kids = @(Get-ChildKills $Entry $procs)
    foreach ($p in $procs) {
        & $Log ("killing leftover " + $p.Name + " PID " + $p.ProcessId)
        Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
    }
    foreach ($k in $kids) {
        & $Log ("killing the bot's " + $k.Name + " PID " + $k.ProcessId + " with its subprocesses")
        & taskkill.exe /PID $k.ProcessId /T /F 2>&1 | Out-Null
    }
}

function Wait-BotProc($Entry, [int]$Tries = 20, [int]$StepSeconds = 3) {
    for ($i = 0; $i -lt $Tries; $i++) {
        Start-Sleep -Seconds $StepSeconds
        $p = @(Get-BotProcs $Entry | Where-Object { $_.Name -ne 'cmd.exe' })
        if ($p.Count -gt 0) { return $p }
    }
    return @()
}

function Wait-BotIdle($Entry, [int]$MaxSeconds, $Log) {
    # Honour the bot's busy flag (a turn in flight): proceed once the flag is gone
    # or the process has died, capped so a wedged flag cannot block a restart forever.
    if (-not $Entry.busy_flag) { return }
    $flag = Join-Path $Entry.dir $Entry.busy_flag
    $waited = 0
    while ($waited -lt $MaxSeconds) {
        if (-not (Test-Path -LiteralPath $flag)) { & $Log 'bot idle - proceeding'; return }
        $alive = @(Get-BotProcs $Entry | Where-Object { $_.Name -ne 'cmd.exe' })
        if ($alive.Count -eq 0) { & $Log 'bot process gone - proceeding'; return }
        Start-Sleep -Seconds 1
        $waited++
    }
    & $Log ("WARN: idle-wait cap " + $MaxSeconds + "s hit, forcing restart")
}

function Test-Admin {
    $me = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-PythonExe($Manifest, [string]$Exe) {
    if ($Manifest.python) {
        $p = Join-Path $Manifest.python $Exe
        if (Test-Path -LiteralPath $p) { return $p }
    }
    $c = Get-Command $Exe -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    throw "$Exe not found: set 'python' (the interpreter folder) in the manifest or put it on PATH"
}

function Get-MachineEnv([string]$Name) {
    if (-not $Name) { return $null }
    return [Environment]::GetEnvironmentVariable($Name, 'Machine')
}

function Get-EnvAny([string]$Name) {
    $v = Get-MachineEnv $Name
    if (-not $v -and $Name) { $v = [Environment]::GetEnvironmentVariable($Name, 'User') }
    return $v
}

function Get-OwnerChatIds($Entry) {
    $raw = Get-EnvAny $Entry.env.chat_id
    if (-not $raw) { return @() }
    return @($raw -split ',' | ForEach-Object { $_.Trim() } |
        Where-Object { $_ -match '^-?\d+$' } | ForEach-Object { [int64]$_ })
}

function Get-BotKeyboard($Manifest, $Entry, $Log) {
    # Optional: a python expression (run from the bot folder) that prints the
    # reply keyboard as JSON, so a notice can re-dock the bot's bottom menu.
    if (-not $Entry.keyboard_python) { return $null }
    try {
        $py = Get-PythonExe $Manifest 'python.exe'
        Push-Location -LiteralPath $Entry.dir
        try { $out = (& $py -c $Entry.keyboard_python 2>$null) -join '' } finally { Pop-Location }
        if ($LASTEXITCODE -eq 0 -and $out) { return ($out | ConvertFrom-Json) }
        & $Log 'keyboard build gave no output'
    } catch { & $Log ("keyboard build failed: " + $_) }
    return $null
}

function Send-BotMessage($Entry, [int64]$ChatId, [string]$Text, $ReplyMarkup, $Log) {
    if ($ChatId -eq 0 -or -not $Text) { return }
    $tok = Get-MachineEnv $Entry.env.token
    if (-not $tok) { & $Log ("notify skipped: no " + $Entry.env.token + " in Machine env"); return }
    $payload = @{ chat_id = $ChatId; text = $Text; parse_mode = 'HTML' }
    if ($ReplyMarkup) { $payload['reply_markup'] = $ReplyMarkup }
    $body = $payload | ConvertTo-Json -Compress -Depth 10
    $bytes = [Text.Encoding]::UTF8.GetBytes($body)
    try {
        Invoke-RestMethod -Method POST -Uri ("https://api.telegram.org/bot" + $tok + "/sendMessage") `
            -Body $bytes -ContentType 'application/json; charset=utf-8' -TimeoutSec 15 | Out-Null
        & $Log ("notified chat " + $ChatId)
    } catch { & $Log ("notify failed for chat " + $ChatId + ": " + $_) }
}

function Reset-KeyboardFingerprints($Entry, $Log) {
    # A bot that pushes its reply keyboard on start only when the stored fingerprint
    # changed: drop the owners' entries while the bot is stopped, so the next start
    # re-docks their menu. Written without a BOM: a BOM makes the file unreadable
    # for the bot, and an unreadable file means a push to everyone.
    if (-not $Entry.fingerprint_file) { return }
    $path = Join-Path $Entry.dir $Entry.fingerprint_file
    if (-not (Test-Path -LiteralPath $path)) { & $Log 'no fingerprint file - nothing to reset'; return }
    try {
        $text = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8)
        $data = $text | ConvertFrom-Json
        Copy-Item -LiteralPath $path -Destination ($path + '.bak') -Force
        $removed = 0
        foreach ($cid in Get-OwnerChatIds $Entry) {
            $key = [string]$cid
            if ($data.PSObject.Properties[$key]) { $data.PSObject.Properties.Remove($key); $removed++ }
        }
        $json = $data | ConvertTo-Json -Depth 10
        [IO.File]::WriteAllText($path, $json, (New-Object Text.UTF8Encoding($false)))
        & $Log ("fingerprint reset: removed " + $removed + " owner entries")
    } catch { & $Log ("fingerprint reset failed: " + $_) }
}

function Write-TaskState($Entry, $Log) {
    $info = Get-ScheduledTaskInfo -TaskName $Entry.task -ErrorAction SilentlyContinue
    if ($info) {
        & $Log ("task LastRunTime=" + $info.LastRunTime + " LastTaskResult=" + $info.LastTaskResult)
    }
    $logf = Join-Path $Entry.dir 'bot.log'
    if (Test-Path -LiteralPath $logf) {
        & $Log '--- bot.log (last 8 lines) ---'
        Get-Content -LiteralPath $logf -Tail 8 -ErrorAction SilentlyContinue | ForEach-Object { & $Log ('  ' + $_) }
    }
}
