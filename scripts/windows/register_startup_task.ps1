$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$BatchFile = Join-Path $RepoRoot "scripts\windows\start_onelook_24x7.bat"
$TaskName = "OneLookPersonalAssistant"

$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$BatchFile`"" -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 365)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force
Write-Host "[OK] Registered Windows Task Scheduler entry '$TaskName' (runs at logon)."
Write-Host "Tip: Run 'tailscale serve --bg 8000' once so your iPhone can open OneLook over private HTTPS."
