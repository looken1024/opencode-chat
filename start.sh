#!/usr/bin/env bash
# Start OpenCode Chat: reuses a running opencode server when possible, otherwise
# launches one, then serves the web UI.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

OC_PORT="${OC_PORT:-4096}"
WEB_PORT="${WEB_PORT:-8080}"
export WEB_PORT
export OPENCODE_SERVER_USERNAME="${OPENCODE_SERVER_USERNAME:-admin}"
export OPENCODE_SERVER_PASSWORD="${OPENCODE_SERVER_PASSWORD:-admin}"
export WEB_HOST="${WEB_HOST:-0.0.0.0}"
CREDS="$OPENCODE_SERVER_USERNAME:$OPENCODE_SERVER_PASSWORD"

health_ok() {
  curl -fsS -m 3 -u "$CREDS" "$1/global/health" 2>/dev/null | grep -q '"healthy"'
}

find_opencode() {
  if command -v opencode >/dev/null 2>&1; then
    command -v opencode
  elif [ -x "$HOME/.opencode/bin/opencode" ]; then
    echo "$HOME/.opencode/bin/opencode"
  else
    echo ""
  fi
}

if [ -n "${OPENCODE_URL:-}" ]; then
  export OPENCODE_URL
  if health_ok "$OPENCODE_URL"; then
    echo "使用指定的 opencode 服务: $OPENCODE_URL"
  else
    echo "警告: $OPENCODE_URL 健康检查失败，仍尝试使用。" >&2
  fi
else
  # 1) Try to reuse an already running opencode server (avoid duplicate instances
  #    sharing the same database).  Checks OC_PORT first, then common ports.
  FOUND=""
  for PORT in "$OC_PORT" 8000 3000; do
    CANDIDATE="http://127.0.0.1:${PORT}"
    if health_ok "$CANDIDATE"; then
      FOUND="$CANDIDATE"
      break
    fi
  done

  if [ -n "$FOUND" ]; then
    export OPENCODE_URL="$FOUND"
    echo "复用已运行的 opencode 服务: $OPENCODE_URL"
  else
    # 2) Nothing running: start our own.
    OC_BIN="$(find_opencode)"
    if [ -z "$OC_BIN" ]; then
      echo "找不到 opencode 可执行文件，请加入 PATH 或设置 OPENCODE_URL。" >&2
      exit 1
    fi
    echo "启动 opencode 服务 (端口 $OC_PORT)…"
    (
      cd "$DIR"
      OPENCODE_SERVER_USERNAME="$OPENCODE_SERVER_USERNAME" \
      OPENCODE_SERVER_PASSWORD="$OPENCODE_SERVER_PASSWORD" \
        nohup "$OC_BIN" serve --hostname 127.0.0.1 --port "$OC_PORT" \
        >"$DIR/.opencode-serve.log" 2>&1 &
      echo $! >"$DIR/.opencode-serve.pid"
    )
    BASE="http://127.0.0.1:${OC_PORT}"
    for _ in $(seq 1 80); do
      if health_ok "$BASE"; then
        export OPENCODE_URL="$BASE"
        break
      fi
      sleep 0.5
    done
    if [ -z "${OPENCODE_URL:-}" ]; then
      echo "opencode 服务启动失败，请查看 $DIR/.opencode-serve.log" >&2
      exit 1
    fi
    echo "opencode 服务已就绪: $OPENCODE_URL"
  fi
fi

echo "OpenCode Chat 已启动: http://127.0.0.1:${WEB_PORT}"
exec python3 "$DIR/server.py"
