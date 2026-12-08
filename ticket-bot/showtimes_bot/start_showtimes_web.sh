#!/usr/bin/env bash
# macOS / Linux: start the ShowTimes console on http://127.0.0.1:5050
# First run creates .venv and installs the project; later runs just start it.
set -euo pipefail
cd "$(dirname "$0")/.."

PYTHON="${PYTHON:-python3}"
if [ ! -x ".venv/bin/python" ]; then
  echo "[1] Creating .venv with $("$PYTHON" --version)..."
  "$PYTHON" -m venv .venv
  echo "[2] Installing the project (first run only)..."
  .venv/bin/python -m pip install --upgrade pip >/dev/null
  .venv/bin/python -m pip install -e .
fi

if [ ! -f showtimes_bot/config.yaml ]; then
  cp showtimes_bot/config.example.yaml showtimes_bot/config.yaml
  echo "Created showtimes_bot/config.yaml from the example."
fi

PORT="${PORT:-5050}"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port $PORT is already in use. Stop the old console, or run: PORT=5051 $0"
  exit 1
fi

( sleep 2 && open "http://127.0.0.1:$PORT" >/dev/null 2>&1 || true ) &
echo "ShowTimes console: http://127.0.0.1:$PORT  (Ctrl+C to stop)"
echo "Dedicated Chrome CDP: 127.0.0.1:9333"
exec .venv/bin/python showtimes_bot/web_app.py --config showtimes_bot/config.yaml --host 127.0.0.1 --port "$PORT"
