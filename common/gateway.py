"""
L7 gateway for MCP traffic. Two routing variants, one cache, one rate limiter.

variant="body"    the old way: buffer the whole POST body, json.loads it, read
                  params.name, then route and rate-limit.
variant="header"  the new way: read Mcp-Method / Mcp-Name / Mcp-Param-*, never
                  touch the body.

hardened=False    trusts mirrored headers, caches by (method, name) only.
hardened=True     pins MCP-Protocol-Version before trusting any mirrored header,
                  and keys the cache by authorization context when the origin
                  says cacheScope is private.

The two hardened behaviours are separate switches in real life. They are bundled
here because arm 4 turns both on and the experiments toggle them individually.

Pure stdlib.
"""

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import wire

HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade",
              "proxy-authenticate", "proxy-authorization", "te", "trailers"}


class TokenBucket:
    def __init__(self, capacity, refill_per_sec):
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.refill = float(refill_per_sec)
        self.last = time.monotonic()
        self.lock = threading.Lock()

    def take(self, n=1.0):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(self.capacity, self.tokens + (now - self.last) * self.refill)
            self.last = now
            if self.tokens >= n:
                self.tokens -= n
                return True
            return False


class GatewayConfig:
    def __init__(self, origins, variant="header", hardened=False,
                 cache_enabled=True, sticky=False,
                 tool_limits=None, param_limits=None,
                 accepted_versions=(wire.PROTOCOL_2026,)):
        self.origins = [urlparse(u) for u in origins]
        self.variant = variant
        self.hardened = hardened
        self.cache_enabled = cache_enabled
        self.sticky = sticky
        # {"fetch_metrics": (capacity, per_sec)} -> throttle ONE tool by name
        self.tool_limits = {k: TokenBucket(*v) for k, v in (tool_limits or {}).items()}
        # {("Tenant","noisy-co"): (capacity, per_sec)} -> throttle by tool ARGUMENT
        self.param_limits = {k: TokenBucket(*v) for k, v in (param_limits or {}).items()}
        self.accepted_versions = set(accepted_versions)


class GatewayStats:
    def __init__(self):
        self.lock = threading.Lock()
        self.d = {"requests": 0, "cache_hits": 0, "cache_misses": 0,
                  "origin_requests": 0, "rate_limited": 0, "rejected_version": 0,
                  "bodies_parsed": 0, "bytes_buffered": 0, "session_pins": 0,
                  "leaked_from_cache": 0}
        self.per_instance = {}
        self.cpu_ns_routing = 0
        # Time from start of request to the point where the routing key is
        # known. For "body" this includes reading and parsing the whole POST,
        # because the decision cannot be made before that. For "header" it
        # excludes the body read, because a streaming gateway forwards the body
        # without ever holding it. This is the number that reflects
        # architecture rather than this proxy's implementation language.
        self.cpu_ns_decision = 0

    def bump(self, key, n=1):
        with self.lock:
            self.d[key] = self.d.get(key, 0) + n

    def instance(self, name):
        with self.lock:
            self.per_instance[name] = self.per_instance.get(name, 0) + 1

    def snapshot(self):
        with self.lock:
            return (dict(self.d), dict(self.per_instance),
                    self.cpu_ns_routing, self.cpu_ns_decision)


class _Cache:
    """Gateway-side cache for cacheable results, honouring ttlMs and cacheScope."""

    def __init__(self):
        self.entries = {}
        self.lock = threading.Lock()

    def key(self, method, name, auth_context, scope, hardened):
        if not hardened:
            # The naive key. This is the bug: it ignores who asked.
            return (method, name)
        if scope == "private":
            return (method, name, auth_context)
        return (method, name)

    def get(self, key, now_ms):
        with self.lock:
            e = self.entries.get(key)
            if e is None:
                return None
            if not wire.is_fresh(e["received_ms"], e["ttl_ms"], now_ms):
                del self.entries[key]
                return None
            return e

    def put(self, key, payload, ttl_ms, scope, now_ms, served_to):
        if ttl_ms is None or ttl_ms <= 0:
            return                      # ttlMs 0 or absent means immediately stale
        with self.lock:
            self.entries[key] = {"payload": payload, "ttl_ms": ttl_ms, "scope": scope,
                                 "received_ms": now_ms, "served_to": served_to}


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "four-arms-gateway/1.0"

    def log_message(self, *args):
        pass

    @property
    def cfg(self) -> GatewayConfig:
        return self.server.cfg

    @property
    def stats(self) -> GatewayStats:
        return self.server.stats

    def do_POST(self):
        self.stats.bump("requests")
        length = int(self.headers.get("content-length") or 0)
        headers = {k.lower(): v for k, v in self.headers.items()}
        auth_context = headers.get("authorization") or headers.get("x-demo-role") or "anon"

        t0 = time.perf_counter_ns()

        # ---- routing decision -------------------------------------------
        if self.cfg.variant == "body":
            raw = self.rfile.read(length)
            self.stats.bump("bytes_buffered", len(raw))
            self.stats.bump("bodies_parsed")
            try:
                body = json.loads(raw)
            except Exception:
                return self._raw(400, {"jsonrpc": "2.0", "id": None,
                                       "error": {"code": -32700, "message": "parse error"}})
            method = body.get("method")
            params = body.get("params") or {}
            name = params.get("name") or params.get("uri")
            param_values = {}
            schema = wire.__dict__  # not used in this variant
            args = params.get("arguments") or {}
            for hk, hv in headers.items():
                if hk.startswith("mcp-param-"):
                    param_values[hk[len("mcp-param-"):]] = args.get(hk[len("mcp-param-"):])
            self.stats.cpu_ns_decision += time.perf_counter_ns() - t0
        else:
            # Header-only. The body is not read yet and may never be parsed here.
            version = headers.get("mcp-protocol-version")
            if self.cfg.hardened and version not in self.cfg.accepted_versions:
                # Older revisions did not require header/body agreement, so a
                # mirrored header from one of them is not trustworthy.
                self.stats.bump("rejected_version")
                self.stats.cpu_ns_routing += time.perf_counter_ns() - t0
                self.stats.cpu_ns_decision += time.perf_counter_ns() - t0
                return self._raw(400, {"jsonrpc": "2.0", "id": None,
                                       "error": {"code": wire.HEADER_MISMATCH,
                                                 "message": f"protocol version {version!r} does not "
                                                            f"guarantee header/body validation"}})
            method = headers.get("mcp-method")
            raw_name = headers.get("mcp-name")
            # MUST decode the sentinel before using the value for policy.
            name = wire.decode_header_value(raw_name) if raw_name else None
            param_values = {hk[len("mcp-param-"):]: wire.decode_header_value(hv)
                            for hk, hv in headers.items() if hk.startswith("mcp-param-")}
            self.stats.cpu_ns_decision += time.perf_counter_ns() - t0
            raw = self.rfile.read(length)      # pass-through only, after routing

        # ---- rate limiting on the routing key ---------------------------
        bucket = self.cfg.tool_limits.get(name)
        if bucket and not bucket.take():
            self.stats.bump("rate_limited")
            self.stats.cpu_ns_routing += time.perf_counter_ns() - t0
            return self._raw(429, {"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32029,
                                             "message": f"rate limit exceeded for tool {name!r}"}})
        for pname, pval in param_values.items():
            pb = self.cfg.param_limits.get((pname, pval))
            if pb and not pb.take():
                self.stats.bump("rate_limited")
                self.stats.cpu_ns_routing += time.perf_counter_ns() - t0
                return self._raw(429, {"jsonrpc": "2.0", "id": None,
                                       "error": {"code": -32029,
                                                 "message": f"rate limit exceeded for "
                                                            f"{pname}={pval!r}"}})

        self.stats.cpu_ns_routing += time.perf_counter_ns() - t0

        # ---- cache ------------------------------------------------------
        cache = self.server.cache
        cache_key = None
        if self.cfg.cache_enabled and method in wire.CACHEABLE_METHODS:
            # Look for a private entry belonging to THIS authorization context
            # first, then for a shareable public entry. A hardened gateway still
            # honours "public" as shareable -- that is what the field means. It
            # just refuses to share "private".
            now_ms = time.time() * 1000
            hit = cache.get(cache.key(method, name, auth_context, "private",
                                      self.cfg.hardened), now_ms)
            if hit is None:
                hit = cache.get(cache.key(method, name, auth_context, "public",
                                          self.cfg.hardened), now_ms)
            if hit is not None:
                self.stats.bump("cache_hits")
                if hit["scope"] == "private" and hit["served_to"] != auth_context:
                    # Served one caller's private result to a different caller.
                    self.stats.bump("leaked_from_cache")
                return self._raw(200, hit["payload"], extra={"x-gw-cache": "HIT"})
            self.stats.bump("cache_misses")
            cache_key = (method, name, auth_context)

        # ---- forward ----------------------------------------------------
        target = self._pick(headers)
        self.stats.bump("origin_requests")
        status, resp_headers, resp_body = self._forward(target, raw, headers)

        passthrough = {k.lower(): v for k, v in resp_headers.items()
                       if k.lower() in ("mcp-session-id", "x-accel-buffering")}
        minted = passthrough.get("mcp-session-id")
        if minted and self.cfg.sticky:
            with self.server.affinity_lock:
                self.server.affinity[minted] = target
        instance = None
        try:
            parsed = json.loads(resp_body)
            instance = (((parsed.get("result") or {}).get("serverInfo") or {}).get("instance"))
        except Exception:
            parsed = None
        self.stats.instance(instance or f"{target.hostname}:{target.port}")

        # Store cacheable results using the origin's own hints.
        if cache_key and parsed and isinstance(parsed.get("result"), dict):
            result = parsed["result"]
            ttl = result.get("ttlMs")
            scope = result.get("cacheScope")
            if ttl is not None:
                cache.put(cache.key(method, name, auth_context, scope, self.cfg.hardened),
                          parsed, ttl, scope, time.time() * 1000, auth_context)

        extra = dict(passthrough)
        if cache_key:
            extra["x-gw-cache"] = "MISS"
        self._raw(status, parsed if parsed is not None else resp_body, extra=extra)

    def _pick(self, headers):
        origins = self.cfg.origins
        if self.cfg.sticky:
            sid = headers.get("mcp-session-id")
            if sid:
                with self.server.affinity_lock:
                    pinned = self.server.affinity.get(sid)
                if pinned is not None:
                    self.stats.bump("session_pins")
                    return pinned
        with self.server.rr_lock:
            self.server.rr = (self.server.rr + 1) % len(origins)
            return origins[self.server.rr]

    def _forward(self, target, raw, headers):
        conn = http.client.HTTPConnection(target.hostname, target.port, timeout=10)
        fwd = {k: v for k, v in headers.items() if k not in HOP_BY_HOP and k != "host"}
        fwd["content-length"] = str(len(raw))
        try:
            conn.request("POST", target.path or "/mcp", body=raw, headers=fwd)
            r = conn.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        finally:
            conn.close()

    def _raw(self, status, obj, extra=None):
        payload = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)


class Gateway(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, cfg: GatewayConfig, port=0):
        super().__init__(("127.0.0.1", port), GatewayHandler)
        self.cfg = cfg
        self.stats = GatewayStats()
        self.cache = _Cache()
        self.rr = -1
        self.rr_lock = threading.Lock()
        # Arm 1 only: session id -> origin that minted it. This table is the
        # shared state the stateless revision lets you delete. With more than
        # one gateway replica it has to live in Redis or equivalent.
        self.affinity = {}
        self.affinity_lock = threading.Lock()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/mcp"


def start_gateway(cfg: GatewayConfig):
    g = Gateway(cfg)
    threading.Thread(target=g.serve_forever, daemon=True).start()
    return g
