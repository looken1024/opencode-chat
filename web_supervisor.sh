#!/bin/bash
# Supervisors the OpenCode Chat web UI (server.py on :8080).
# Runs a tight loop (no cron-minute granularity): if 8080 stops answering,
# restart it within ~3-5 seconds.
#
# Must be started from OUTSIDE the opencode-server.service cgroup (e.g. via
# crond/atd) so that restarting opencode does not kill this supervisor.
set -u

PORT=8080
DIR=/home/work/opencode-chat
PIDFILE="$DIR/.web.pid"
SUP_PIDFILE="$DIR/.web-supervisor.pid"
LOG="$DIR/.web-nohup.log"
PYTHON=/usr/bin/python3

echo $$ > "$SUP_PIDFILE"

start_web() {
  if [ -f "$PIDFILE" ]; then
    OLD="$(cat "$PIDFILE" 2>/dev/null || true)"
    if [ -n "${OLD:-}" ] && kill -0 "$OLD" 2>/dev/null; then
      return 0
    fi
  fi
  export OPENCODE_URL="${OPENCODE_URL:-http://127.0.0.1:8000}"
  export OPENCODE_SERVER_USERNAME="${OPENCODE_SERVER_USERNAME:-admin}"
  export OPENCODE_SERVER_PASSWORD="${OPENCODE_SERVER_PASSWORD:-admin}"
  export WEB_PORT="$PORT"
  export WEB_HOST=0.0.0.0
  cd "$DIR" || exit 1
  nohup "$PYTHON" "$DIR/server.py" >>"$LOG" 2>&1 </dev/null &
  echo $! > "$PIDFILE"
}

while true; do
  if ! curl -fsS -m 3 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    start_web
  fi
  sleep 4
done
