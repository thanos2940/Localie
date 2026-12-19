@echo off
setlocal
rem Starts the Localie GUI. Creates the Python environment on first run and installs new
rem requirements after an update (when requirements.txt changed since the last install).
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    where python >nul 2>&1
    if errorlevel 1 goto :no_python
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
    if errorlevel 1 goto :old_python
    echo Creating the Python environment...
    python -m venv .venv || goto :error
)
fc /b requirements.txt ".venv\requirements.installed" >nul 2>&1
if errorlevel 1 (
    echo Installing core requirements...
    ".venv\Scripts\python.exe" -m pip install "fastapi>=0.115" "python-multipart>=0.0.9" "uvicorn[standard]>=0.30" "lz4>=4.3" || goto :error
    echo Installing optional game engine readers...
    call :install_optional "UnityPy>=1.25"
    call :install_optional "TypeTreeGeneratorAPI>=0.0.10"
    call :install_optional "pyooz>=0.0.8"
    call :install_optional "cryptography>=42"
    call :install_optional "zstandard>=0.22"
    copy /y requirements.txt ".venv\requirements.installed" >nul
)
".venv\Scripts\python.exe" -m localie gui %*
if errorlevel 1 goto :gui_error
goto :eof

:install_optional
".venv\Scripts\python.exe" -m pip install %1
if errorlevel 1 (
    echo.
    echo Warning: Optional package %~1 failed to install.
    echo Localie will still start, but games needing %~1 may not scan until it is installed.
    echo.
)
exit /b 0

:no_python
echo.
echo Error: Python 3.11 or newer was not found on PATH.
echo Please install Python 3.11+ from https://www.python.org/downloads/ and check "Add python.exe to PATH".
pause
exit /b 1

:old_python
echo.
echo Error: Localie requires Python 3.11 or newer.
python --version 2>nul
echo Please upgrade Python from https://www.python.org/downloads/ and try again.
pause
exit /b 1

:error
echo.
echo Setup failed. Make sure Python 3.11+ is installed and on PATH.
pause
exit /b 1

:gui_error
echo.
echo Localie exited with an error. See the message above for details.
pause
exit /b 1
