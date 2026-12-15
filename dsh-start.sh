#!/bin/bash
# Start the DeepSeek Harness web UI (dsh) on the GPU host for tailnet access.
# Layout (same pattern as openwebui-start.sh): dsh binds 127.0.0.1:3080 ONLY;
# ts-v6-forwarder.py label=dsh3080 publishes it on the tailscale IPv4
# (:3080). No v6/ULA bind and no MagicDNS dependency on purpose:
# access is by tailnet IP only (restricted by tailnet policy to the
# authorized accounts). The ts.net Serve form needs DNS +
# sudo; IP-only by choice (policy snapshots kept off-repo).
# Tailnet-only: the LAN never sees this port; tailscale0 is not
# bridged/routed to the LAN.
# Fallback access (works without the front): SSH tunnel from a tailnet box:
#   ssh -N -L 3080:127.0.0.1:3080 <user>@<node>.<tailnet>.ts.net  # or its IP
# NOTE: the tailscale IP auto-detects here; update any hosts[] pin in the
# tailnet policy too.
# Models come from ~/.dsh/settings.yaml (custom provider "local" -> the
# llama-swap router on 127.0.0.1:8455, `msrv proxy start`; models auto-load on request).
# DSH_QWEN38_KEY is a dummy: the router/engines do not check credentials.
# First browser visit per origin needs the per-boot token URL (printed below).
# Safe to re-run (repairs a dead front without touching a live app). Stop: dsh-stop.sh
set -u
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ -f "$SCRIPT_DIR/msrv.d/env.conf" ]] && . "$SCRIPT_DIR/msrv.d/env.conf"
: "${TSIP:=$(ip -4 addr show tailscale0 2>/dev/null | grep -oE "100\.[0-9]+\.[0-9]+\.[0-9]+" | head -1)}"
PORT=3080
PIDFILE=/tmp/dsh-web.pid
FPID=/tmp/dsh-web-fwd.pid
LOG=/tmp/dsh-web.log
FLOG=/tmp/dsh-web-fwd.log

if ! { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }; then
  export PATH="$HOME/.local/bin:$PATH"
  export DSH_QWEN38_KEY="${DSH_QWEN38_KEY:-local}"
  setsid dsh web --no-open --host 127.0.0.1 --port "$PORT" \
    --trusted-host "$TSIP" \
    ${TAILNET_NAME:+--trusted-host "$TAILNET_NAME"} \
    >> "$LOG" 2>&1 &
  SRV=$!
  echo $SRV > "$PIDFILE"
else
  SRV=$(cat "$PIDFILE"); echo "app already running (pid $SRV)"
fi

# --- tailnet front (start/repair only if missing/dead) ---
ip -4 addr show tailscale0 | grep -q "$TSIP" || { echo "tailscale IP $TSIP not present (tailscale down?)"; exit 1; }
if ! { [ -f "$FPID" ] && kill -0 "$(cat $FPID)" 2>/dev/null; }; then
  python3 -m py_compile "$SCRIPT_DIR/ts-v6-forwarder.py" || exit 1
  setsid env OWT_BINDS="$TSIP" OWT_TARGET="$PORT" OWT_PORT="$PORT" \
    python3 "$SCRIPT_DIR/ts-v6-forwarder.py" dsh$PORT >> "$FLOG" 2>&1 &
  sleep 1
  FP=$(pgrep -f "[t]s-v6-forwarder.py dsh$PORT" | head -1)
  [ -n "$FP" ] && echo "$FP" > "$FPID" || { echo "FORWARDER failed to start - see $FLOG"; exit 1; }
  echo "tailnet front up: http://$TSIP:$PORT"
fi

ok=""
for i in $(seq 1 30); do
  curl -s -o /dev/null -m 2 "http://127.0.0.1:$PORT/" && { ok=1; break; }
  kill -0 $SRV 2>/dev/null || { echo "DSH DIED during start - see $LOG"; tail -8 "$LOG"; rm -f "$PIDFILE"; exit 1; }
  sleep 1
done
if [ -z "$ok" ]; then echo "TIMEOUT - see $LOG"; kill $SRV 2>/dev/null; rm -f "$PIDFILE"; exit 1; fi

TOKEN=$(grep -o 'token=[A-Za-z0-9_-]*' "$LOG" | tail -1)
echo "dsh web up: pid $SRV · http://127.0.0.1:$PORT (local)"
echo "token URL (open once per origin):  http://$TSIP:$PORT/?$TOKEN"
