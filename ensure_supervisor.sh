#!/bin/bash
# Ensures the web supervisor is running. Runs from crond (outside opencode's
# cgroup), so it launches the supervisor into crond.service's cgroup tree,
# independent of opencode.
DIR=/home/work/opencode-chat
SUP_PIDFILE="$DIR/.web-supervisor.pid"

if [ -f "$SUP_PIDFILE" ]; then
  OLD="$(cat "$SUP_PIDFILE" 2>/dev/null || true)"
  if [ -n "${OLD:-}" ] && kill -0 "$OLD" 2>/dev/null; then
    exit 0
  fi
fi
setsid nohup "$DIR/web_supervisor.sh" >>"$DIR/.web-nohup.log" 2>&1 </dev/null &
exit 0
