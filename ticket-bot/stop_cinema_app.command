#!/usr/bin/env bash
# macOS / Linux: stop the cinema dispatch board started in the background by start_cinema_app.command
# (double-click in Finder on macOS).
set -uo pipefail
cd "$(dirname "$0")"

PIDS="$(lsof -ti tcp:5100 -sTCP:LISTEN 2>/dev/null || true)"
if [ -z "$PIDS" ]; then
  echo "派遣板沒有在執行。"
  read -r -p "按 Enter 關閉…" _ || true
  exit 0
fi

RUNNING="$(curl -s -m 3 http://127.0.0.1:5100/api/jobs | .venv/bin/python -c \
  'import json,sys; print(" ".join(j.get("name") or j["id"] for j in json.load(sys.stdin)["jobs"] if j.get("running")))' \
  2>/dev/null || true)"
if [ -n "$RUNNING" ]; then
  read -r -p "有任務正在跑（$RUNNING），停止派遣板會一起停掉它們。確定要停止嗎？[y/N] " ANSWER || ANSWER=""
  case "$ANSWER" in
    y|Y|yes|YES) ;;
    *) echo "已取消，派遣板繼續執行。"; read -r -p "按 Enter 關閉…" _ || true; exit 0 ;;
  esac
fi

echo "Stopping the dispatch board..."
kill $PIDS 2>/dev/null || true
for _ in $(seq 1 50); do
  lsof -ti tcp:5100 -sTCP:LISTEN >/dev/null 2>&1 || break
  sleep 0.1
done
if lsof -ti tcp:5100 -sTCP:LISTEN >/dev/null 2>&1; then
  kill -9 $PIDS 2>/dev/null || true
fi
echo "派遣板已停止。這個視窗可以關掉了。"
