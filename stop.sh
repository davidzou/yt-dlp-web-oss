#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PORT:-8080}"
PID_FILE="${PID_FILE:-$SCRIPT_DIR/logs/server.pid}"

PIDS=$(lsof -tiTCP:"$PORT" -sTCP:LISTEN || true)
if [ -z "$PIDS" ] && [ -f "$PID_FILE" ]; then
  FILE_PID=$(cat "$PID_FILE" 2>/dev/null || true)
  if [ -n "$FILE_PID" ] && kill -0 "$FILE_PID" 2>/dev/null; then
    PIDS="$FILE_PID"
  fi
fi

if [ -z "$PIDS" ]; then
  rm -f "$PID_FILE"
  echo "端口 $PORT 上没有正在运行的服务。"
  exit 0
fi

echo "正在停止端口 $PORT 上的服务 (PID: $PIDS)..."
kill $PIDS || true
rm -f "$PID_FILE"
echo "已停止。"
