@echo off
rem Run autosub in this window. Extra arguments are passed through, e.g. run.bat --selftest
setlocal
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
    echo .venv not found. Run: powershell -ExecutionPolicy Bypass -File scripts\setup.ps1
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m autosub %*
set RC=%ERRORLEVEL%
rem Keep a double-clicked window open if autosub stopped with an error.
if "%~1"=="" if not "%RC%"=="0" pause
exit /b %RC%
