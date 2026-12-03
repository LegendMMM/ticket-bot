@echo off
setlocal
set "ROOT_DIR=%~dp0.."
pushd "%ROOT_DIR%" >nul 2>&1
if errorlevel 1 exit /b 1
set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
echo Miramar console: http://127.0.0.1:5080
echo Dedicated Chrome CDP: 127.0.0.1:9444
echo Keep this window running. Press Ctrl+C to stop the console.
"%PYTHON_EXE%" miramar_bot\web_app.py
set "EXIT_CODE=%errorlevel%"
if not "%EXIT_CODE%"=="0" pause
popd
exit /b %EXIT_CODE%
