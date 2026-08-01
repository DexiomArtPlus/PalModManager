@echo off
title PalModManager
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 "%~dp0palmodmanager.py"
) else (
    where python >nul 2>&1
    if %errorlevel%==0 (
        python "%~dp0palmodmanager.py"
    ) else (
        echo.
        echo Python was not found on this PC.
        echo Install Python 3.11 or newer from https://www.python.org/downloads/
        echo and tick "Add python.exe to PATH" during setup.
        echo.
        pause
        exit /b 1
    )
)

if errorlevel 1 (
    echo.
    echo PalModManager exited with an error. See the message above.
    pause
)
