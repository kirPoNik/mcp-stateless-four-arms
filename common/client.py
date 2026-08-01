"""
Client for the four arms.

`Client` speaks 2026-07-28 correctly. `raw_post` exists so the experiments can
send traffic a conforming client would never emit: mismatched headers,
downgraded protocol versions, replayed requestState.

Arm 2 vs arm 3 lives here, in `handle_mode`:
  "client"  the client remembers the handle and injects it. The model is never
            shown the identifier and cannot corrupt it.
  "model"   the handle is returned to the caller and threaded back in by
            whatever is driving the conversation.
"""

import http.client
import json
from urllib.parse import urlparse

from . import wire


class Client:
    def __init__(self, url, *, role="viewer", auth=None, protocol=wire.PROTOCOL_2026,
                 handle_mode="model"):
        self.u = urlparse(url)
        self.role = role
        self.auth = auth
        self.protocol = protocol
        self.handle_mode = handle_mode
        self.session_id = None
        self.tool_schemas = {}
        self.client_handles = {}       # arm 2: handles the model never sees
        self._id = 0

    def _next_id(self):
        self._id += 1
        return self._id

    def _base_headers(self):
        h = {"x-demo-role": self.role}
        if self.auth:
            h["authorization"] = self.auth
        return h

    def raw_post(self, headers, body_bytes):
        """Send exactly these headers and bytes. No validation, no fixing up."""
        conn = http.client.HTTPConnection(self.u.hostname, self.u.port, timeout=10)
        h = dict(headers)
        h.setdefault("content-length", str(len(body_bytes)))
        try:
            conn.request("POST", self.u.path or "/mcp", body=body_bytes, headers=h)
            r = conn.getresponse()
            raw = r.read()
            try:
                return r.status, dict(r.getheaders()), json.loads(raw)
            except Exception:
                return r.status, dict(r.getheaders()), raw
        finally:
            conn.close()

    def call(self, method, params=None):
        headers, body = wire.build_request(
            method, params, request_id=self._next_id(), protocol=self.protocol,
            input_schema=self.tool_schemas.get((params or {}).get("name")))
        headers.update(self._base_headers())
        return self.raw_post(headers, body)

    # ---- legacy era ----

    def initialize(self):
        body = json.dumps({"jsonrpc": "2.0", "id": self._next_id(), "method": "initialize",
                           "params": {"protocolVersion": wire.PROTOCOL_2025,
                                      "capabilities": {},
                                      "clientInfo": {"name": "four-arms", "version": "1.0"}}}).encode()
        h = {"content-type": "application/json", "mcp-protocol-version": wire.PROTOCOL_2025,
             "mcp-method": "initialize"}
        h.update(self._base_headers())
        status, resp_headers, payload = self.raw_post(h, body)
        self.session_id = resp_headers.get("mcp-session-id") or resp_headers.get("Mcp-Session-Id")
        return status, payload

    def legacy_call(self, method, params=None):
        body = json.dumps({"jsonrpc": "2.0", "id": self._next_id(),
                           "method": method, "params": params or {}}).encode()
        h = {"content-type": "application/json", "mcp-protocol-version": wire.PROTOCOL_2025,
             "mcp-method": method}
        if self.session_id:
            h["mcp-session-id"] = self.session_id
        h.update(self._base_headers())
        return self.raw_post(h, body)

    # ---- convenience ----

    def list_tools(self):
        status, _, payload = self.call("tools/list")
        result = (payload or {}).get("result") or {}
        for t in result.get("tools", []):
            self.tool_schemas[t["name"]] = t["inputSchema"]
        return result

    def call_tool(self, name, arguments, *, extra_params=None):
        params = {"name": name, "arguments": dict(arguments)}
        if self.handle_mode == "client" and name in ("add_change", "validate_plan", "apply_plan"):
            # Arm 2: inject the handle the client is holding. Anything the caller
            # supplied is discarded, so a wrong identifier cannot reach the server.
            params["arguments"]["plan_id"] = self.client_handles.get("plan")
        if extra_params:
            params.update(extra_params)
        status, _, payload = self.call("tools/call", params)
        result = (payload or {}).get("result") or {}
        if name == "create_plan" and self.handle_mode == "client":
            sc = result.get("structuredContent") or {}
            if sc.get("plan_id"):
                self.client_handles["plan"] = sc["plan_id"]
                # Hide the identifier from whatever is upstream of this client.
                result = dict(result)
                result["structuredContent"] = {k: v for k, v in sc.items() if k != "plan_id"}
        return status, result
