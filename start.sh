#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8080}"
LOG_DIR="${LOG_DIR:-$SCRIPT_DIR/logs}"
LOG_FILE="${LOG_FILE:-$LOG_DIR/server.log}"
PID_FILE="${PID_FILE:-$LOG_DIR/server.pid}"

export DISABLE_REMOTE_EJS="${DISABLE_REMOTE_EJS:-1}"
export YTDLP_BASE_DIR="$SCRIPT_DIR"
export YTDLP_CONFIG_DIR="$SCRIPT_DIR/config"
export DOWNLOAD_DIR="${DOWNLOAD_DIR:-$SCRIPT_DIR/downloads}"

mkdir -p "$YTDLP_CONFIG_DIR" "$DOWNLOAD_DIR" "app/static" "$LOG_DIR"

# 若目标端口已有监听进程，先清理避免端口冲突
EXISTING_PIDS=$(lsof -tiTCP:"$PORT" -sTCP:LISTEN || true)
if [ -n "$EXISTING_PIDS" ]; then
  echo ">>> 检测到端口 $PORT 已有旧服务 (PID: $EXISTING_PIDS)，正在停止..."
  kill $EXISTING_PIDS || true
  sleep 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "❌ 未检测到 python3，请先安装 Python 3.10+"
  exit 1
fi

if [ ! -d ".venv" ]; then
  echo ">>> 正在创建 Python 虚拟环境 (.venv)..."
  python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

echo ">>> 检查并安装/升级最新版 Python 依赖 (含 yt-dlp[default])..."
python -m pip install --upgrade pip -q
python -m pip install --upgrade -r requirements.txt -q

echo ">>> 当前虚拟环境 yt-dlp 版本: $(yt-dlp --version)"

if ! command -v node >/dev/null 2>&1; then
  echo "⚠️ 警告: 未在 PATH 中检测到 node，YouTube JS 挑战求解可能失败（建议: brew install node）"
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "⚠️ 警告: 未在 PATH 中检测到 ffmpeg，高清音视频合并可能失败（建议: brew install ffmpeg）"
fi

echo ">>> 正在后台启动 yt-dlp Web 服务: http://${HOST}:${PORT}"
nohup uvicorn app.main:app --host "$HOST" --port "$PORT" >>"$LOG_FILE" 2>&1 </dev/null &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"

# 等待最多 5 秒确认进程已启动并监听端口
for _ in $(seq 1 10); do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "❌ 服务启动失败，请查看日志: $LOG_FILE"
    tail -n 25 "$LOG_FILE" || true
    exit 1
  fi
  if lsof -tiTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "✅ 服务已在后台启动 (PID: $SERVER_PID)"
    echo ">>> 访问地址: http://${HOST}:${PORT}"
    echo ">>> 后台日志: ${LOG_FILE}"
    echo ">>> 配置目录: ${YTDLP_CONFIG_DIR}"
    echo ">>> 下载目录: ${DOWNLOAD_DIR}"
    exit 0
  fi
  sleep 0.5
done

echo "✅ 服务已在后台启动 (PID: $SERVER_PID)，日志输出至: ${LOG_FILE}"
