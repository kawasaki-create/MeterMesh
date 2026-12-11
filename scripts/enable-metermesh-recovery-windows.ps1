$ErrorActionPreference = "Stop"
$taskName = "MeterMesh-Autostart"
$task = Get-ScheduledTask -TaskName $taskName

# The launcher retries child failures, but cannot retry after its own process
# is interrupted. An independent scheduler trigger recovers that case too.
# A hidden, long-running watcher recovers the main task without creating a
# PowerShell console every minute. Healthy servers stay in the same process.
$recovery = New-ScheduledTaskTrigger -AtLogOn -User $task.Principal.UserId
$triggers = @($task.Triggers | Where-Object { $_.Id -ne "MeterMesh-Recovery" })
$task.Settings.MultipleInstances = 2 # TASK_INSTANCES_IGNORE_NEW
$hiddenRunner = Join-Path $PSScriptRoot "run-hidden-windows.vbs"
$wscript = Join-Path $env:SystemRoot "System32\wscript.exe"
$mainScript = Join-Path $PSScriptRoot "start-persistent-windows.ps1"
$mainAction = New-ScheduledTaskAction -Execute $wscript `
  -Argument "`"$hiddenRunner`" `"$mainScript`"" `
  -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
Set-ScheduledTask -TaskName $taskName -Action $mainAction -Trigger $triggers -Settings $task.Settings | Out-Null
$checker = Join-Path $PSScriptRoot "check-metermesh-windows.ps1"
$action = New-ScheduledTaskAction -Execute $wscript `
  -Argument "`"$hiddenRunner`" `"$checker`"" `
  -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
  -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName "MeterMesh-Recovery" -Action $action -Trigger $recovery `
  -Principal $task.Principal -Settings $settings -Force `
  -Description "Hidden persistent watcher; checks MeterMesh once a minute without opening command windows." | Out-Null
[pscustomobject]@{ TaskName = "MeterMesh-Recovery"; Mode = "Hidden persistent watcher" }
