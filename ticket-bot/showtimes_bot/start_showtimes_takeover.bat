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

echo Starting ShowTimes takeover CLI...
echo Dedicated Chrome CDP: 127.0.0.1:9333
echo.
"%PYTHON_EXE%" showtimes_bot\run.py --config showtimes_bot\config.yaml
set "EXIT_CODE=%errorlevel%"

if not "%EXIT_CODE%"=="0" (
  echo.
  echo Takeover CLI exited with code %EXIT_CODE%.
  pause
)

popd
exit /b %EXIT_CODE%
