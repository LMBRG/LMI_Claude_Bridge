#Requires -Version 5.1
<#
  Stops and removes the bridge's scheduled task. Your settings, state and transcripts in
  %LOCALAPPDATA%\claude-tg-bridge are kept unless you pass -Purge.
  Usage:  powershell -ExecutionPolicy Bypass -File .\uninstall.ps1 [-Purge]
#>
param([switch]$Purge)
$task = 'Claude Telegram Bridge'
$dest = Join-Path $env:LOCALAPPDATA 'claude-tg-bridge'

if (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $task -Confirm:$false
    Write-Host "removed task '$task'"
} else {
    Write-Host "task '$task' was not installed"
}
if ($Purge) {
    Remove-Item -Recurse -Force $dest
    Write-Host "deleted $dest (settings, state and transcripts)"
} else {
    Write-Host "kept $dest - rerun with -Purge to delete it"
}
