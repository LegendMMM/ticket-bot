$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$url = 'http://127.0.0.1:5091'
try { $status = Invoke-RestMethod "$url/api/status" -TimeoutSec 2 } catch { $status = $null }
if ($status -and $status.service -eq 'in89-assistant-v1') {
    Start-Process $url
    exit 0
}
if (Get-NetTCPConnection -LocalPort 5091 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 5091 is occupied by another service. No process was stopped.'
}
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Project .venv Python was not found.' }
Start-Process -FilePath $python -ArgumentList '-m','in89_bot.web_app' -WorkingDirectory $root -WindowStyle Hidden
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 300
    try { $status = Invoke-RestMethod "$url/api/status" -TimeoutSec 2 } catch { continue }
    if ($status.service -eq 'in89-assistant-v1') { Start-Process $url; exit 0 }
}
throw 'in89 console did not become ready.'
