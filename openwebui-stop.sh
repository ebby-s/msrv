#!/bin/bash
# Stop Open WebUI and its tailscale forwarder (started by openwebui-start.sh).
set -u
for PF in /tmp/openwebui.pid /tmp/openwebui-fwd.pid; do
  if [ -f "$PF" ] && kill -0 "$(cat $PF)" 2>/dev/null; then
    P=$(cat "$PF")
    kill -TERM -- "-$(ps -o pgid= "$P" | tr -d ' ')" 2>/dev/null || kill "$P" 2>/dev/null
    sleep 1
    kill -KILL "$P" 2>/dev/null
    echo "stopped pid $P ($PF)"
  else
    echo "not running ($PF)"
  fi
  rm -f "$PF"
done
