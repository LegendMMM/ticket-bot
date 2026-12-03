@echo off
chcp 65001 >nul
setlocal
set "ROOT_DIR=%~dp0.."
pushd "%ROOT_DIR%" >nul 2>&1
if errorlevel 1 (
  echo Failed to enter project root: %ROOT_DIR%
  pause
  exit /b 1
)

set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"

"%PYTHON_EXE%" -m cinema_app.app %*
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" pause

popd
exit /b %EXIT_CODE%
