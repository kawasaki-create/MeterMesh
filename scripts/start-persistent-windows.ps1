$ErrorActionPreference = "Continue"

$projectRoot = Split-Path -Parent $PSScriptRoot
$launcherPath = Join-Path $PSScriptRoot "start-windows.ps1"
$logDirectory = Join-Path $env:USERPROFILE ".metermesh"
$logPath = Join-Path $logDirectory "autostart.log"
$windowsPowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"

New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
$launcherArguments = "-NoLogo -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$launcherPath`" -Tailscale"

while ($true) {
  # Task Scheduler can stop this wrapper while leaving the servers alive.
  # Adopt a healthy pair instead of repeatedly starting onto occupied ports.
  $frontendHealthy = $false
  $apiHealthy = $false
  try {
    $page = Invoke-WebRequest -Uri "http://127.0.0.1:8765/" -UseBasicParsing -TimeoutSec 2
    $frontendHealthy = $page.StatusCode -eq 200 -and $page.Content -match "<title>MeterMesh</title>"
  } catch {}
  try {
    $status = Invoke-RestMethod -Uri "http://127.0.0.1:8766/api/unibase/status" -TimeoutSec 2
    $apiHealthy = $null -ne $status.generation -and $null -ne $status.source_sync
  } catch {}
  if ($frontendHealthy -and $apiHealthy) {
    Start-Sleep -Seconds 10
    continue
  }

  # If only half of an orphaned pair survived, clear only this project's
  # servers so the launcher can recreate both. Never stop unrelated listeners.
  $foreignListener = $false
  foreach ($port in @(8765, 8766)) {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
      $processInfo = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
      $commandLine = [string]$processInfo.CommandLine
      $isFrontend = $port -eq 8765 -and $commandLine.Contains((Join-Path $projectRoot "node_modules")) -and $commandLine -match "vite"
      $isApi = $port -eq 8766 -and $commandLine.Contains((Join-Path $projectRoot ".venv")) -and $commandLine -match "dashboard_api\.py"
      if ($isFrontend -or $isApi) {
        Stop-Process -Id $listener.OwningProcess -Force -ErrorAction SilentlyContinue
      } else {
        $foreignListener = $true
      }
    }
  }
  if ($foreignListener) {
    Start-Sleep -Seconds 10
    continue
  }

  $startedAt = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  Add-Content -LiteralPath $logPath -Encoding Unicode -Value "[$startedAt] Starting MeterMesh launcher."

  try {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss-fff"
    $child = Start-Process -FilePath $windowsPowerShell -ArgumentList $launcherArguments `
      -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru `
      -RedirectStandardOutput (Join-Path $logDirectory "launcher-$stamp.stdout.log") `
      -RedirectStandardError (Join-Path $logDirectory "launcher-$stamp.stderr.log")
    $child.WaitForExit()
    $exitCode = $child.ExitCode
    $finishedAt = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logPath -Encoding Unicode -Value "[$finishedAt] Launcher exited with code $exitCode; retrying in 10 seconds."
  } catch {
    $failedAt = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -LiteralPath $logPath -Encoding Unicode -Value "[$failedAt] Launcher error: $($_.Exception.Message)"
  }

  Start-Sleep -Seconds 10
}
