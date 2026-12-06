# Remove the logon task and stop the background autosub.
# Usage: powershell -ExecutionPolicy Bypass -File scripts\uninstall_autostart.ps1
[CmdletBinding()]
param([string]$TaskName = 'autosub-pipeline')

$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
    Write-Host "Scheduled task '$TaskName' is not installed."
    exit 0
}
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Scheduled task '$TaskName' removed." -ForegroundColor Green

# Stopping the task usually ends pythonw; make sure this project's instance is gone.
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$pythonw = (Join-Path $ProjectRoot '.venv\Scripts\pythonw.exe').ToLower()
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -and $_.ExecutablePath.ToLower() -eq $pythonw -and $_.CommandLine -match '-m autosub' } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
        Write-Host "Stopped background autosub (pid $($_.ProcessId))"
    }
