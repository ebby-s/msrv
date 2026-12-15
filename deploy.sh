#!/usr/bin/env bash
# deploy.sh - push the repo's runtime files to the live deployment dir
# (BIN_DIR from msrv.d/env.conf, default: the repo dir itself for a
# colocated setup) and reload. The deployment dir holds NO git metadata;
# this repo is the single source of truth.
#
#   ./deploy.sh            sync + `msrv proxy start` (the router restarts
#                          only if the generated llama-swap config changed;
#                          resident models reload on the next request)
#   ./deploy.sh --check    diff the generated config vs live, touch nothing
#
# Machine-local things (env.conf, the llama-swap binary, ts-acl snapshots,
# usage records, logs) are never overwritten - deploy only seeds env.conf
# into the deployment dir if missing.
set -euo pipefail
REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR=$(grep -m1 '^BIN_DIR=' "$REPO_DIR/msrv.d/env.conf" 2>/dev/null | cut -d= -f2 || true)
BIN_DIR=${BIN_DIR:-$REPO_DIR}

RUNTIME=(msrv gpu-pick auth-front.py usage-front.py ts-v6-forwarder.py
         openwebui-start.sh openwebui-stop.sh openwebui-scrub
         dsh-start.sh dsh-stop.sh)

if [[ ${1:-} == --check ]]; then
  LSWAP_CONF=$(grep -m1 '^LSWAP_CONF=' "$REPO_DIR/msrv.d/env.conf" 2>/dev/null | cut -d= -f2 || true)
  LSWAP_CONF=${LSWAP_CONF:-$HOME/.config/llama-swap/config.yaml}
  # Generate from the repo confs/scripts; normalize the self-located msrv path
  # to the deployment path so the only diffs are real config changes.
  if diff -u "$LSWAP_CONF" <(sed "s|$REPO_DIR/msrv|$BIN_DIR/msrv|g" <("$REPO_DIR/msrv" swap-config)); then
    echo "generated config matches live ($LSWAP_CONF)"
  else
    echo "^^^ repo changes vs live config (diff above); run ./deploy.sh to apply"
    exit 1
  fi
  exit 0
fi

if [[ $BIN_DIR != "$REPO_DIR" ]]; then
  for f in "${RUNTIME[@]}"; do install -m 0755 "$REPO_DIR/$f" "$BIN_DIR/$f"; done
  mkdir -p "$BIN_DIR/msrv.d"
  for f in "$REPO_DIR"/msrv.d/*.conf "$REPO_DIR"/msrv.d/env.conf.example; do
    [[ -f $f ]] || continue
    [[ $(basename "$f") == env.conf ]] && continue
    install -m 0644 "$f" "$BIN_DIR/msrv.d/$(basename "$f")"
  done
  # prune active profiles deleted from the repo (never touch env.conf/backups)
  for f in "$BIN_DIR"/msrv.d/*.conf; do
    [[ -f $f ]] || continue
    b=$(basename "$f")
    [[ $b == env.conf ]] && continue
    if [[ ! -f $REPO_DIR/msrv.d/$b ]]; then
      rm -f -- "$f"
      echo "removed stale profile $b from $BIN_DIR/msrv.d"
    fi
  done
  if [[ ! -f $BIN_DIR/msrv.d/env.conf ]]; then
    if [[ -f $REPO_DIR/msrv.d/env.conf ]]; then
      install -m 0600 "$REPO_DIR/msrv.d/env.conf" "$BIN_DIR/msrv.d/env.conf"
      echo "seeded $BIN_DIR/msrv.d/env.conf (machine-local, gitignored)"
    else
      echo "WARNING: no env.conf in repo or deployment - run ./install.sh first" >&2
    fi
  fi
  echo "deployed repo -> $BIN_DIR"
fi

"$BIN_DIR/msrv" proxy start
"$BIN_DIR/msrv" proxy status
