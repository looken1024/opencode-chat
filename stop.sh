#!/usr/bin/env bash
# Stop the opencode server that start.sh spawned (the web server stops with Ctrl+C).
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$DIR/.opencode-serve.pid"

if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE")"
  if [ -n "$PID" ] && kill -0 "$PID" 2>/dev/null; then
    kill "$PID" 2>/dev/null && echo "已停止 opencode 服务 (PID $PID)"
  else
    echo "PID $PID 未在运行"
  fi
  rm -f "$PID_FILE"
else
  echo "没有找到 start.sh 启动的 opencode 服务记录"
fi
