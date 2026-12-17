@echo off
rem Starts the Localie GUI. Creates the Python environment on first run and installs new
rem requirements after an update (when requirements.txt changed since the last install).
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Creating the Python environment...
    python -m venv .venv || goto :error
)
fc /b requirements.txt ".venv\requirements.installed" >nul 2>&1
if errorlevel 1 (
    echo Installing the requirements...
    ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :error
    copy /y requirements.txt ".venv\requirements.installed" >nul
)
".venv\Scripts\python.exe" -m localie gui %*
goto :eof

:error
echo Setup failed. Make sure Python 3.11+ is installed and on PATH.
pause
