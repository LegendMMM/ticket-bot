#!/usr/bin/env bash
# macOS / Linux: start the VieShow console on http://127.0.0.1:5000
# First run creates .venv and installs the project; later runs just start it.
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
if [ ! -x ".venv/bin/python" ]; then
  echo "[1] Creating .venv with $("$PYTHON" --version)..."
  "$PYTHON" -m venv .venv
  echo "[2] Installing the project (first run only)..."
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -e .
fi

if lsof -nP -iTCP:5000 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port 5000 is already in use (an old console, or macOS AirPlay Receiver)."
  echo "Stop it first, or turn off System Settings > General > AirDrop & Handoff > AirPlay Receiver."
  exit 1
fi

( sleep 2 && open "http://127.0.0.1:5000" >/dev/null 2>&1 || true ) &
echo "Console: http://127.0.0.1:5000  (Ctrl+C to stop)"
exec .venv/bin/python -m ticket_bot web --host 127.0.0.1 --port 5000
