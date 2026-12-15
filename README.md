# msrv — llama-swap GPU model stack

A self-hosted OpenAI-compatible multi-model endpoint built on
[llama-swap](https://github.com/mostlygeek/llama-swap) (upstream, unmodified
binary — pinned at `v279`, fetched+checksum-verified by `install.sh`).
Everything else here is original glue that turns one box with heterogeneous
GPUs into a multi-user inference API with on-demand model loading, access
control, and usage accounting.

## What problem this solves

- **llama-swap** routes one OpenAI-compatible port to many backends and
  loads/swaps models on demand — but it consumes a static YAML config and
  knows nothing about *how* to launch each backend, which GPU it should get,
  or where its entrance/exit security lives.
- **msrv** + `msrv.d/*.conf` are the control plane: one declarative conf per
  model/profile (single source of truth), a generated llama-swap YAML
  (`msrv swap-config`), process supervision with conflict/health/placement
  preflights, and idempotent `proxy start|stop|status` that restarts the
  router only when the config actually changed.
- **gpu-pick** solves launch-time GPU allocation for "floating" profiles:
  pick the first free card from a priority pool (`--free-mib` check **plus** a
  `/proc/<pid>/environ` binding check, because sd-server binds CUDA lazily),
  and support *different commands per card* (e.g. a larger quant on the
  higher-VRAM card, a smaller quant + no speculator on the smaller card).
- **usage-front** is the public entrance and meter: llama-swap binds a private
  loopback port only; this front owns `:PROXY_PORT` loopback + both tailscale
  addresses + a dedicated tunnel port, and appends one fsynced JSON line per
  inference request (user tag, model, cache-hit/miss/output tokens). No
  bodies, no content. `msrv usage` aggregates.
- **auth-front** token-gates the SSH-reverse-tunnel path for a *shared* lab
  box. llama-swap is deliberately unauthenticated (the tailnet ACL is the
  trust boundary) — but a forwarded loopback port on a multi-user machine is
  not a boundary. Bearer token (checked on the first request per connection,
  then the socket is spliced raw so SSE/long cold loads stream untouched),
  plus an inference-only path allowlist (`/v1/*`, `/running`): the router's
  `/api/*` control surface edits profiles, and a profile is a command line —
  so a leaked token must never reach it.
- **ts-v6-forwarder** publishes any loopback service on **both** tailscale
  addresses. MagicDNS names resolve to A **and** AAAA; a v4-only bind breaks
  name-based clients that try IPv6 first. (The router entrance is covered by
  usage-front, which binds all families itself; this forwarder still serves
  the Open WebUI port.)

## Layout

```
msrv                     control plane (self-locating; sources msrv.d/env.conf)
msrv.d/
  env.conf.example       copy to env.conf (gitignored): GPU UUIDs, paths, ports
  <profile>.conf         one declarative profile per model id
gpu-pick                 launch-time free-GPU picker
llama-swap               upstream binary (fetched by install.sh, gitignored)
usage-front.py           public entrance + usage recorder
auth-front.py            token gate for the shared-box SSH tunnel
ts-v6-forwarder.py       dual-stack tailnet door for loopback services
openwebui-{start,stop}.sh, openwebui-scrub    Open WebUI glue + privacy scrub timer
dsh-{start,stop}.sh     DeepSeek-harness web UI glue (tailnet-IP-only)
clients/                 paste-ready opencode provider snippets (placeholders)
systemd/                 unit templates (install.sh substitutes __USER__/__BIN_DIR__)
install.sh               bootstrap: fetch+verify llama-swap, env.conf, units, start
deploy.sh                sync repo -> deployment dir + reload the router
```

The repo is the single source of truth and lives wherever you clone it; the
live scripts run from a plain deployment dir (no git metadata there), set via
`BIN_DIR` in env.conf (which the systemd units and generated command lines
point at).

## Day to day

Edit confs/scripts in the repo, sanity-check generation
(`./msrv swap-config` vs the live `~/.config/llama-swap/config.yaml`, or
`./deploy.sh --check`), then:

```bash
./deploy.sh          # installs runtime files to $BIN_DIR + msrv proxy start
```

`msrv proxy start` regenerates the llama-swap YAML and restarts the router
**only when the config actually changed**; unchanged deploys are no-ops. A
restart unloads resident models (they reload on the next request).

## Install

```bash
git clone <your-remote> msrv && cd msrv
./install.sh $HOME/bin                # fetches pinned llama-swap into BIN_DIR, seeds env.conf
vi msrv.d/env.conf                          # GPU UUIDs (printed), MODELS_DIR, REPOS_DIR, BIN_DIR,
                                            # TAILNET_NAME, LAB_* if using the tunnel
./install.sh $HOME/bin                # (re-run) installs units + starts the router
msrv proxy status                                # router + fronts
curl -s localhost:8455/v1/models                 # every configured id, even unloaded
```

Clients: merge one of `clients/opencode-*.example.json` under your opencode
config's `provider` key after substituting your tailnet name. Requests carry
`"model": "<profile-alias>"`; the router loads it (cold load can take
minutes — the client timeout must exceed the router's `healthCheckTimeout`).
`<alias>:instruct` / `:coding` suffix variants rewrite sampling/params per
request (llama-swap `setParamsByID` filters); they are hidden from
`/v1/models` but work when addressed explicitly on llama.cpp engines — ninfer
engines validate the bare model id while resident, so prefer the client-side
`reasoning_effort` variants there.

## Adding / removing a model

1. Write `msrv.d/<profile>.conf`: `DESC/ALIAS/PORT/PIDFILE/LOG`, a `GPUS`
   array (fixed placement) or `GPUS` + `PLACE_GPUS` (floating, uses
   gpu-pick), optional `TTL`, `CAPS`, `THINK_OFF_KV`, `MATRIX_VAR`,
   `ROLE=image|video`, `IMG_IN`, `UNLISTED`, `RAM_GIB`, `EXCLUSIVE`,
   `STOP_PATTERN`, and a `serve()` ending in `run <server>
   <args...>`. Paths come from env.conf (`$MODELS_DIR`, `$REPOS_DIR`,
   `$BIN_DIR`, `$GPU_*`; external tool dirs can be overridden with
   `DATA_ROOT`/`COMFY_S3_DIR`/`THETA_DIR`/`THETA_PY`).
2. `msrv start <profile>` once for a manual health/placement check (proxy
   must be stopped for manual launches — the router owns the backends).
3. `msrv proxy start` — regenerates the YAML; restarts the router only if it
   changed. Remove = delete the conf + same command.

The generated llama-swap config includes a **matrix routing** block (built
from every conf's GPU pool): the router computes which profile *sets* may be
resident concurrently and evicts with chat-cost 40 / image-or-video-engine
cost 10 so engines yield first. Feasibility (distinct card per profile) is derived at
generation time — you never hand-maintain it. Video engines (`ROLE=video`,
e.g. ComfyUI workflows) follow the same hidden/capability path as image
engines. A conf may also declare
`RAM_GIB` (the engine's memory envelope, for matrix feasibility) and
`EXCLUSIVE=1` (a fixed multi-card pair whose cards must be quiesced at
launch), or a **selector** (`SELECTOR_ID`, `SELECTOR_STRATEGY`,
`SELECTOR_TARGETS`, `SPILLOVER`, `VARIANT_IDS`, ...) that exposes one public
id resolving per request across several instances — e.g. spill over to a
second card when the first already has N in-flight requests.

## Reserving a GPU (mark it busy)

`msrv gpu` is a persistent per-card reservation latch. A held card is *busy*
to everything in this stack: `gpu-pick` skips it even when idle, every
generated llama-swap backend starts through `msrv gpu guard` (so a
single-card profile fails with a clear "GPU busy (held)" instead of competing),
and a manual `msrv start` refuses when the profile has no unheld card left.
Toggling a hold does not regenerate or restart the router.

```bash
msrv gpu status                 # per-card state, hold reason, holder pids
msrv gpu hold 0 "reason"        # mark BUSY; unload any llama-swap model already on it
msrv gpu release 0              # make it available again
msrv gpu toggle 0               # hold if free, release if held
```

Selectors: index (`0`), UUID or prefix (`GPU-<prefix>`), or a unique name
substring. State lives in
`$MSRV_STATE_DIR/held/<uuid>` (default `~/.local/state/msrv/held`), so it
survives router restarts. Holds affect only this stack: a foreign process
(e.g. another user's vLLM) is never signalled — it simply keeps the card busy
too.

## Privacy stance

- Router: `logLevel: warn`, `logToStdout: none`, `captureBuffer: 0` — no
  per-request lines in RAM or disk.
- usage-front: metadata only (one JSONL line per request: epoch, entrance
  tag, model, token counts), day files under `$USAGE_DIR`, delete at will.
- auth-front: logs denials only (never tokens, never bodies); binds loopback
  only.
- `openwebui-scrub` (systemd timer): erases traces of deleted Open WebUI
  chats — unreferenced `file` rows + uploads, `secure_delete`, WAL
  checkpoint + `VACUUM`.
- **Never commit:** `msrv.d/env.conf` (hardware IDs, network names), any
  `*.token`/`*.key`, tailscale ACL snapshots (they contain member emails —
  keep them off-repo).

## Operations

| Command | What |
|---|---|
| `msrv proxy start\|stop\|status` | router + usage front + tunnel front (idempotent) |
| `msrv proxy unload` | free all GPUs; next request reloads |
| `msrv gpu status\|hold\|release\|toggle <gpu>` | reserve/release a card; held cards show BUSY and every profile skips them |
| `msrv profiles` / `msrv status` | conf list / per-profile pid-state table (+ GPU state) |
| `msrv start\|stop <profile>` | manual backend control (proxy stopped) |
| `msrv swap-config` | print generated llama-swap YAML (diff-test conf changes) |
| `msrv usage [days\|all]` | aggregate the usage records |
| router UI | `http://<node>:8455/ui/` — logs, manual load/unload, metrics |
| `GET /health` `/v1/models` `/running` | liveness, roster, loaded models |

Requirements: NVIDIA GPUs + `nvidia-smi`, `python3` (fronts are stdlib-only),
Tailscale (`tailscale0` interface) for remote access, and the engine binaries
named in each conf (`llama-server`, `sd-server`, `ninfer-serve`, …) under
`$REPOS_DIR` — those builds and their model weights are outside this repo.
