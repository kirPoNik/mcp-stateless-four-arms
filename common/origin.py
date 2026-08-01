"""
MCP origin server. One process, two protocol eras, four arms.

Arm 1  sessioned    2025-11-25: initialize -> Mcp-Session-Id, state in an
                    instance-local session store. Any request that lands on the
                    wrong instance fails, which is the whole point of arm 1.
Arm 2  stateless    2026-07-28: state behind server-minted handles. The client
                    threads the handle; the model never sees it.
Arm 3  stateless    same server, but the model threads the handle.
Arm 4  stateless    same server with hardened=True: handle ownership checks,
                    HMAC-signed requestState, correct cacheScope.

Arms 2 and 3 are the SAME server. They differ only in who threads the handle,
which is a client-side decision. That is the finding, so the code has to make it
structurally obvious rather than asserting it in prose.

Pure stdlib.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import wire

TTL_MS_DEFAULT = 300_000          # 5 minutes, the value used in the spec's own example
SIGNING_KEY = b"four-arms-demo-key-not-a-secret"


# --------------------------------------------------------------------------
# Tool catalogue
# --------------------------------------------------------------------------
# Four workflow tools that require handle threading, plus six filler tools so
# tools/list is a realistic size. execute_sql and fetch_metrics carry
# x-mcp-header annotations so the gateway can route on a tool ARGUMENT.

def _tool(name, desc, props, required, annotations=None):
    schema = {"type": "object", "properties": props, "required": required}
    return {"name": name, "description": desc, "inputSchema": schema}


TOOLS = [
    _tool("add_change", "Add a change to an existing deployment plan.",
          {"plan_id": {"type": "string", "description": "Plan handle from create_plan."},
           "resource": {"type": "string"},
           "action": {"type": "string", "enum": ["create", "update", "destroy"]}},
          ["plan_id", "resource", "action"]),
    _tool("apply_plan", "Apply a validated deployment plan. Requires confirmation.",
          {"plan_id": {"type": "string", "description": "Plan handle from create_plan."}},
          ["plan_id"]),
    _tool("create_plan", "Create a deployment plan. Returns a plan handle.",
          {"environment": {"type": "string", "description": "Target environment.",
                           "x-mcp-header": "Environment"},
           "description": {"type": "string"}},
          ["environment"]),
    _tool("execute_sql", "Run a read-only query in a region.",
          {"region": {"type": "string", "description": "Region to execute in.",
                      "x-mcp-header": "Region"},
           "query": {"type": "string"}},
          ["region", "query"]),
    _tool("fetch_metrics", "Fetch metrics for a tenant. Expensive.",
          {"tenant": {"type": "string", "x-mcp-header": "Tenant"},
           "window_minutes": {"type": "integer", "x-mcp-header": "Window"}},
          ["tenant"]),
    _tool("list_environments", "List deployable environments.", {}, []),
    _tool("lookup_runbook", "Find a runbook by service name.",
          {"service": {"type": "string"}}, ["service"]),
    _tool("rotate_credential", "Rotate a credential. Privileged.",
          {"credential_id": {"type": "string"}}, ["credential_id"]),
    _tool("search_logs", "Search logs.",
          {"query": {"type": "string"}, "limit": {"type": "integer"}}, ["query"]),
    _tool("validate_plan", "Validate a deployment plan.",
          {"plan_id": {"type": "string", "description": "Plan handle from create_plan."}},
          ["plan_id"]),
]

# Tools only visible to operators. Used to demonstrate the cacheScope leak:
# a per-user filtered list marked "public" is shareable across access tokens.
PRIVILEGED_TOOLS = {"rotate_credential", "apply_plan"}

SCHEMA_BY_NAME = {t["name"]: t["inputSchema"] for t in TOOLS}


def tools_for(role, deterministic=True):
    """tools/list payload for a role.

    Deterministic ordering is a SHOULD in this revision, to enable client-side
    caching and improve LLM prompt cache hit rates. Set deterministic=False to
    measure what shuffling costs.
    """
    visible = [t for t in TOOLS if role == "operator" or t["name"] not in PRIVILEGED_TOOLS]
    out = sorted(visible, key=lambda t: t["name"]) if deterministic else _shuffled(visible)
    return out


def _shuffled(items):
    items = list(items)
    # Deliberately unstable: a different order on every call.
    for i in range(len(items) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        items[i], items[j] = items[j], items[i]
    return items


# --------------------------------------------------------------------------
# requestState (MRTR)
# --------------------------------------------------------------------------
# MRTR requirement 3 lets servers encode requestState "in any format (e.g.
# base64-encoded JSON, encrypted JWT, serialized binary)". Requirement 4 then
# says servers MUST treat it as attacker-controlled and MUST protect its
# integrity (HMAC or AEAD) when it influences authorization, resource access or
# business logic -- omission is allowed only when tampering can do nothing worse
# than fail the request. Requirement 5 adds principal, expiry and originating-
# request binding to stop replay.
#
# hardened=False implements requirement 3 only, which is what a reader who stops
# after the permissive sentence will build. For a destructive apply_plan that is
# a MUST violation, and exp6 shows what it costs.
# hardened=True satisfies 4 and 5.

def mint_request_state(payload: dict, hardened: bool) -> str:
    raw = json.dumps(payload, sort_keys=True).encode()
    if not hardened:
        return base64.b64encode(raw).decode()
    mac = hmac.new(SIGNING_KEY, raw, hashlib.sha256).digest()[:16]
    return base64.b64encode(raw + b"." + base64.b64encode(mac)).decode()


def read_request_state(blob: str, hardened: bool):
    """Return (payload, reason_rejected). payload is None when rejected."""
    try:
        decoded = base64.b64decode(blob.encode())
    except Exception:
        return None, "undecodable"
    if not hardened:
        try:
            return json.loads(decoded), None
        except Exception:
            return None, "malformed json"
    if b"." not in decoded:
        return None, "unsigned"
    raw, mac_b64 = decoded.rsplit(b".", 1)
    try:
        mac = base64.b64decode(mac_b64)
    except Exception:
        return None, "bad mac encoding"
    expect = hmac.new(SIGNING_KEY, raw, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(mac, expect):
        return None, "bad signature"
    try:
        payload = json.loads(raw)
    except Exception:
        return None, "malformed json"
    if payload.get("exp", 0) < time.time():
        return None, "expired"
    return payload, None


# --------------------------------------------------------------------------
# Server state
# --------------------------------------------------------------------------

class OriginState:
    """Instance-local state. Deliberately NOT shared between instances.

    Arm 1 keeps workflow state under a session id, so a request that lands on
    another instance cannot find it. Arms 2-4 keep it under a handle, which is
    also instance-local here -- so the handle experiments use a single shared
    store to model a real backing database. See `shared_store`.
    """

    def __init__(self, instance_id, hardened=False, deterministic_tools=True,
                 ttl_ms=TTL_MS_DEFAULT, cache_scope_override=None, shared_store=None):
        self.instance_id = instance_id
        self.hardened = hardened
        self.deterministic_tools = deterministic_tools
        self.ttl_ms = ttl_ms
        self.cache_scope_override = cache_scope_override
        self.sessions = {}                       # arm 1 only, instance-local
        self.plans = shared_store if shared_store is not None else {}
        self.lock = threading.Lock()
        self.counters = {"requests": 0, "tools_list": 0, "tools_call": 0,
                         "header_mismatch": 0, "session_miss": 0}

    def cache_scope_for(self, method, role):
        if self.cache_scope_override:
            return self.cache_scope_override
        if method != "tools/list":
            return "private"
        # Correct behaviour: a list filtered per role is user-specific, so it is
        # private. A server that marks it public is conformant-looking and leaky.
        if not self.hardened:
            return "public"
        return "private" if role == "operator" else "public"


# --------------------------------------------------------------------------
# Request handling
# --------------------------------------------------------------------------

class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "four-arms-origin/1.0"

    @property
    def st(self) -> OriginState:
        return self.server.state

    def log_message(self, *args):
        pass

    def do_GET(self):
        # The GET stream endpoint is removed in this revision.
        self._raw(405, {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32601, "message": "GET is not supported in 2026-07-28"}})

    def do_DELETE(self):
        self._raw(405, {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32601, "message": "DELETE is not supported in 2026-07-28"}})

    def do_POST(self):
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length)
        with self.st.lock:
            self.st.counters["requests"] += 1
        try:
            body = json.loads(raw)
        except Exception:
            return self._raw(400, {"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32700, "message": "parse error"}})

        headers = {k.lower(): v for k, v in self.headers.items()}
        version = headers.get("mcp-protocol-version")
        role = headers.get("x-demo-role", "viewer")     # stands in for an auth context
        auth = headers.get("authorization", "")

        # --- legacy era (arm 1) -------------------------------------------
        if version == wire.PROTOCOL_2025 or body.get("method") == "initialize":
            return self._legacy(body, headers, role)

        # --- modern era (arms 2-4) ----------------------------------------
        method = body.get("method")
        schema = None
        if method == "tools/call":
            schema = SCHEMA_BY_NAME.get((body.get("params") or {}).get("name"))
        problem = wire.validate_request(headers, body, input_schema_for=schema)
        if problem:
            status, err = problem
            with self.st.lock:
                self.st.counters["header_mismatch"] += 1
            return self._raw(status, err)

        if method == "server/discover":
            return self._ok(body, {
                "protocolVersion": wire.PROTOCOL_2026,
                "serverInfo": {"name": "four-arms-origin", "version": "1.0",
                               "instance": self.st.instance_id},
                "capabilities": {"tools": {"listChanged": True}, "extensions": {}},
            })

        if method == "tools/list":
            with self.st.lock:
                self.st.counters["tools_list"] += 1
            return self._ok(body, {
                "tools": tools_for(role, self.st.deterministic_tools),
                "ttlMs": self.st.ttl_ms,
                "cacheScope": self.st.cache_scope_for("tools/list", role),
            })

        if method == "tools/call":
            with self.st.lock:
                self.st.counters["tools_call"] += 1
            return self._tools_call(body, role, auth)

        return self._raw(404, {"jsonrpc": "2.0", "id": body.get("id"),
                               "error": {"code": wire.METHOD_NOT_FOUND,
                                         "message": f"unknown method {method!r}"}})

    # ---------------- arm 1: sessioned ----------------

    def _legacy(self, body, headers, role):
        method = body.get("method")
        if method == "initialize":
            sid = secrets.token_hex(8)
            with self.st.lock:
                self.st.sessions[sid] = {"role": role, "plans": {}}
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("mcp-session-id", sid)
            payload = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": {
                "protocolVersion": wire.PROTOCOL_2025,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "four-arms-origin", "version": "1.0",
                               "instance": self.st.instance_id},
            }}).encode()
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        sid = headers.get("mcp-session-id")
        with self.st.lock:
            session = self.st.sessions.get(sid)
        if session is None:
            # The arm 1 failure mode: right protocol, wrong instance.
            with self.st.lock:
                self.st.counters["session_miss"] += 1
            return self._raw(404, {"jsonrpc": "2.0", "id": body.get("id"),
                                   "error": {"code": -32001,
                                             "message": f"unknown session on instance "
                                                        f"{self.st.instance_id}"}})

        if method == "tools/list":
            with self.st.lock:
                self.st.counters["tools_list"] += 1
            # No ttlMs/cacheScope in this era: lists could vary per connection,
            # so there was nothing safe to cache at a shared gateway.
            return self._ok(body, {"tools": tools_for(session["role"],
                                                      self.st.deterministic_tools)})

        if method == "tools/call":
            with self.st.lock:
                self.st.counters["tools_call"] += 1
            params = body.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            # State lives in the session. The model never sees an identifier.
            return self._workflow(body, name, args, store=session["plans"],
                                  owner=sid, sessioned=True)

        return self._raw(404, {"jsonrpc": "2.0", "id": body.get("id"),
                               "error": {"code": wire.METHOD_NOT_FOUND, "message": "unknown"}})

    # ---------------- arms 2-4: stateless ----------------

    def _tools_call(self, body, role, auth):
        params = body.get("params") or {}
        name = params.get("name")
        args = params.get("arguments") or {}

        if name in PRIVILEGED_TOOLS and role != "operator":
            # cacheScope MUST NOT be the only access control.
            return self._ok(body, {"isError": True, "content": [
                {"type": "text", "text": f"{name} requires the operator role"}]})

        return self._workflow(body, name, args, store=self.st.plans,
                              owner=auth or role, sessioned=False,
                              input_responses=params.get("inputResponses"),
                              request_state=params.get("requestState"))

    # ---------------- the workflow itself ----------------

    def _workflow(self, body, name, args, *, store, owner, sessioned,
                  input_responses=None, request_state=None):
        hardened = self.st.hardened

        if name == "create_plan":
            env = args.get("environment", "unknown")
            # Hardened servers prefix handles so cross-workflow reuse is
            # detectable and the shape is distinguishable from a UUID.
            handle = (f"plan-{env}-{secrets.token_hex(4)}" if hardened
                      else secrets.token_hex(16))
            with self.st.lock:
                store[handle] = {"owner": owner, "environment": env, "changes": [],
                                 "validated": False, "applied": False,
                                 "created": time.time()}
            result = {"content": [{"type": "text",
                                   "text": f"Plan created for {env}."}],
                      "structuredContent": {"plan_id": handle, "environment": env}}
            if sessioned:
                # Arm 1: the identifier is not returned to the caller at all.
                result["structuredContent"] = {"environment": env, "status": "created"}
                with self.st.lock:
                    store["__active__"] = handle
            return self._ok(body, result)

        if name in ("add_change", "validate_plan", "apply_plan"):
            if sessioned:
                with self.st.lock:
                    handle = store.get("__active__")
            else:
                handle = args.get("plan_id")

            plan, reason = self._resolve(store, handle, owner, hardened)
            if plan is None:
                return self._ok(body, {"isError": True, "handleError": reason,
                                       "content": [{"type": "text",
                                                    "text": f"cannot use plan handle: {reason}"}]})

            if name == "add_change":
                with self.st.lock:
                    plan["changes"].append({"resource": args.get("resource"),
                                            "action": args.get("action")})
                    n = len(plan["changes"])
                return self._ok(body, {"content": [{"type": "text",
                                                    "text": f"Change added. Plan has {n} change(s)."}],
                                       "structuredContent": {"change_count": n}})

            if name == "validate_plan":
                with self.st.lock:
                    plan["validated"] = True
                    n = len(plan["changes"])
                return self._ok(body, {"content": [{"type": "text",
                                                    "text": f"Plan valid. {n} change(s) ready."}],
                                       "structuredContent": {"valid": True, "change_count": n}})

            # apply_plan uses MRTR: it needs confirmation before doing anything.
            if not plan["validated"]:
                return self._ok(body, {"isError": True, "content": [
                    {"type": "text", "text": "plan must be validated first"}]})

            if input_responses is None:
                state = mint_request_state({"plan_id": handle, "owner": owner,
                                            "step": "confirm",
                                            "exp": time.time() + 300}, hardened)
                return self._ok(body, {
                    "resultType": "inputRequired",
                    "inputRequests": {"confirm": {
                        "type": "elicitation",
                        "message": f"Apply {len(plan['changes'])} change(s) to "
                                   f"{plan['environment']}?",
                        "schema": {"type": "boolean"}}},
                    "requestState": state,
                })

            payload, why = read_request_state(request_state or "", hardened)
            if payload is None:
                return self._ok(body, {"isError": True, "stateError": why,
                                       "content": [{"type": "text",
                                                    "text": f"requestState rejected: {why}"}]})
            # Does the echoed state agree with the call it is resuming?
            if payload.get("plan_id") != handle:
                return self._ok(body, {"isError": True, "stateError": "cross-request",
                                       "content": [{"type": "text",
                                                    "text": "requestState is for a different plan"}]})
            if hardened and payload.get("owner") != owner:
                return self._ok(body, {"isError": True, "stateError": "cross-owner",
                                       "content": [{"type": "text",
                                                    "text": "requestState belongs to another caller"}]})
            if not input_responses.get("confirm"):
                return self._ok(body, {"content": [{"type": "text", "text": "Apply cancelled."}]})
            with self.st.lock:
                plan["applied"] = True
            return self._ok(body, {"content": [{"type": "text",
                                                "text": f"Applied to {plan['environment']}."}],
                                   "structuredContent": {"applied": True}})

        # Filler tools: echo enough to be measurable.
        if name in SCHEMA_BY_NAME:
            return self._ok(body, {"content": [{"type": "text", "text": f"{name} ok"}],
                                   "structuredContent": {"tool": name, "args": args}})

        return self._raw(404, {"jsonrpc": "2.0", "id": body.get("id"),
                               "error": {"code": wire.INVALID_PARAMS,
                                         "message": f"unknown tool {name!r}"}})

    def _resolve(self, store, handle, owner, hardened):
        """Classify a received handle. This classification IS the experiment."""
        if handle is None:
            return None, "omitted"
        if not isinstance(handle, str) or not handle:
            return None, "malformed"
        with self.st.lock:
            plan = store.get(handle)
        if plan is None:
            # A naive server cannot tell a hallucinated handle from an expired
            # one. A hardened server can at least check the shape.
            if hardened and not handle.startswith("plan-"):
                return None, "wrong_shape"
            return None, "never_issued"
        if hardened and plan["owner"] != owner:
            return None, "cross_owner"
        if plan["applied"]:
            return None, "already_applied"
        return plan, None

    # ---------------- responses ----------------

    def _ok(self, body, result):
        self._raw(200, {"jsonrpc": "2.0", "id": body.get("id"), "result": result})

    def _raw(self, status, obj):
        payload = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class Origin(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, state: OriginState, port=0):
        super().__init__(("127.0.0.1", port), OriginHandler)
        self.state = state

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}/mcp"


def start_origins(n=3, **kwargs):
    """Start n origin instances. Returns (servers, threads)."""
    shared = kwargs.pop("shared_store", None)
    servers = []
    for i in range(n):
        st = OriginState(instance_id=f"origin-{i+1}", shared_store=shared, **kwargs)
        s = Origin(st)
        t = threading.Thread(target=s.serve_forever, daemon=True)
        t.start()
        servers.append(s)
    return servers
