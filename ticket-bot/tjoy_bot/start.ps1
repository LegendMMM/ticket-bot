$ErrorActionPreference = 'Stop'
$taskDir = $PSScriptRoot
$python = Join-Path $taskDir '..\.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $python)) { throw 'Missing Python environment. See README.md.' }
try {
    $status = Invoke-RestMethod 'http://127.0.0.1:5070/api/status' -TimeoutSec 2
    if ($status.release -eq '2026-09-16T00:00:00+09:00') {
        Start-Process 'http://127.0.0.1:5070'
        exit
    }
    throw 'Port 5070 belongs to another service.'
} catch {
    if (Get-NetTCPConnection -LocalPort 5070 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Port 5070 is in use. No existing process was stopped.'
    }
}
Start-Process -FilePath $python -ArgumentList 'app.py' -WorkingDirectory $taskDir -WindowStyle Hidden -RedirectStandardOutput (Join-Path $taskDir 'server.log') -RedirectStandardError (Join-Path $taskDir 'server-error.log')
for ($attempt = 0; $attempt -lt 50; $attempt++) {
    Start-Sleep -Milliseconds 200
    try {
        $status = Invoke-RestMethod 'http://127.0.0.1:5070/api/status' -TimeoutSec 1
        if ($status.release -eq '2026-09-16T00:00:00+09:00') {
            Start-Process 'http://127.0.0.1:5070'
            exit
        }
    } catch { }
}
throw 'Startup failed. Read server-error.log.'
