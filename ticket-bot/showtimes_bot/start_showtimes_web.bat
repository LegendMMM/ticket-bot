@echo off
setlocal
set "ROOT_DIR=%~dp0.."
pushd "%ROOT_DIR%" >nul 2>&1
if errorlevel 1 (
  echo Failed to enter project root: %ROOT_DIR%
  pause
  exit /b 1
)

if not exist "showtimes_bot\config.yaml" (
  echo Missing showtimes_bot\config.yaml
  echo Copy showtimes_bot\config.example.yaml to showtimes_bot\config.yaml first.
  pause
  popd
  exit /b 1
)

set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
  set "PYTHON_EXE=python"
)

echo Starting ShowTimes Web UI...
echo URL: http://127.0.0.1:5050
echo Dedicated Chrome CDP: 127.0.0.1:9333
echo Log: showtimes_bot\logs\showtimes_web.log
echo Press Ctrl+C to stop.
echo.
"%PYTHON_EXE%" showtimes_bot\web_app.py --config showtimes_bot\config.yaml --host 127.0.0.1 --port 5050
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
  echo.
  echo Web UI exited with code %EXIT_CODE%.
  echo If port 5050 is occupied, try:
  echo   "%PYTHON_EXE%" showtimes_bot\web_app.py --config showtimes_bot\config.yaml --host 127.0.0.1 --port 5051
  pause
)

popd
exit /b %EXIT_CODE%
