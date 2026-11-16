$ErrorActionPreference = "Stop"
$TaskName = "OneLookPersonalAssistant"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
  Write-Host "[OK] Unregistered Windows Task Scheduler entry '$TaskName'."
} else {
  Write-Host "[INFO] No scheduled task named '$TaskName' found."
}
