@echo off
setlocal
cd /d "%~dp0"
title MonitorApp

rem Use the Python launcher if present, otherwise python on PATH.
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")

if not exist ".venv\Scripts\python.exe" (
    echo Setting up MonitorApp for the first time, this takes a minute...
    %PY% -m venv .venv
    if errorlevel 1 goto :nopython
)

rem (Re)install packages only when requirements.txt changed since the last install.
fc /b requirements.txt ".venv\requirements.installed" >nul 2>nul
if errorlevel 1 (
    echo Installing packages...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Some packages could not be installed. MonitorApp will still run,
        echo but without curl_cffi stores like Shopify rate-limit you sooner.
        echo.
    ) else (
        copy /y requirements.txt ".venv\requirements.installed" >nul
    )
)

".venv\Scripts\python.exe" main.py %*
if errorlevel 1 pause
goto :eof

:nopython
echo.
echo Python 3.10 or newer is required. Get it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup, then run this again.
pause
