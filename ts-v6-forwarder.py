#!/usr/bin/env python3
# ts-v6-forwarder: dual-address TCP forwarder. Binds the tailscale IPv4 AND the
# tailscale IPv6 ULA on OWT_PORT and pipes every connection to 127.0.0.1:OWT_TARGET.
#
# Why: MagicDNS answers <node>.<tailnet>.ts.net with BOTH an A (100.x.y.z) and an
# AAAA (fd..::) record. A service bound only to IPv4 makes name-based clients that try
# the AAAA first fail/timeout (observed on a v4-only backend; the v4 IP kept working).
# This forwarder listens on both families and funnels to the loopback-bound app, so
# both the name and either IP work.
#
# Env: OWT_BINDS="ip4,ula6" (required)  OWT_PORT (listen port)  OWT_TARGET (loopback port)
# Managed by: openwebui-start.sh (8080), `msrv proxy start` (8455). Stdlib only.
import os
import select
import socket
import sys
import threading

TARGET_PORT = int(os.environ["OWT_TARGET"])
PORT = int(os.environ["OWT_PORT"])
BINDS = [b.strip() for b in os.environ["OWT_BINDS"].split(",") if b.strip()]
# argv[1] optional label so multiple instances are pgrep-distinguishable.
LABEL = sys.argv[1] if len(sys.argv) > 1 else str(PORT)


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
    try:
        up = socket.create_connection(("127.0.0.1", TARGET_PORT), timeout=10)
        # create_connection leaves timeout on the established socket: a 10s
        # recv timeout silently kills long-lived streams (queueing, prefill)
        # via socket.timeout in pump(). reset it to blocking.
        up.settimeout(None)
    except OSError:
        client.close()
        return
    threading.Thread(target=pump, args=(client, up), daemon=True).start()
    threading.Thread(target=pump, args=(up, client), daemon=True).start()


def listener(b):
    fam = socket.AF_INET6 if ":" in b else socket.AF_INET
    s = socket.socket(fam, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((b.strip("[]"), PORT))
    s.listen(128)
    print(f"ts-v6-forwarder: [{b}]:{PORT} -> 127.0.0.1:{TARGET_PORT}", flush=True)
    return s


if __name__ == "__main__":
    socks = [listener(b) for b in BINDS]
    while True:
        r, _, _ = select.select(socks, [], [])
        c, _ = r[0].accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()
