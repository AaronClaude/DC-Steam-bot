#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# 1. Find Python 3
if command -v python3 >/dev/null 2>&1; then
  PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
  PY_CMD="python"
else
  echo "[ERROR] Python 3.10+ is not installed. Install it from https://www.python.org/downloads/"
  exit 1
fi

# 2. Auto-create .env on first run
if [ ! -f ".env" ] && [ -f ".env.example" ]; then
  cp ".env.example" ".env"
  echo "Created .env from .env.example."
fi

# 3. Create/reuse isolated .venv (avoids PEP 668 externally-managed-environment issues on macOS/Linux)
if [ ! -x ".venv/bin/python" ]; then
  echo "Creating local virtual environment (.venv)..."
  "$PY_CMD" -m venv .venv
fi

RUN_PY=".venv/bin/python"

# 4. Auto-install dependencies if missing
if ! "$RUN_PY" -c "import discord, aiohttp, dotenv" >/dev/null 2>&1; then
  echo "Installing required packages from requirements.txt..."
  "$RUN_PY" -m pip install --upgrade pip >/dev/null 2>&1 || true
  "$RUN_PY" -m pip install -r requirements.txt
fi

echo "Starting Steam Sale Bot Web Dashboard..."
exec "$RUN_PY" web_app.py
