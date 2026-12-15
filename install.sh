#!/usr/bin/env bash
# install.sh - bootstrap this stack on a machine. Idempotent.
#
#   ./install.sh [BIN_DIR]            (default: the repo dir itself - keep the
#                                     clone where you want the scripts to live)
#
# Steps:
#   1. fetch + checksum-verify the pinned llama-swap release into BIN_DIR
#   2. create msrv.d/env.conf from env.conf.example (detects GPU UUIDs; asks
#      for MODELS_DIR/REPOS_DIR) - never overwrites an existing env.conf
#   3. install systemd units from systemd/ (placeholders substituted) when
#      run with sudo; otherwise prints the commands to run
#   4. start the router: msrv proxy start
set -euo pipefail

LLAMA_SWAP_VERSION=v279
LLAMA_SWAP_SHA256=986893f2a3e005a657ceae8a36165dab9352a6dde322af7a2773831fe4062803   # linux_amd64
REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${1:-$REPO_DIR}"
USER_NAME="${SUDO_USER:-$(id -un)}"

say() { printf '%s\n' "$*"; }
need() { command -v "$1" >/dev/null || { say "missing dependency: $1"; exit 1; }; }
need curl; need tar; need python3

# --- 1. llama-swap binary ---------------------------------------------------
if [[ -x "$BIN_DIR/llama-swap" ]] && "$BIN_DIR/llama-swap" -version 2>/dev/null | grep -q "$LLAMA_SWAP_VERSION"; then
  say "llama-swap $LLAMA_SWAP_VERSION already installed"
else
  plat=$(uname -s | tr 'A-Z' 'a-z')_$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')
  url="https://github.com/mostlygeek/llama-swap/releases/download/$LLAMA_SWAP_VERSION/llama-swap_${LLAMA_SWAP_VERSION#v}_${plat}.tar.gz"
  say "fetching $url"
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  curl -fSL --proto '=https' -o "$tmp/ls.tar.gz" "$url"
  echo "$LLAMA_SWAP_SHA256  $tmp/ls.tar.gz" | sha256sum -c -
  tar -xzf "$tmp/ls.tar.gz" -C "$tmp" llama-swap
  mkdir -p "$BIN_DIR"
  install -m 0755 "$tmp/llama-swap" "$BIN_DIR/llama-swap"
  say "installed llama-swap -> $BIN_DIR/llama-swap"
fi

# --- 2. env.conf ------------------------------------------------------------
# repo-side copy drives swap-config/deploy.sh; deployment-side copy is what
# the live msrv sources. Seed both when the dirs differ (never overwrite).
seed_env() {
  local dst=$1/msrv.d/env.conf
  if [[ -f $dst ]]; then say "keeping existing $dst"; return; fi
  [[ -f $REPO_DIR/msrv.d/env.conf ]] && { install -m 0600 "$REPO_DIR/msrv.d/env.conf" "$dst" 2>/dev/null || true; return; }
  cp "$REPO_DIR/msrv.d/env.conf.example" "$dst"
  chmod 0600 "$dst"
  say "created $dst"
}
seed_env "$REPO_DIR"
[[ $BIN_DIR != "$REPO_DIR" ]] && seed_env "$BIN_DIR"
ENV_CONF="$REPO_DIR/msrv.d/env.conf"
grep -q '^GPU_V100A=GPU-[0-9a-f]' "$ENV_CONF" || { say "env.conf still has placeholder GPU UUIDs - edit $ENV_CONF, then re-run: ./install.sh"; exit 1; }
say "edit $ENV_CONF if needed (GPU UUIDs below), then re-run ./install.sh $BIN_DIR"
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=uuid,name --format=csv,noheader | sed 's/^/  /'

chmod 0755 "$REPO_DIR/msrv" "$REPO_DIR/gpu-pick" "$REPO_DIR/openwebui-start.sh" "$REPO_DIR/openwebui-stop.sh" "$REPO_DIR/dsh-start.sh" "$REPO_DIR/dsh-stop.sh" "$REPO_DIR/openwebui-scrub" 2>/dev/null || true

# --- 3. systemd units (optional) ---------------------------------------------
if command -v systemctl >/dev/null && [[ -d /etc/systemd/system ]]; then
  for u in llama-swap.service openwebui-scrub.service openwebui-scrub.timer; do
    [[ -f /etc/systemd/system/$u ]] && { say "/etc/systemd/system/$u exists - leaving it"; continue; }
    if [[ $EUID -eq 0 ]]; then
      sed -e "s|__USER__|$USER_NAME|g" -e "s|__BIN_DIR__|$BIN_DIR|g" -e "s|__PROXY_PORT__|8455|g" \
        "$REPO_DIR/systemd/$u" > "/etc/systemd/system/$u"
      systemctl enable "$u"
      say "installed unit $u"
    else
      say "to install units: sudo $0 $BIN_DIR   (or copy systemd/$u with __USER__/__BIN_DIR__ substituted)"
    fi
  done
fi

# --- 4. bring up the router --------------------------------------------------
say "starting the router..."
"$BIN_DIR/msrv" proxy start
"$BIN_DIR/msrv" status
