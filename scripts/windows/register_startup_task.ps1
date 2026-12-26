$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BatchFile = Join-Path $RepoRoot "scripts\windows\start_24x7.bat"
$TaskName = "OneLookPersonalAssistant"

$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$BatchFile`"" -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 2)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force
Write-Host "[OK] Registered Windows Task Scheduler entry '$TaskName' (runs at logon with auto-restart)."
Write-Host "Tip: For 24/7 AC uptime, disable AC sleep (powercfg /change standby-timeout-ac 0) and run 'tailscale serve --bg 8000'."
