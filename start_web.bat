@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"
title Steam Sale Bot - Web Dashboard

REM 1. Find a working Python 3 interpreter (checks py launcher, python, python3)
set "PY_CMD="
py -3 --version >nul 2>&1
if not errorlevel 1 (
    set "PY_CMD=py -3"
) else (
    python --version >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=python"
    ) else (
        python3 --version >nul 2>&1
        if not errorlevel 1 (
            set "PY_CMD=python3"
        )
    )
)

if not defined PY_CMD (
    echo [ERROR] Python 3.10+ is not installed or not in PATH.
    echo Download Python from https://www.python.org/downloads/ and check "Add Python to PATH".
    pause
    exit /b 1
)

REM 2. Auto-create .env from .env.example on a fresh laptop
if not exist ".env" (
    if exist ".env.example" (
        copy /Y ".env.example" ".env" >nul
        echo Created .env from .env.example.
    )
)

REM 3. Create or reuse a local virtual environment (.venv) for zero-conflict portability
set "RUN_PY=%PY_CMD%"
if not exist ".venv\Scripts\python.exe" (
    echo Creating local virtual environment ^(.venv^)...
    %PY_CMD% -m venv .venv >nul 2>&1
)
if exist ".venv\Scripts\python.exe" (
    set "RUN_PY=.venv\Scripts\python.exe"
)

REM 4. Auto-install required packages if missing
%RUN_PY% -c "import discord, aiohttp, dotenv" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages from requirements.txt...
    %RUN_PY% -m pip install --upgrade pip >nul 2>&1
    %RUN_PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies. Check your internet connection and try again.
        pause
        exit /b 1
    )
)

echo Starting Steam Sale Bot Web Dashboard...
%RUN_PY% web_app.py
echo.
pause
