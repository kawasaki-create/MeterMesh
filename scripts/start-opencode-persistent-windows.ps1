$ErrorActionPreference = "Stop"
$openCodeExe = Join-Path $env:USERPROFILE ".local\bin\opencode.exe"
$logDirectory = Join-Path $env:LOCALAPPDATA "MeterMesh\opencode-server"
$workingDirectory = $env:USERPROFILE
New-Item -ItemType Directory -Force -Path $logDirectory | Out-Null
$supervisorLog = Join-Path $logDirectory "supervisor.log"

while ($true) {
  try {
    if (-not (Test-Path -LiteralPath $openCodeExe)) {
      throw "OpenCode executable not found: $openCodeExe"
    }
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss-fff"
    $stdoutLog = Join-Path $logDirectory "$stamp.stdout.log"
    $stderrLog = Join-Path $logDirectory "$stamp.stderr.log"
    $child = Start-Process -FilePath $openCodeExe -ArgumentList @(
      "serve", "--hostname", "127.0.0.1", "--port", "4096", "--print-logs"
    ) -WorkingDirectory $workingDirectory -WindowStyle Hidden -PassThru `
      -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog
    Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value "[$(Get-Date -Format o)] Started PID $($child.Id); logs: $stamp"
    $child.WaitForExit()
    Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value "[$(Get-Date -Format o)] PID $($child.Id) exited ($($child.ExitCode)); retrying in 10 seconds."
  } catch {
    Add-Content -LiteralPath $supervisorLog -Encoding UTF8 -Value "[$(Get-Date -Format o)] $($_.Exception.Message); retrying in 10 seconds."
  }
  Start-Sleep -Seconds 10
}
