@echo off
setlocal
cd /d "%~dp0"
title MonitorApp

rem This window is only for setting up (first run, changed packages) and for problems.
rem MonitorApp itself runs without a console window, see the end of this file.
rem Keep the start label: the run.bat of version 1.2.0 and older, still running while an
rem update installs this file, comes back in here with goto start.
:start
rem Use the Python launcher if present, otherwise python on PATH.
where py >nul 2>nul && (set "PY=py -3") || (set "PY=python")

rem A .venv that can't run pip is broken: half made (setup was interrupted), or its
rem Python was uninstalled, moved or is on another PC (the folder was copied). Rebuild it.
if exist ".venv\" (
    ".venv\Scripts\python.exe" -m pip --version >nul 2>nul
    if errorlevel 1 (
        echo The Python environment in .venv is broken, rebuilding it...
        rmdir /s /q .venv
        if exist ".venv\" (
            echo.
            echo Could not remove the .venv folder. Close other MonitorApp windows and run this again.
            pause
            goto :eof
        )
    )
)

if not exist ".venv\Scripts\python.exe" (
    %PY% -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>nul
    if errorlevel 1 goto :nopython
    echo Setting up MonitorApp, this takes a minute...
    %PY% -m venv .venv
    if errorlevel 1 (
        rmdir /s /q .venv 2>nul
        echo.
        echo Could not create the Python environment, see the error above.
        pause
        goto :eof
    )
)

rem (Re)install packages only when requirements.txt changed since the last install.
rem Wheels only for curl_cffi: building it from source needs a compiler that almost no
rem PC has (32-bit Python gets an older version that still ships a wheel).
fc /b requirements.txt ".venv\requirements.installed" >nul 2>nul
if errorlevel 1 (
    echo Installing packages...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --prefer-binary --only-binary=curl_cffi -q -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Some packages could not be installed. MonitorApp will still run,
        echo but without curl_cffi stores like Shopify rate-limit you sooner.
        echo.
    ) else (
        copy /y requirements.txt ".venv\requirements.installed" >nul
    )
)

rem No console window: pythonw.exe is Python without one. This file ends right after
rem starting it, so MonitorApp restarts itself after an update (by running this file
rem again, for a changed requirements.txt) and must not expect it from here: the variable
rem is cleared because an older run.bat that came in through the start label has set it.
rem What would be printed in the console goes to data\logs\console.log.
rem To get the console back: set MONITORAPP_CONSOLE=1 before running this file.
if defined MONITORAPP_CONSOLE goto console
if not exist ".venv\Scripts\pythonw.exe" goto console
set "MONITORAPP_LAUNCHER="
start "" ".venv\Scripts\pythonw.exe" main.py %*
goto :eof

:console
rem With a console window this file stays open and starts MonitorApp again when it exits
rem with code 75 (after an update); the variable tells MonitorApp so.
set "MONITORAPP_LAUNCHER=1"
rem An in-app update can replace this file while it runs, and cmd.exe reads a .bat file
rem one line at a time from a byte offset: after Python exits it would read the next line
rem of the NEW file at the old offset, which can be the middle of a line. So everything
rem that runs after Python is on the same line as Python (cmd reads the whole line before
rem it runs any of it) and that line is only left with goto, which looks the label up
rem again in the file as it is now. Exit code 75 = restart: back to the start label, which
rem installs a changed requirements.txt first. (Not 3: a Python that crashes with abort()
rem exits with 3 on Windows.) Keep that line on one line, keep the start label above,
rem and keep 75, in every version of this file: the copy running during an update is old.
".venv\Scripts\python.exe" main.py %* & (if errorlevel 75 if not errorlevel 76 goto start) & (if errorlevel 1 pause) & goto :eof

:nopython
echo.
echo Python 3.10 or newer is required. Get it from https://www.python.org/downloads/
echo and tick "Add python.exe to PATH" during setup, then run this again.
pause
