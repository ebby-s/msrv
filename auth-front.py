#!/usr/bin/env python3
# auth-front: token-gated loopback front for the llama-swap router.
#
# Why: the router on 127.0.0.1:8455 has no auth (the tailnet ACL is the trust
# boundary). Forwarding it to a SHARED lab box over an SSH reverse
# tunnel puts an open endpoint on that box's loopback, where every other user
# can connect. This front sits in the tunnel's path on the GPU host: it accepts a
# connection on OWT_BIND:OWT_PORT, requires the bearer token from
# OWT_TOKEN_FILE, and only then pipes bytes to 127.0.0.1:OWT_TARGET. Requests
# without the token get 401 and never reach the router - so a lab-box user who
# finds the forwarded port can see a socket, nothing else.
#
# Once a connection authenticates, the rest of it is spliced raw (headers are
# parsed only for the first request on that connection). Clients keep one
# connection alive per host, so a long-lived opencode/undici session is checked
# once and then behaves exactly like a plain forwarder: streaming SSE responses,
# tool calls, and the 660 s cold-load path all pass through untouched.
#
# Logging: denials only (time, method, path, which auth header was present).
# Never the token, never request bodies, never successful paths - same privacy
# stance as the router config (logLevel: warn, captureBuffer: 0). Set
# OWT_LOG_GRANTS=1 to also log one line per accepted connection.
#
# Env: OWT_PORT (listen)  OWT_TARGET (router loopback port)  OWT_TOKEN_FILE
#      OWT_BIND (default 127.0.0.1 - never expose this front off loopback)
#      OWT_OPEN_PATHS (default "/health,/up" - no token needed)
#      OWT_ALLOW_PREFIXES (default "/v1/,/running" - what the token can reach;
#      the router's /api/* control surface is never forwarded here)
#      OWT_LOG_GRANTS
# Managed by: `msrv proxy start|stop|status`. Stdlib only.
import hmac
import os
import select
import socket
import sys
import threading
import time

PORT = int(os.environ.get("OWT_PORT", "18460"))
TARGET_PORT = int(os.environ["OWT_TARGET"])
BIND = os.environ.get("OWT_BIND", "127.0.0.1")
TOKEN_FILE = os.environ["OWT_TOKEN_FILE"]
OPEN_PATHS = {p.strip() for p in os.environ.get("OWT_OPEN_PATHS", "/health,/up").split(",") if p.strip()}
# Inference-only allowlist. Even with the token, a shared-box client must not
# reach the router's control surface (/api/* can unload models and edit
# profiles, i.e. run commands as this user on the GPU host). /v1/* is the OpenAI API,
# /running is "what is loaded" status.
ALLOW_PREFIXES = tuple(p.strip() for p in
                       os.environ.get("OWT_ALLOW_PREFIXES", "/v1/,/running").split(",") if p.strip())
LOG_GRANTS = os.environ.get("OWT_LOG_GRANTS") == "1"
MAX_HEAD = 65536
LABEL = sys.argv[1] if len(sys.argv) > 1 else str(PORT)

_denials = 0
_lock = threading.Lock()


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg, flush=True)


def read_head(client):
    """Read up to the end of the HTTP header block. Returns bytes or None."""
    buf = b""
    while len(buf) < MAX_HEAD:
        try:
            d = client.recv(65536)
        except OSError:
            return None
        if not d:
            return None
        buf += d
        if b"\r\n\r\n" in buf:
            return buf
    return None


def credential(head):
    """(presented_token_or_None, header_name_or_None) from a raw header block."""
    try:
        text = head.decode("latin-1")
    except UnicodeError:
        return None, None
    lines = text.split("\r\n")
    got = {}
    for line in lines[1:]:
        if line == "":
            break
        name, _, value = line.partition(":")
        if value:
            got[name.strip().lower()] = value.strip()
    auth = got.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), "authorization"
    if auth.lower().startswith("basic "):
        import base64
        try:
            user, _, pw = base64.b64decode(auth[6:]).decode("latin-1").partition(":")
        except Exception:
            return None, "authorization"
        return pw or user, "authorization"
    for h in ("x-api-key", "api-key"):
        if got.get(h):
            return got[h], h
    return None, ",".join(sorted(got)) or None


def reply(client, status, body, extra=()):
    hdrs = "".join("%s: %s\r\n" % (k, v) for k, v in extra)
    head = (
        "HTTP/1.1 %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
        "Connection: close\r\n%s\r\n" % (status, len(body), hdrs)
    ).encode("latin-1")
    try:
        client.sendall(head + body)
    except OSError:
        pass


def deny(client, path, method, hdr):
    """401 + backoff. The token is 40 random chars, so this is only about noise."""
    global _denials
    with _lock:
        _denials += 1
        n = _denials
    log("DENY %s %s hdrs=%s (total %d)" % (method, path, hdr, n))
    reply(client, "401 Unauthorized",
          b'{"error":{"message":"invalid api key","type":"authentication_error"}}',
          (("WWW-Authenticate", 'Bearer realm="llama-swap"'),))
    client.close()
    if n > 5:
        time.sleep(min(5.0, 0.2 * n))


def pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def handle(client):
    head = read_head(client)
    if head is None:
        client.close()
        return
    try:
        reqline = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        method, path = reqline[0], reqline[1].split("?", 1)[0]
    except (IndexError, UnicodeError):
        client.close()
        return
    if path not in OPEN_PATHS:
        presented, hdr = credential(head)
        want = open(TOKEN_FILE, "rb").read().strip()
        if not presented or not hmac.compare_digest(presented.encode("latin-1"), want):
            deny(client, path, method, hdr)
            return
        # authenticated, but inference paths only (never /api/*, /ui, /metrics)
        if not path.startswith(ALLOW_PREFIXES):
            log("BLOCK %s %s (not in allowlist)" % (method, path))
            reply(client, "403 Forbidden",
                  b'{"error":{"message":"path not allowed from this front","type":"permission_error"}}')
            client.close()
            return
    try:
        up = socket.create_connection(("127.0.0.1", TARGET_PORT), timeout=10)
    except OSError:
        log("DENY %s %s upstream-unreachable:%d" % (method, path, TARGET_PORT))
        reply(client, "502 Bad Gateway",
              b'{"error":{"message":"router down","type":"api_error"}}')
        client.close()
        return
    # create_connection leaves the timeout on the established socket: a 10 s
    # recv timeout silently kills long-lived streams (queueing, cold loads) -
    # reset to blocking (same fix as ts-v6-forwarder.py).
    up.settimeout(None)
    if LOG_GRANTS:
        log("GRANT %s %s" % (method, path))
    try:
        up.sendall(head)
    except OSError:
        client.close()
        up.close()
        return
    threading.Thread(target=pump, args=(client, up), daemon=True).start()
    threading.Thread(target=pump, args=(up, client), daemon=True).start()


def guard(client):
    try:
        handle(client)
    except Exception as e:  # a surprise here must not look like a dead tunnel
        log("ERROR %s: %s" % (type(e).__name__, e))
        try:
            client.close()
        except OSError:
            pass


if __name__ == "__main__":
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((BIND, PORT))
    s.listen(128)
    log("auth-front: %s:%d -> 127.0.0.1:%d [%s] open=%s allow=%s"
        % (BIND, PORT, TARGET_PORT, LABEL, ",".join(sorted(OPEN_PATHS)), ",".join(ALLOW_PREFIXES)))
    while True:
        c, _ = s.accept()
        threading.Thread(target=guard, args=(c,), daemon=True).start()
