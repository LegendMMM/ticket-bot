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

# Run in the background so this Terminal window can be closed; stop it with stop_cinema_app.command.
mkdir -p logs
LOG="logs/cinema_app.log"
echo "===== $(date '+%Y-%m-%d %H:%M:%S') start =====" >> "$LOG"
PYTHONUNBUFFERED=1 nohup .venv/bin/python -m cinema_app.app "$@" < /dev/null >> "$LOG" 2>&1 &
APP_PID=$!
disown "$APP_PID" 2>/dev/null || true

for _ in $(seq 1 150); do
  lsof -ti tcp:5100 -sTCP:LISTEN >/dev/null 2>&1 && break
  if ! kill -0 "$APP_PID" 2>/dev/null; then break; fi
  sleep 0.1
done

if lsof -ti tcp:5100 -sTCP:LISTEN >/dev/null 2>&1; then
  echo "派遣板已在背景執行：http://127.0.0.1:5100"
  echo "紀錄：$(pwd)/$LOG"
  echo "要停止請雙擊 stop_cinema_app.command。這個視窗可以直接關掉。"
else
  echo "[錯誤] 派遣板沒有啟動成功，最後幾行紀錄："
  tail -n 20 "$LOG"
  read -r -p "按 Enter 關閉…" _ || true
  exit 1
fi
