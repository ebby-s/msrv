#!/usr/bin/env python3
# usage-front: per-request usage recorder front for the llama-swap router.
#
# Sits between every client entrance and the router: llama-swap itself binds a
# PRIVATE loopback port (UF_TARGET, "msrv proxy" wires it to :18458) and this
# front owns the public entrances. It appends exactly one JSON line per
# inference request to
#
#   $UF_USAGE_DIR/usage-YYYYMMDD.jsonl
#   {"t":<epoch>,"u":<user>,"m":<model>,"hit":<n>,"miss":<n>,"out":<n>,
#    "dur":<s>,"pms":<ms>,"dms":<ms>,"pps":<tok/s>,"dps":<tok/s>}
#
# hit/miss/out = prompt tokens served from KV cache / freshly evaluated /
# generated, taken from the final response chunk's `timings` (llama.cpp and
# ninfer both emit cache_n/prompt_n/predicted_n) or, failing that, OpenAI-style
# `usage` (prompt_tokens_details.cached_tokens / prompt_tokens /
# completion_tokens). dur = wall-clock seconds at the front (includes queueing
# and model swap/cold-load waits - not a speed metric). pms/dms = engine-
# measured prefill/decode times and pps/dps = engine-measured prefill/decode
# rates (tok/s), straight from the same `timings` object; these four fields are
# omitted when the upstream engine doesn't emit them (usage-only fallback).
# One line per request: request counts are line counts. Zero-usage requests
# (image gens, client aborts, errors) still record - with zeros - so counts
# stay complete. Nothing else is stored: no bodies, no paths, no content, no
# timestamps beyond `t` (the day also names the file).
#
# User identity comes from the entrance, never from the payload:
#   tag "local"   -> :8455 loopback (local processes, Open WebUI)
#   tag "tunnel"  -> loopback port reserved for auth-front's token tunnel
#   tag "tailnet" -> tailnet v4/v6 entrances, "<peer address>" appended
#
# Durability/wear: every line is written + fsynced by a single serialized
# background task (no latency added to responses); a power cut can lose at
# most the in-flight request. ~100 B/request - negligible on any SSD. No
# rotation policy: old day files can be deleted at will.
#
# Forwarding is deliberately simple and stays fully streaming (SSE, cold-load
# progress and the 660 s tier path pass through untouched): one request per
# client connection (responses are rewritten Connection: close, the upstream
# request likewise), request body streamed through while only the first
# UF_MODEL_BYTES are tee'd to extract the "model" field, response streamed
# through while the tail is scanned for timings/usage. POSTs under /v1/*
# (except files/uploads/realtime) are recorded; everything else - GETs,
# /v1/models, /running, /api/*, /ui - passes through unlogged.
#
# Env: UF_BINDS="host:port=tag,..." (required; v6 hosts in brackets)
#      UF_TARGET (router loopback port, required)
#      UF_USAGE_DIR (required)
#      UF_MODEL_BYTES (65536)  UF_MAX_RESP (8388608)
# Managed by: `msrv proxy start|stop|status`. Stdlib only.
import asyncio
import json
import os
import re
import signal
import socket
import sys
import time

BINDS = os.environ["UF_BINDS"]
TARGET_PORT = int(os.environ["UF_TARGET"])
USAGE_DIR = os.environ["UF_USAGE_DIR"]
MODEL_BYTES = int(os.environ.get("UF_MODEL_BYTES", "65536"))
MAX_RESP = int(os.environ.get("UF_MAX_RESP", str(8 * 1024 * 1024)))
MAX_HEAD = 65536
MAX_SSE_LINE = 1024 * 1024  # pathological-line safety valve
SKIP_PREFIXES = ("/v1/files", "/v1/uploads", "/v1/realtime")
LABEL = sys.argv[1] if len(sys.argv) > 1 else str(TARGET_PORT)

MODEL_RE = re.compile(rb'"model"\s*:\s*"([^"]{1,200})"')


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%S ") + msg, file=sys.stderr, flush=True)


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _f1(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None


def model_from(tee):
    m = MODEL_RE.search(bytes(tee))
    return m.group(1).decode("utf-8", "replace") if m else ""


def fill_usage(rec, timings, usage):
    hit = miss = out = 0
    if isinstance(timings, dict):
        hit = _int(timings.get("cache_n"))
        miss = _int(timings.get("prompt_n"))
        out = _int(timings.get("predicted_n"))
    elif isinstance(usage, dict):
        details = usage.get("prompt_tokens_details") or {}
        cached = _int(details.get("cached_tokens"))
        prompt = _int(usage.get("prompt_tokens"))
        hit, miss, out = cached, max(0, prompt - cached), _int(usage.get("completion_tokens"))
    if isinstance(timings, dict):
        # engine-measured times and rates (llama.cpp/ninfer timing fields emitted
        # alongside cache_n/prompt_n/predicted_n; absent on other engines)
        for k, src in (("pms", "prompt_ms"), ("dms", "predicted_ms"),
                       ("pps", "prompt_per_second"), ("dps", "predicted_per_second")):
            v = _f1(timings.get(src))
            if v is not None:
                rec[k] = v
    rec["hit"], rec["miss"], rec["out"] = hit, miss, out


class Recorder:
    """Single-writer JSONL appender: one fsynced file per local day."""

    def __init__(self, dirpath):
        self.dir = dirpath
        self.q = asyncio.Queue()
        self.day = None
        self.f = None

    def start(self):
        asyncio.get_running_loop().create_task(self._worker())

    def submit(self, rec):
        self.q.put_nowait(rec)

    async def drain_and_stop(self):
        """Used on SIGTERM: wait until every queued line is fsynced."""
        await self.q.join()

    async def _worker(self):
        while True:
            rec = await self.q.get()
            try:
                self._write(rec)
            except Exception as e:
                log("REC-WRITE-ERROR %s: %s" % (type(e).__name__, e))
            finally:
                self.q.task_done()

    def _write(self, rec):
        day = time.strftime("%Y%m%d")
        if day != self.day:
            if self.f:
                self.f.close()
            os.makedirs(self.dir, exist_ok=True)
            path = os.path.join(self.dir, "usage-%s.jsonl" % day)
            new = not os.path.exists(path)
            self.f = open(path, "ab", buffering=0)
            if new:  # make the file's existence survive an immediate power cut
                dfd = os.open(self.dir, os.O_RDONLY)
                os.fsync(dfd)
                os.close(dfd)
            self.day = day
            log("recording to %s" % path)
        self.f.write((json.dumps(rec, separators=(",", ":")) + "\n").encode())
        os.fsync(self.f.fileno())


class Scanner:
    """Tails the relayed response for timings/usage without holding it."""

    def __init__(self, sse):
        self.sse = sse
        self.line = bytearray()
        self.buf = bytearray()
        self.timings = None
        self.usage = None

    def feed(self, chunk):
        if self.sse:
            self.line += chunk
            if len(self.line) > MAX_SSE_LINE:
                self.line.clear()  # resync at the next newline
                return
            while True:
                i = self.line.find(b"\n")
                if i == -1:
                    break
                ln = bytes(self.line[:i])
                del self.line[:i + 1]
                self._data_line(ln)
        elif len(self.buf) < MAX_RESP:
            self.buf += chunk[:MAX_RESP - len(self.buf)]

    def _data_line(self, ln):
        if not ln.startswith(b"data:"):
            return
        payload = ln[5:].strip()
        if b'"timings"' not in payload and b'"usage"' not in payload:
            return
        try:
            d = json.loads(payload.decode("utf-8", "replace"))
        except Exception:
            return
        if isinstance(d, dict):
            if "timings" in d:
                self.timings = d["timings"]
            if "usage" in d:
                self.usage = d["usage"]

    def finish(self):
        """Non-SSE responses are parsed whole at end of body."""
        if self.sse or not self.buf:
            return
        try:
            d = json.loads(bytes(self.buf).decode("utf-8", "replace"))
        except Exception:
            return
        if isinstance(d, dict):
            self.timings = d.get("timings")
            self.usage = d.get("usage")


def parse_bind(entry):
    bind, _, tag = entry.rpartition("=")
    bind = bind.strip()
    if bind.startswith("["):
        host, _, rest = bind[1:].partition("]")
        port = int(rest.lstrip(":"))
        fam = socket.AF_INET6
    else:
        host, _, port = bind.rpartition(":")
        port = int(port)
        fam = socket.AF_INET
    return fam, host, port, tag


def peer_user(tag, peer):
    if tag == "tailnet" and isinstance(peer, tuple) and peer[0]:
        return "tailnet:%s" % peer[0]
    return tag


def header_dict(lines):
    h = {}
    for l in lines:
        n, sep, v = l.partition(":")
        if sep:
            h[n.strip().lower()] = v.strip()
    return h


def parse_request(head):
    lines = head.decode("latin-1", "replace").split("\r\n")
    parts = lines[0].split()
    return parts[0], parts[1].split("?", 1)[0], header_dict(lines[1:])


def rewrite_head(head):
    """Return head with Connection: close enforced (request or response)."""
    lines = head.split(b"\r\n")
    out = [lines[0]]
    saw_conn = False
    for l in lines[1:]:
        if not l:
            continue
        if l[:11].lower() == b"connection:":
            out.append(b"Connection: close")
            saw_conn = True
        else:
            out.append(l)
    if not saw_conn:
        out.insert(1, b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n"


async def read_http_head(reader):
    """Read one HTTP head block. Returns (block, leftover) or None on EOF/oversize."""
    data = bytearray()
    while len(data) < MAX_HEAD:
        chunk = await reader.read(65536)
        if not chunk:
            return None
        data += chunk
        i = data.find(b"\r\n\r\n")
        if i != -1:
            return bytes(data[:i + 4]), bytes(data[i + 4:])
    return None


async def one_request(creader, cwriter, user, recorder):
    head_block = await read_http_head(creader)
    if head_block is None:
        return
    head, leftover = head_block
    try:
        method, path, hdrs = parse_request(head)
    except Exception:
        return  # unparseable request line; just close

    want_record = (method == "POST" and path.startswith("/v1/")
                   and not path.startswith(SKIP_PREFIXES))
    rec = {"t": int(time.time()), "u": user, "m": "", "hit": 0, "miss": 0, "out": 0}
    t0 = time.monotonic()
    submitted = False

    def submit():
        nonlocal submitted
        if want_record and not submitted:
            submitted = True
            rec["dur"] = round(time.monotonic() - t0, 2)
            recorder.submit(rec)

    uwriter = None
    try:
        try:
            ureader, uwriter = await asyncio.open_connection("127.0.0.1", TARGET_PORT)
        except OSError:
            # router down: an infrastructure error, not usage - answer and bail
            body = b'{"error":{"message":"router down","type":"api_error"}}'
            cwriter.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\n"
                          b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
            await cwriter.drain()
            return

        if hdrs.get("expect", "").lower() == "100-continue":
            cwriter.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        uwriter.write(rewrite_head(head))

        # request body: stream through, tee the head for the model field
        tee = bytearray(leftover[:MODEL_BYTES])
        if "chunked" in hdrs.get("transfer-encoding", "").lower():
            while True:  # no local client chunk-uploads; splice to EOF
                ch = await creader.read(65536)
                if not ch:
                    break
                if len(tee) < MODEL_BYTES:
                    tee += ch[:MODEL_BYTES - len(tee)]
                uwriter.write(ch)
                await uwriter.drain()
        else:
            cl = _int(hdrs.get("content-length"))
            sent = len(leftover)
            if leftover:
                uwriter.write(leftover)
            while sent < cl:
                ch = await creader.read(65536)
                if not ch:  # client vanished mid-upload: record the attempt
                    break
                sent += len(ch)
                uwriter.write(ch)
                if len(tee) < MODEL_BYTES:
                    tee += ch[:MODEL_BYTES - len(tee)]
            await uwriter.drain()
        rec["m"] = model_from(tee)

        # response (skip interim 1xx heads, e.g. 100 Continue from upstream)
        while True:
            rr = await read_http_head(ureader)
            if rr is None:
                submit()  # dispatched, upstream never answered
                return
            rhead, rleft = rr
            status = rhead.split(b"\r\n", 1)[0].split()
            if len(status) > 1 and status[1].startswith(b"1"):
                continue
            break

        rhdrs = header_dict(rhead.decode("latin-1", "replace").split("\r\n")[1:])
        sse = "text/event-stream" in rhdrs.get("content-type", "").lower()
        scanner = Scanner(sse)
        if rleft:
            scanner.feed(rleft)
        cwriter.write(rewrite_head(rhead))
        if rleft:
            cwriter.write(rleft)
        await cwriter.drain()

        client_gone = False
        while True:
            ch = await ureader.read(65536)
            if not ch:
                break
            scanner.feed(ch)
            if not client_gone:
                cwriter.write(ch)
                try:
                    await cwriter.drain()
                except (ConnectionError, RuntimeError):
                    # client aborted: keep draining upstream to catch the final
                    # timings/usage, the record still gets written
                    client_gone = True
        scanner.finish()
        if want_record:
            fill_usage(rec, scanner.timings, scanner.usage)
        submit()
    finally:
        if uwriter is not None:
            try:
                uwriter.close()
            except Exception:
                pass


def make_handler(tag, recorder):
    async def handle(creader, cwriter):
        peer = cwriter.get_extra_info("peername")
        user = peer_user(tag, peer)
        try:
            await one_request(creader, cwriter, user, recorder)
        except Exception as e:  # never let one socket take the front down
            log("%s: %s: %s" % (user, type(e).__name__, e))
        finally:
            try:
                cwriter.close()
            except Exception:
                pass
    return handle


async def main():
    # SIGUSR1 dumps all task stacks to stderr - ops escape hatch for "why is
    # the front wedged" without killing it (see msrv usage-front debugging).
    import faulthandler
    faulthandler.register(signal.SIGUSR1, file=sys.stderr)
    recorder = Recorder(USAGE_DIR)
    recorder.start()
    stopping = asyncio.Event()

    def sigterm():
        log("shutdown signal - draining queue")
        stopping.set()

    loop = asyncio.get_running_loop()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, sigterm)

    servers = []
    for entry in BINDS.split(","):
        fam, host, port, tag = parse_bind(entry)
        sock = socket.socket(fam, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if fam == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
        sock.listen(128)
        servers.append(await asyncio.start_server(make_handler(tag, recorder), sock=sock))
        log("usage-front: [%s]:%d (tag %s) -> 127.0.0.1:%d"
            % (host, port, tag, TARGET_PORT))

    await stopping.wait()
    for s in servers:
        s.close()
    await asyncio.gather(*[s.wait_closed() for s in servers], return_exceptions=True)
    await recorder.drain_and_stop()
    log("usage-front: stopped cleanly")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
