# Registers the autonomous Windows Scheduled Task: MT5_Personal_VPS_Sentinel
# Run from an elevated PowerShell prompt (or via powershell -ExecutionPolicy Bypass -File install_task.ps1)

$ErrorActionPreference = "Stop"
$taskName = "MT5_Personal_VPS_Sentinel"
$workDir  = "C:\mt5-vps"
$pythonw  = "C:\mt5-vps\venv\Scripts\pythonw.exe"
$script   = "C:\mt5-vps\sentinel.py"

if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found at $pythonw" }
if (-not (Test-Path $script))  { throw "sentinel.py not found at $script" }

$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory $workDir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$env:USERNAME" -LogonType Interactive -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -WakeToRun `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Principal $principal `
    -Settings $settings `
    -Description "Autonomous 24/7 & 11AM-8PM BDT MT5 Personal VPS Sentinel with RTC auto-wake and power-outage recovery" `
    -Force | Out-Null

Write-Host "Registered Scheduled Task: $taskName"
Get-ScheduledTask -TaskName $taskName | Select-Object TaskName, State, @{N='RunLevel';E={$_.Principal.RunLevel}} | Format-List
Get-ScheduledTaskInfo -TaskName $taskName | Format-List
