$ErrorActionPreference = "Stop"
while ($true) {
  try {
    $task = Get-ScheduledTask -TaskName "MeterMesh-Autostart"
    if ([string]$task.State -ne "Running") {
      Start-ScheduledTask -TaskName $task.TaskName
    }
  } catch {
    Write-Warning $_.Exception.Message
  }
  Start-Sleep -Seconds 60
}
