@echo off
cd /d "%~dp0"
title Steam Sale Bot — Web Dashboard

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python is not installed or not in PATH.
    pause
    exit /b 1
)

python -c "import discord, aiohttp, dotenv" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages from requirements.txt...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

python web_app.py
echo.
pause
