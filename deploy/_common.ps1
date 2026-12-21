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
    foreach ($kept in $e.keep_processes) {
        if ($kept -isnot [string] -or -not $kept.Trim()) {
            throw "bot '$Name': 'keep_processes' must be a script name or a list of script names"
        }
    }
    $e | Add-Member -NotePropertyName name -NotePropertyValue $Name -Force
    return $e
}

function Get-BotLeaf($Entry) { return (Split-Path $Entry.dir -Leaf) }

function Get-RepoRevision([string]$Dir) {
    # Short id of the commit checked out at $Dir, read from .git without git.exe:
    # under SYSTEM git refuses a folder owned by another account. '' when the
    # folder is not a checkout or the id cannot be read.
    $git = Join-Path $Dir '.git'
    $headFile = Join-Path $git 'HEAD'
    if (-not (Test-Path -LiteralPath $headFile)) { return '' }
    try {
        $head = ([IO.File]::ReadAllText($headFile)).Trim()
        if ($head -match '^[0-9a-f]{40}$') { return $head.Substring(0, 7) }   # detached HEAD
        if ($head -notmatch '^ref: (\S+)$') { return '' }
        $ref = $Matches[1]
        $loose = Join-Path $git $ref
        if (Test-Path -LiteralPath $loose) {
            $id = ([IO.File]::ReadAllText($loose)).Trim()
            if ($id -match '^[0-9a-f]{40}$') { return $id.Substring(0, 7) }
        }
        $packed = Join-Path $git 'packed-refs'
        if (Test-Path -LiteralPath $packed) {
            foreach ($line in [IO.File]::ReadAllLines($packed)) {
                if ($line -match ('^([0-9a-f]{40}) ' + [regex]::Escape($ref) + '$')) { return $Matches[1].Substring(0, 7) }
            }
        }
    } catch { }
    return ''
}

function Get-CodeStamp($Entry) {
    # The code a bot is (re)started on, for the report: the checkout id of the bot
    # folder, or the newest .py file in it when the folder is not a checkout, plus
    # the ids of the shared checkouts the bots import from (tg_common, whose deploy
    # folder this is, and tg-calendar next to it).
    $parts = @()
    $rev = Get-RepoRevision $Entry.dir
    if ($rev) { $parts += ('bot ' + $rev) }
    else {
        $newest = Get-ChildItem -LiteralPath $Entry.dir -Filter *.py -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($newest) { $parts += ('bot files as of ' + $newest.LastWriteTime.ToString('yyyy-MM-dd HH:mm') + ' (' + $newest.Name + ')') }
        else { $parts += 'bot ?' }
    }
    $common = Split-Path $script:DeployDir -Parent
    foreach ($dir in @($common, (Join-Path (Split-Path $common -Parent) 'tg-calendar'))) {
        $r = Get-RepoRevision $dir
        if ($r) { $parts += ((Split-Path $dir -Leaf) + ' ' + $r) }
    }
    return ($parts -join ', ')
}

function Test-KeptProcess($Entry, $Proc, [string]$ScriptRx) {
    # keep_processes (optional) names scripts of the bot folder that run as
    # processes of their own and are not the bot - a side job that has to outlive
    # a restart. Such a process is left alone when the bot is stopped and is not
    # taken for the started bot. $ScriptRx is the pattern Get-BotProcs selects a
    # python by: it ends where the script's path below the bot folder begins.
    # That path - up to the closing quote, or up to the first blank when the
    # argument is not quoted - has to equal a listed name; a name that is only
    # a part of it does not count.
    $names = @($Entry.keep_processes | Where-Object { $_ })
    if ($names.Count -eq 0 -or $Proc.CommandLine -notmatch $ScriptRx) { return $false }
    $head = $Matches[0]
    $rest = $Proc.CommandLine.Substring($head.Length)
    $dirLength = ([string]$Entry.dir).TrimEnd('\').Length + 1
    if ($head.Length -gt $dirLength -and $head[$head.Length - $dirLength - 1] -eq '"') { $path = ($rest -split '"')[0] }
    else { $path = ($rest -split '\s')[0] }
    return ($names -contains $path)
}

function Get-BotProcs($Entry) {
    # python/pythonw whose script argument lies in the bot folder, plus a cmd.exe
    # running a launcher wrapper (*.cmd) from it. The whole folder path is compared,
    # and only at the place of the script: a folder of the same name elsewhere (a
    # second clone) and a path into the bot folder handed to another program
    # (pytest, an IDE runner, copy) do not make a process the bot's. Interpreter
    # switches before the script (-u, -X utf8) and the switches of cmd are skipped.
    # In doubt a process is NOT the bot's: the restart then says "no bot process"
    # aloud instead of killing a stranger or confirming a start it did not see.
    $dir = [regex]::Escape(([string]$Entry.dir).TrimEnd('\')) + '\\'
    $pyRx = '^\s*"?(?:[^"]*\\)?pythonw?(?:\.exe)?"?(?:\s+-[XW]\s+[^\s"-]\S*|\s+-[^\s"]+)*\s+"?' + $dir
    $cmdRx = '^\s*"?(?:[^"]*\\)?cmd(?:\.exe)?"?(?:\s+/\S+)*\s+"*' + $dir + '[^"]*\.cmd'
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe' OR Name='cmd.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and (
                ($_.Name -ne 'cmd.exe' -and $_.CommandLine -match $pyRx) -or
                ($_.Name -eq 'cmd.exe' -and $_.CommandLine -match $cmdRx)
            )
        } |
        Where-Object { -not (Test-KeptProcess $Entry $_ $pyRx) }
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

function Get-BotChildren($Entry) {
    # The bot's live children named in child_processes. The scripts take this list
    # BEFORE they stop the task and hand it to Stop-BotProcs: when the task's root
    # process is the bot's own python (launcher pythonw), the stop takes the parent
    # away, and a child without a live parent cannot be found by it any more.
    return @(Get-ChildKills $Entry @(Get-BotProcs $Entry))
}

function Stop-BotProcs($Entry, $Log, $Children = @()) {
    # Stop-ScheduledTask only stops the task's root process; the python child and
    # the bot's own children survive it and keep polling. Kill them by folder.
    # $Children is the list Get-BotChildren gave before the stop; a child from it is
    # killed only while its id still belongs to the same process (same name, same
    # creation time): an id is free for another process once its owner has ended.
    # One that is a bot process itself (a wrapper's python) is killed as such, once.
    $procs = @(Get-BotProcs $Entry)
    $kids = @(Get-ChildKills $Entry $procs)
    $known = @($procs + $kids | ForEach-Object { $_.ProcessId })
    foreach ($c in @($Children | Where-Object { $_ })) {
        if ($known -contains $c.ProcessId) { continue }
        $now = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $c.ProcessId) -ErrorAction SilentlyContinue
        if ($now -and $now.Name -eq $c.Name -and $now.CreationDate -eq $c.CreationDate) { $kids += $c; $known += $c.ProcessId }
    }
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
    # Honour the bot's busy flag (a turn in flight). The flag alone can be stale
    # (a crash leaves it behind), so for a bot that names child_processes "busy"
    # means: the flag is there AND the bot still has a live child of that name
    # (the CLI running the turn); a flag without such a child for a few seconds
    # in a row is stale and does not delay the restart. Capped so a wedged turn
    # cannot block a restart forever; a line every 30 s shows it is waiting.
    if (-not $Entry.busy_flag) { return }
    $flag = Join-Path $Entry.dir $Entry.busy_flag
    $waited = 0
    $noChild = 0
    while ($waited -lt $MaxSeconds) {
        if (-not (Test-Path -LiteralPath $flag)) { & $Log 'bot idle - proceeding'; return }
        $alive = @(Get-BotProcs $Entry | Where-Object { $_.Name -ne 'cmd.exe' })
        if ($alive.Count -eq 0) { & $Log 'bot process gone - proceeding'; return }
        if ($Entry.child_processes) {
            if (@(Get-ChildKills $Entry $alive).Count -eq 0) { $noChild++ } else { $noChild = 0 }
            if ($noChild -ge 5) { & $Log 'busy flag without a live child process - stale, proceeding'; return }
        }
        if ($waited -gt 0 -and ($waited % 30) -eq 0) {
            & $Log ("waiting for the bot to finish its turn (" + $waited + "s)")
        }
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
    # The interpreter's stderr is kept: a build that fails (an import error in
    # the bot's keyboard module, say) is reported with its exit code and the
    # last lines of the error, not just as "no output".
    if (-not $Entry.keyboard_python) { return $null }
    $ErrorActionPreference = 'Continue'   # a stderr line must not abort the build under -EA Stop
    try {
        $py = Get-PythonExe $Manifest 'python.exe'
        Push-Location -LiteralPath $Entry.dir
        # The code goes in on stdin: `-c "<code>"` lets PowerShell 5.1 hand nested
        # double quotes to python.exe unescaped (a silent SyntaxError, no keyboard).
        try { $raw = @($Entry.keyboard_python | & $py - 2>&1) } finally { Pop-Location }
        $code = $LASTEXITCODE
        # 2>&1 delivers the stderr lines as error records among the stdout strings.
        $out = @($raw | Where-Object { $_ -is [string] }) -join ''
        $err = @($raw | Where-Object { $_ -isnot [string] } | ForEach-Object { ([string]$_).TrimEnd() } | Where-Object { $_ })
        if ($code -eq 0 -and $out) { return ($out | ConvertFrom-Json) }
        & $Log ('keyboard build gave no output (exit code ' + $code + ')')
        foreach ($line in @($err | Select-Object -Last 3)) { & $Log ('  ' + $line) }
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
    # The log names the chat by the tail of its id: a restart report gets forwarded.
    $id = [string]$ChatId
    $who = '*' + $id.Substring($id.Length - [Math]::Min(4, [int][Math]::Floor($id.Length / 2)))
    try {
        Invoke-RestMethod -Method POST -Uri ("https://api.telegram.org/bot" + $tok + "/sendMessage") `
            -Body $bytes -ContentType 'application/json; charset=utf-8' -TimeoutSec 15 | Out-Null
        & $Log ("notified chat " + $who)
    } catch { & $Log ("notify failed for chat " + $who + ": " + $_) }
}

function Get-FingerprintCopyPath($Entry) {
    # The copy Reset-KeyboardFingerprints takes before rewriting the file; it lives
    # next to the file and Remove-FingerprintCopy drops it after a confirmed start.
    if (-not $Entry.fingerprint_file) { return $null }
    return ((Join-Path $Entry.dir $Entry.fingerprint_file) + '.bak')
}

function Reset-KeyboardFingerprints($Entry, $Log) {
    # A bot that pushes its reply keyboard on start only when the stored fingerprint
    # changed: drop the owners' entries while the bot is stopped, so the next start
    # re-docks their menu. Written without a BOM: a BOM makes the file unreadable
    # for the bot, and an unreadable file means a push to everyone. A copy of the
    # file is taken first: a failed rewrite puts it back, a confirmed start of the
    # bot removes it (Remove-FingerprintCopy).
    if (-not $Entry.fingerprint_file) { return }
    $path = Join-Path $Entry.dir $Entry.fingerprint_file
    if (-not (Test-Path -LiteralPath $path)) { & $Log 'no fingerprint file - nothing to reset'; return }
    $copy = Get-FingerprintCopyPath $Entry
    $copied = $false
    try {
        $text = [IO.File]::ReadAllText($path, [Text.Encoding]::UTF8)
        $data = $text | ConvertFrom-Json
        Copy-Item -LiteralPath $path -Destination $copy -Force
        $copied = $true
        $removed = 0
        foreach ($cid in Get-OwnerChatIds $Entry) {
            $key = [string]$cid
            if ($data.PSObject.Properties[$key]) { $data.PSObject.Properties.Remove($key); $removed++ }
        }
        $json = $data | ConvertTo-Json -Depth 10
        [IO.File]::WriteAllText($path, $json, (New-Object Text.UTF8Encoding($false)))
        & $Log ("fingerprint reset: removed " + $removed + " owner entries")
    } catch {
        & $Log ("fingerprint reset failed: " + $_)
        if ($copied) {
            try { Copy-Item -LiteralPath $copy -Destination $path -Force; & $Log 'fingerprint file put back from the copy' }
            catch { & $Log ("fingerprint file not put back: " + $_) }
        }
    }
}

function Remove-FingerprintCopy($Entry, [bool]$StartConfirmed, $Log) {
    # The copy has served its purpose once the restarted bot is confirmed running.
    # It stays when the start is not confirmed, so a broken file can still be put
    # back by hand.
    $copy = Get-FingerprintCopyPath $Entry
    if (-not $copy -or -not (Test-Path -LiteralPath $copy)) { return }
    if (-not $StartConfirmed) { & $Log 'fingerprint copy kept: the start is not confirmed'; return }
    try { Remove-Item -LiteralPath $copy -Force; & $Log 'fingerprint copy removed' }
    catch { & $Log ("fingerprint copy not removed: " + $_) }
}

function Write-TaskState($Entry, $Log) {
    $info = Get-ScheduledTaskInfo -TaskName $Entry.task -ErrorAction SilentlyContinue
    if ($info) {
        & $Log ("task LastRunTime=" + $info.LastRunTime + " LastTaskResult=" + $info.LastTaskResult)
    }
    $logf = Join-Path $Entry.dir 'bot.log'
    if (Test-Path -LiteralPath $logf) {
        & $Log '--- bot.log (last 8 lines) ---'
        # The bots write UTF-8; read it as such, or any non-ASCII line comes out garbled.
        Get-Content -LiteralPath $logf -Tail 8 -Encoding UTF8 -ErrorAction SilentlyContinue | ForEach-Object { & $Log ('  ' + $_) }
    }
}

function Get-FullPath([string]$Path) {
    # .NET resolves a relative path against the process directory, not the
    # PowerShell location; this resolves it the PowerShell way, existing or not.
    return $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Path)
}

function Add-ReportLine([string]$Path, [string]$Line) {
    # Append one line to a report file that another process may be reading.
    # Add-Content opens the file exclusively: while the caller that launched
    # the elevated run re-reads the report (once a second, to echo it), or an
    # editor or a tail holds it, the append fails with "used by another
    # process" and the line is simply lost (that is how the code line of one
    # bot went missing from a restart report). This append shares the file
    # ReadWrite, so a reader never blocks it and is never blocked by it; the
    # short retry covers a tool that opened the file exclusively. UTF-8 with a
    # BOM on the first line, as Add-Content -Encoding utf8 wrote it, so a plain
    # Get-Content still reads the non-ASCII log lines right. Returns whether
    # the line landed.
    $full = Get-FullPath $Path
    $bytes = [Text.Encoding]::UTF8.GetBytes($Line + "`r`n")
    for ($try = 0; $try -lt 20; $try++) {
        try {
            $fs = [IO.File]::Open($full, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::ReadWrite)
            try {
                if ($fs.Position -eq 0) { $fs.Write([byte[]](0xEF, 0xBB, 0xBF), 0, 3) }
                $fs.Write($bytes, 0, $bytes.Length)
            } finally { $fs.Dispose() }
            return $true
        } catch {
            Start-Sleep -Milliseconds 50
        }
    }
    return $false
}

function Read-ReportLines([string]$Path) {
    # The complete lines of a report that another process keeps appending to.
    # Opened with FileShare ReadWrite, so this read never denies the writer its
    # append (Get-Content shares Read only). A trailing fragment without its
    # newline is still being written and is left for the next read. Throws
    # when the file cannot be opened at all; the caller decides what to do.
    if (-not (Test-Path -LiteralPath $Path)) { return @() }
    $full = Get-FullPath $Path
    $fs = [IO.File]::Open($full, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
    try {
        $sr = New-Object IO.StreamReader($fs, [Text.Encoding]::UTF8)
        try { $text = $sr.ReadToEnd() } finally { $sr.Dispose() }
    } finally { $fs.Dispose() }
    if (-not $text) { return @() }
    $parts = @($text -split "`r?`n")
    if (-not $text.EndsWith("`n")) {
        if ($parts.Count -le 1) { return @() }
        $parts = @($parts[0..($parts.Count - 2)])
    }
    return @($parts | Where-Object { $_ -ne '' })
}
