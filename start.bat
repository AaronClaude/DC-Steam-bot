@echo off
setlocal
cd /d "%~dp0"
title Steam Sale Bot

set "PYTHONDONTWRITEBYTECODE=1"
set "LOCK_FILE=%TEMP%\steam_sale_bot.lock"

REM Single-instance launcher lock: exits immediately if already running
3>&2 2>nul (
    (call :run_app 2>&3) 9>>"%LOCK_FILE%"
)
exit /b 0

:run_app
REM Fast path: reuse existing local virtual environment directly
set "RUN_PY="
if exist ".venv\Scripts\python.exe" set "RUN_PY=.venv\Scripts\python.exe"

if not defined RUN_PY (
    set "PY_CMD="
    py -3 --version >nul 2>&1
    if not errorlevel 1 set "PY_CMD=py -3"
    if not defined PY_CMD (
        python --version >nul 2>&1
        if not errorlevel 1 set "PY_CMD=python"
    )
    if not defined PY_CMD (
        python3 --version >nul 2>&1
        if not errorlevel 1 set "PY_CMD=python3"
    )

    if not defined PY_CMD (
        echo [ERROR] Python 3.10+ is not installed or not in PATH.
        echo Download it from https://www.python.org/downloads/ and check "Add Python to PATH".
        pause
        exit /b 1
    )

    echo Creating virtual environment ^(.venv^)...
    %PY_CMD% -m venv .venv >nul 2>&1
    if exist ".venv\Scripts\python.exe" (
        set "RUN_PY=.venv\Scripts\python.exe"
    ) else (
        set "RUN_PY=%PY_CMD%"
    )
)

REM Install dependencies only if missing
%RUN_PY% -c "import discord, aiohttp, dotenv" >nul 2>&1
if errorlevel 1 (
    echo Installing dependencies from requirements.txt...
    %RUN_PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

echo Starting Steam Sale Bot Web Dashboard...
%RUN_PY% web_app.py
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)
exit /b 0
