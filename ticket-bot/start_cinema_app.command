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

# Already open? Restart it (double-click = start or restart), unless a bot is running.
OLD_PIDS="$(lsof -ti tcp:5100 -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$OLD_PIDS" ]; then
  RUNNING="$(curl -s -m 3 http://127.0.0.1:5100/api/jobs | .venv/bin/python -c \
    'import json,sys; print(" ".join(j.get("name") or j["id"] for j in json.load(sys.stdin)["jobs"] if j.get("running")))' \
    2>/dev/null || true)"
  if [ -n "$RUNNING" ]; then
    echo "有任務正在跑（$RUNNING），先在派遣板停止它們再重啟。"
    read -r -p "按 Enter 關閉…" _ || true
    exit 1
  fi
  echo "Restarting: stopping the old dispatch board..."
  kill $OLD_PIDS 2>/dev/null || true
  for _ in $(seq 1 50); do
    lsof -ti tcp:5100 -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 0.1
  done
fi

echo "Cinema dispatch board: http://127.0.0.1:5100  (Ctrl+C to stop)"
exec .venv/bin/python -m cinema_app.app "$@"
