#!/bin/bash
# Stop the DeepSeek Harness web UI (started by dsh-start.sh) + its tailnet front.
set -u
PIDFILE=/tmp/dsh-web.pid
FPID=/tmp/dsh-web-fwd.pid
if [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
  P=$(cat "$PIDFILE")
  # Signal ONLY the dsh process, never the process group. dsh is the group
  # leader (setsid in dsh-start.sh), so "-PGID" also hits anything an agent
  # launched from a tool call that stayed in the group -- notably the msrv
  # llama-swap router + usage/auth fronts on :8455, which a web restart took
  # down on 2026-10-13. Agent jobs that were systemd-run into a
  # dsh-subprocess-*.scope are supervised elsewhere and unaffected either way.
  # Freeing GPUs is 'msrv proxy stop', deliberately not this script's job.
  kill -TERM "$P" 2>/dev/null || true
  for _ in $(seq 1 10); do kill -0 "$P" 2>/dev/null || break; sleep 1; done
  kill -KILL "$P" 2>/dev/null || true
  echo "stopped pid $P"
else
  echo "not running"
fi
rm -f "$PIDFILE"
if [ -f "$FPID" ] && kill -0 "$(cat "$FPID")" 2>/dev/null; then
  kill "$(cat "$FPID")" 2>/dev/null && echo "front stopped (pid $(cat "$FPID"))"
fi
rm -f "$FPID"
