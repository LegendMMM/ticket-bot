$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$url = 'http://127.0.0.1:5092'
try { $status = Invoke-RestMethod "$url/api/status" -TimeoutSec 2 } catch { $status = $null }
if ($status -and $status.service -eq 'skcinemas-assistant-v1') {
    Start-Process $url
    exit 0
}
if (Get-NetTCPConnection -LocalPort 5092 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 5092 is occupied by another service. No process was stopped.'
}
$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Project .venv Python was not found.' }
Start-Process -FilePath $python -ArgumentList '-m','skcinemas_bot.web_app' -WorkingDirectory $root -WindowStyle Hidden
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    Start-Sleep -Milliseconds 300
    try { $status = Invoke-RestMethod "$url/api/status" -TimeoutSec 2 } catch { continue }
    if ($status.service -eq 'skcinemas-assistant-v1') { Start-Process $url; exit 0 }
}
throw 'skcinemas console did not become ready.'
