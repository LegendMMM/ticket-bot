#!/usr/bin/env bash
# macOS / Linux: start the cinema dispatch board on http://127.0.0.1:5100
# (double-click in Finder on macOS). First run creates .venv and installs the project.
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

if [ ! -f showtimes_bot/config.yaml ]; then
  cp showtimes_bot/config.example.yaml showtimes_bot/config.yaml
fi

echo "Cinema dispatch board: http://127.0.0.1:5100  (Ctrl+C to stop)"
exec .venv/bin/python -m cinema_app.app "$@"
