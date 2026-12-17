#Requires -Version 5.1
# Install codex-auto-switch on Windows (on-demand via a minutely scheduled task).
# Requires: Python 3.10+ on PATH (or the py launcher), cc-switch CLI and codex CLI on PATH.
$ErrorActionPreference = "Stop"

$Src = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..\..\codex-auto-switch"
if (-not (Test-Path $Src)) { throw "Source script not found: $Src" }

$Python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Python) { $Python = (Get-Command py -ErrorAction SilentlyContinue).Source }
if (-not $Python) { throw "python not found on PATH; install Python 3.10+ first" }

$DestDir = Join-Path $env:LOCALAPPDATA "Programs\codex-auto-switch"
New-Item -ItemType Directory -Force -Path $DestDir | Out-Null
$Script = Join-Path $DestDir "codex-auto-switch.py"
Copy-Item $Src $Script -Force
$ToolsDir = Join-Path $DestDir "tools"
New-Item -ItemType Directory -Force -Path $ToolsDir | Out-Null
$DegradeSrc = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "..\..\tools\degrade-check.py"
if (Test-Path $DegradeSrc) {
    Copy-Item $DegradeSrc (Join-Path $ToolsDir "degrade-check.py") -Force
}

# Seed on-demand config if absent (%APPDATA%\codex-auto-switch\config.json)
$ConfigDir = Join-Path $env:APPDATA "codex-auto-switch"
New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
$Config = Join-Path $ConfigDir "config.json"
if (-not (Test-Path $Config)) {
    Set-Content -Path $Config -Encoding UTF8 -Value "{`n `"exit_when_idle`": true`n}"
}

# Minutely scheduled task running --ensure (starts the detached watcher only while Codex runs)
$TaskName = "CodexAutoSwitchEnsure"
$Tr = "`"$Python`" `"$Script`" --ensure"
& schtasks.exe /create /tn $TaskName /sc minute /mo 1 /tr $Tr /rl LIMITED /f | Out-Null

Write-Host "codex-auto-switch installed (on-demand)."
Write-Host "Script:  $Script"
Write-Host "Config:  $Config"
Write-Host "Task:    $TaskName (schtasks, every 1 minute, runs --ensure)"
Write-Host "The watcher starts within a minute of launching Codex and exits when Codex closes."
Write-Host "Quota overview / TUI:  python `"$Script`" status   |   python `"$Script`" tui"
Write-Host "Uninstall: schtasks /delete /tn $TaskName /f"
