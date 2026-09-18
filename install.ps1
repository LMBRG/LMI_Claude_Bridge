#Requires -Version 5.1
<#
  Installs the Claude Code Telegram bridge for the CURRENT Windows user. No admin rights needed.

  - copies the bridge to %LOCALAPPDATA%\claude-tg-bridge (and locks that folder to you)
  - creates bridge.env from the example the first time only - it never overwrites your settings
  - registers a scheduled task that starts the bridge at logon, with no window, and restarts it
    if it crashes; runs on battery too

  Run it again any time to upgrade; your settings and state are kept.
  Usage:  powershell -ExecutionPolicy Bypass -File .\install.ps1
#>
$ErrorActionPreference = 'Stop'
$src  = $PSScriptRoot
$dest = Join-Path $env:LOCALAPPDATA 'claude-tg-bridge'
$task = 'Claude Telegram Bridge'
$me   = "$env:USERDOMAIN\$env:USERNAME"

function Say($m)  { Write-Host "`n== $m" -ForegroundColor Cyan }
function Ok($m)   { Write-Host "   $m" -ForegroundColor Green }
function Warn($m) { Write-Host "   $m" -ForegroundColor Yellow }

function Find-Python {
    # The Microsoft Store 'python' alias is a stub that prints "Python was not found" -
    # asking for sys.executable filters it out.
    foreach ($try in @(@('py', '-3'), @('python'))) {
        $cmd = Get-Command $try[0] -ErrorAction SilentlyContinue
        if (-not $cmd) { continue }
        $extra = @(); if ($try.Count -gt 1) { $extra = $try[1..($try.Count - 1)] }
        try { $out = & $cmd.Source @extra -c 'import sys; print(sys.executable)' 2>$null } catch { continue }
        if ($LASTEXITCODE -eq 0 -and $out -and (Test-Path $out.Trim())) { return $out.Trim() }
    }
    return $null
}

Say 'prerequisites'
$py = Find-Python
if (-not $py) {
    Warn 'Python 3 not found. Install it, open a NEW PowerShell window, and run this again:'
    Warn '   winget install Python.Python.3.12'
    exit 1
}
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pyw)) { Warn "pythonw.exe not found next to $py - a console window will stay open"; $pyw = $py }
Ok "python: $py"

$claude = Get-Command claude -ErrorAction SilentlyContinue
if ($claude) { Ok "claude: $($claude.Source)" }
else { Warn 'claude not found on PATH - install Claude Code, or set CLAUDE_EXE in bridge.env' }

Say "files -> $dest"
New-Item -ItemType Directory -Force -Path $dest, (Join-Path $dest 'state') | Out-Null
foreach ($f in 'tg-bridge.py', 'charter.md', 'README.md', 'bridge.env.example', 'uninstall.ps1') {
    Copy-Item -Force (Join-Path $src $f) (Join-Path $dest $f)
}
$envFile = Join-Path $dest 'bridge.env'
if (Test-Path $envFile) { Ok 'bridge.env exists - kept as is' }
else { Copy-Item (Join-Path $src 'bridge.env.example') $envFile; Ok 'bridge.env created from the example' }

# The folder holds a bot token and possibly a Claude token: only you (and SYSTEM) may read it.
& icacls $dest /inheritance:r /grant:r "${me}:(OI)(CI)F" '*S-1-5-18:(OI)(CI)F' | Out-Null
Ok 'folder locked to your account'

Say "scheduled task '$task'"
$action    = New-ScheduledTaskAction -Execute $pyw -Argument "`"$dest\tg-bridge.py`"" -WorkingDirectory $dest
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User $me
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
               -StartWhenAvailable -MultipleInstances IgnoreNew `
               -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
               -ExecutionTimeLimit ([TimeSpan]::Zero)
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force | Out-Null
Ok 'registered: starts at logon, no window, restarts on crash'

$cfg = Get-Content $envFile -Raw
if ($cfg -match '(?m)^BOT_TOKEN=REPLACE_ME' -or $cfg -match '(?m)^CHAT_ID=REPLACE_ME') {
    Say 'one step left'
    Warn "Fill in BOT_TOKEN and CHAT_ID:   notepad `"$envFile`""
    Warn "Then start it:                    Start-ScheduledTask '$task'"
} else {
    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName $task
    Say 'started'
    Ok 'Your bot should say it is up within ~30 seconds. Send it /help.'
}
Write-Host "`n   Logs: $dest\state\bridge.log"
