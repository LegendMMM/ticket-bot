param([switch]$NoBrowser)
$ErrorActionPreference = 'Stop'
$taskDir = $PSScriptRoot
$projectDir = (Resolve-Path (Join-Path $taskDir '..')).Path
$python = Join-Path $projectDir '.venv\Scripts\python.exe'
$consoleUrl = 'http://127.0.0.1:5090'
$serviceId = 'thsr-booking-assistant-v1'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Missing .venv Python. See thsr_bot/README.md for installation.'
}
try {
    $status = Invoke-RestMethod "$consoleUrl/api/status" -TimeoutSec 2
    if ($status.service -eq $serviceId) {
        if (-not $NoBrowser) { Start-Process $consoleUrl }
        exit 0
    }
} catch { }
if (Get-NetTCPConnection -LocalPort 5090 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 5090 is occupied by another service. No process was stopped.'
}
$stateDir = Join-Path $taskDir 'state'
New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
$process = Start-Process -FilePath $python -ArgumentList '-m', 'thsr_bot.app' -WorkingDirectory $projectDir -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $stateDir 'server.log') -RedirectStandardError (Join-Path $stateDir 'server-error.log')
for ($attempt = 0; $attempt -lt 60; $attempt++) {
    Start-Sleep -Milliseconds 250
    $process.Refresh()
    if ($process.HasExited) { break }
    try {
        $status = Invoke-RestMethod "$consoleUrl/api/status" -TimeoutSec 1
        if ($status.service -eq $serviceId) {
            if (-not $NoBrowser) { Start-Process $consoleUrl }
            exit 0
        }
    } catch { }
}
throw 'Startup failed. Read thsr_bot/state/server-error.log. No existing process was stopped.'
