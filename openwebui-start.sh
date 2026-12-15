#!/bin/bash
# Start Open WebUI (pip install, conda env "openwebui") for tailnet access.
# Layout: the app server (uvicorn) binds 127.0.0.1:8080; ts-v6-forwarder.py label=owui8080
# publishes it on BOTH tailscale addresses (the 100.x.y.z + the fd..:: ULA). The ULA bind
# is REQUIRED: MagicDNS answers the node name with A + AAAA, and name-based
# clients that try the AAAA first time out against a v4-only backend.
# Reachable ONLY from the tailnet - never from the LAN.
# The local models come from the llama-swap router at 127.0.0.1:8455 (`msrv proxy
# start`) - added through the admin UI; models auto-load when picked in the
# selector. First-ever launch
# creates the admin account at /setup.
# Safe to re-run (repairs a dead forwarder without touching the app). Stop: openwebui-stop.sh
# Logs: /tmp/openwebui.log, /tmp/openwebui-fwd.log
set -u
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
[[ -f "$SCRIPT_DIR/msrv.d/env.conf" ]] && . "$SCRIPT_DIR/msrv.d/env.conf"
: "${TSIP:=$(ip -4 addr show tailscale0 2>/dev/null | grep -oE "100\.[0-9]+\.[0-9]+\.[0-9]+" | head -1)}"
PORT=8080
PIDFILE=/tmp/openwebui.pid
FPID=/tmp/openwebui-fwd.pid
LOG=/tmp/openwebui.log
FLOG=/tmp/openwebui-fwd.log

ip -4 addr show tailscale0 | grep -q "$TSIP" || { echo "tailscale IP $TSIP not present (tailscale down?)"; exit 1; }
TSV6=$(ip -6 addr show tailscale0 scope global | grep -o 'fd[0-9a-f:]*' | head -1)
[ -n "$TSV6" ] || { echo "no tailscale ULA (v6) address present"; exit 1; }

# --- tailnet front (start only if missing/dead) ---
if ! { [ -f "$FPID" ] && kill -0 "$(cat $FPID)" 2>/dev/null; }; then
  python3 -m py_compile "$SCRIPT_DIR/ts-v6-forwarder.py" || exit 1
  setsid env OWT_BINDS="$TSIP,$TSV6" OWT_TARGET="$PORT" OWT_PORT="$PORT" \
    python3 "$SCRIPT_DIR/ts-v6-forwarder.py" owui$PORT >> "$FLOG" 2>&1 &
  sleep 1
  FP=$(pgrep -f "[t]s-v6-forwarder.py owui$PORT" | head -1)
  [ -n "$FP" ] && echo "$FP" > "$FPID" || { echo "FORWARDER failed to start — see $FLOG"; exit 1; }
fi

# --- app server (start only if missing/dead) ---
if [ -f "$PIDFILE" ] && kill -0 "$(cat $PIDFILE)" 2>/dev/null; then
  SRV=$(cat "$PIDFILE"); echo "app already running (pid $SRV)"
else
  export PATH="$HOME/.local/bin:$PATH"
  export WEBUI_AUTH=true
  # privacy: suppress INFO/access logging (request metadata); warnings+errors still reach $LOG
  export GLOBAL_LOG_LEVEL=WARNING
  # privacy: admins cannot open other users' chats/files or export the chat DB (env-only, not UI-flippable)
  export ENABLE_ADMIN_CHAT_ACCESS=False
  export ENABLE_ADMIN_EXPORT=False
  export ENABLE_COMMUNITY_SHARING=False
  # cold image gens (Qwen-Image/Edit first load) exceed the 300s default client timeout
  export AIOHTTP_CLIENT_TIMEOUT=900
  # NOTE: DATA_DIR default is ~/.open-webui/ (db + uploads). Set explicitly in case the
  # package default ever changes.
  export DATA_DIR="$HOME/.open-webui"
  source "$HOME/miniconda3/etc/profile.d/conda.sh"
  conda activate openwebui
  setsid open-webui serve --host 127.0.0.1 --port "$PORT" >> "$LOG" 2>&1 &
  SRV=$!
  echo $SRV > "$PIDFILE"
  echo "launched app pid $SRV (fwd $(cat $FPID)), waiting for health (first boot also inits the DB) ..."
  ok=""
  for i in $(seq 1 300); do
    curl -s -m 2 "http://127.0.0.1:$PORT/health" | grep -q '"status"' && { ok=1; break; }
    kill -0 $SRV 2>/dev/null || { echo "OPENWEBUI DIED during start — see $LOG"; tail -8 "$LOG"; rm -f "$PIDFILE"; exit 1; }
    sleep 1
  done
  [ -z "$ok" ] && { echo "health TIMEOUT — see $LOG"; kill $SRV 2>/dev/null; rm -f "$PIDFILE"; exit 1; }
fi

# --- assertions: both families must serve, nothing on 0.0.0.0/LAN ---
curl -s -m 3 "http://$TSIP:$PORT/health" | grep -q '"status"' || echo "WARNING: tailscale v4 path broken"
curl -s -m 3 "http://[$TSV6]:$PORT/health" | grep -q '"status"' || echo "WARNING: ULA v6 path broken - name access will fail"
BAD=$(ss -tln | awk -v p=":$PORT$" '$4 ~ p"$"' | grep -vE "127.0.0.1:$PORT|$TSIP:$PORT|\[$TSV6\]:$PORT" || true)
[ -n "$BAD" ] && echo "BIND VIOLATION:$BAD"

VER=$(curl -s -m 5 "http://127.0.0.1:$PORT/api/version" 2>/dev/null)
echo "OK: Open WebUI $VER · http://${TAILNET_NAME:-$TSIP}:$PORT (A+AAAA live) · app $SRV · fwd $(cat $FPID)"
