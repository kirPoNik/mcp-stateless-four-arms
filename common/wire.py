"""
Streamable HTTP wire rules for MCP 2026-07-28 (release candidate).

Implemented directly from the specification text, not from an SDK:
  - modelcontextprotocol.io/specification/draft/basic/transports/streamable-http
  - modelcontextprotocol.io/specification/draft/server/utilities/caching
  - modelcontextprotocol.io/specification/draft/basic/patterns/mrtr

Why a reference implementation instead of mcp==2.0.0b1: the deterministic
experiments in this repo need to send deliberately non-conforming traffic
(mismatched headers, downgraded protocol versions, replayed requestState).
A conforming SDK client will not emit those. The SDK is exercised separately
in sdk_checks/ to confirm the beta agrees with this implementation.

Pure stdlib. No install step.
"""

import base64
import json
import re

PROTOCOL_2026 = "2026-07-28"
PROTOCOL_2025 = "2025-11-25"

# _meta keys are fixed by the spec (reverse-DNS namespaced).
META_PROTOCOL = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
META_CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"

# JSON-RPC / MCP error codes.
HEADER_MISMATCH = -32020          # spec-allocated, HTTP 400
METHOD_NOT_FOUND = -32601         # HTTP 404 in this transport
INVALID_PARAMS = -32602           # replaces the old MCP-custom -32002

# Methods whose Mcp-Name is required, and where its value comes from.
NAME_SOURCE = {
    "tools/call": "name",
    "prompts/get": "name",
    "resources/read": "uri",
}

_SENTINEL_RE = re.compile(r"^=\?base64\?(.*)\?=$")
# RFC 9110 field value: visible ASCII, space, htab.
_HEADER_SAFE_RE = re.compile(r"^[\x21-\x7e]([\x20-\x7e\x09]*[\x21-\x7e])?$")
# RFC 9110 tchar, for x-mcp-header names.
_TCHAR_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


# --------------------------------------------------------------------------
# Value encoding (spec: "Value Encoding")
# --------------------------------------------------------------------------

def encode_header_value(value) -> str:
    """Encode a parameter value for an HTTP header.

    Plain ASCII passes through. Anything else -- non-ASCII, control chars,
    leading/trailing whitespace -- uses the Base64 sentinel. A plain-ASCII
    value that happens to look like the sentinel must also be encoded, or a
    decoder cannot tell it apart from a real encoded value.
    """
    if isinstance(value, bool):
        s = "true" if value else "false"
    elif isinstance(value, int):
        s = str(value)
    elif isinstance(value, str):
        s = value
    else:
        raise TypeError(f"x-mcp-header values must be str/int/bool, got {type(value).__name__}")

    if _HEADER_SAFE_RE.match(s) and not _SENTINEL_RE.match(s):
        return s
    return "=?base64?" + base64.b64encode(s.encode("utf-8")).decode("ascii") + "?="


def decode_header_value(raw: str) -> str:
    """Decode a header value, reversing the Base64 sentinel if present.

    Servers and intermediaries MUST do this before comparing a header to the
    body. A gateway that string-matches the raw header misses every encoded
    value -- see experiments/exp1_routing_cost.py for the failure mode.
    """
    m = _SENTINEL_RE.match(raw)
    if not m:
        return raw
    return base64.b64decode(m.group(1)).decode("utf-8")


# --------------------------------------------------------------------------
# x-mcp-header annotations (spec: "Custom Headers from Tool Parameters")
# --------------------------------------------------------------------------

def collect_header_annotations(input_schema: dict) -> dict:
    """Find x-mcp-header annotations, returning {property_path_tuple: header_name}.

    Enforces the spec constraints. An annotation that violates any of them makes
    the whole tool definition invalid, and a client MUST then exclude that tool
    from tools/list rather than dropping every tool.

    Statically reachable means: the chain from the schema root to the annotated
    property consists only of "properties" keys. Never through items, oneOf/
    anyOf/allOf/not, if/then/else, or $ref.
    """
    found = {}
    seen_names = set()

    def walk(schema: dict, path: tuple):
        props = schema.get("properties")
        if not isinstance(props, dict):
            return
        for prop_name, sub in props.items():
            if not isinstance(sub, dict):
                continue
            here = path + (prop_name,)
            if "x-mcp-header" in sub:
                name = sub["x-mcp-header"]
                _validate_annotation(name, sub, seen_names)
                seen_names.add(name.lower())
                found[here] = name
            walk(sub, here)

    walk(input_schema, ())
    _reject_unreachable_annotations(input_schema, found)
    return found


def _validate_annotation(name, sub, seen_names):
    if not isinstance(name, str) or name == "":
        raise ValueError("x-mcp-header MUST NOT be empty")
    if not _TCHAR_RE.match(name):
        raise ValueError(f"x-mcp-header {name!r} is not a valid HTTP field-name token")
    if name.lower() in seen_names:
        raise ValueError(f"x-mcp-header {name!r} is not case-insensitively unique")
    t = sub.get("type")
    # number is explicitly excluded; only integer, string, boolean are allowed.
    if t not in ("string", "integer", "boolean"):
        raise ValueError(f"x-mcp-header on type {t!r} is not permitted (primitive types only, number excluded)")


_BLOCKED_KEYWORDS = ("items", "oneOf", "anyOf", "allOf", "not", "if", "then", "else", "$ref",
                     "prefixItems", "contains", "additionalProperties")


def _reject_unreachable_annotations(schema, reachable):
    """An annotation hiding under a blocked keyword invalidates the tool."""
    def walk(node, in_blocked):
        if isinstance(node, dict):
            if in_blocked and "x-mcp-header" in node:
                raise ValueError("x-mcp-header on a property that is not statically reachable")
            for k, v in node.items():
                walk(v, in_blocked or k in _BLOCKED_KEYWORDS)
        elif isinstance(node, list):
            for v in node:
                walk(v, in_blocked)
    walk(schema, False)


def extract_at_path(arguments: dict, path: tuple):
    """Read the instance value at an exact property path. Missing -> omit header."""
    cur = arguments
    for key in path:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


# --------------------------------------------------------------------------
# Client side: build a conforming request
# --------------------------------------------------------------------------

def build_request(method, params=None, *, request_id=1, protocol=PROTOCOL_2026,
                  input_schema=None, client_name="four-arms-harness",
                  client_version="1.0.0", extra_meta=None):
    """Return (headers, body_bytes) for one Streamable HTTP POST.

    Mirrors what a conforming client MUST do: protocol version, method, name,
    then any Mcp-Param-* headers from x-mcp-header annotations.
    """
    params = dict(params or {})
    meta = dict(params.get("_meta") or {})
    meta[META_PROTOCOL] = protocol
    meta.setdefault(META_CLIENT_INFO, {"name": client_name, "version": client_version})
    meta.setdefault(META_CLIENT_CAPS, {})
    if extra_meta:
        meta.update(extra_meta)
    params["_meta"] = meta

    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    raw = json.dumps(body).encode("utf-8")

    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": protocol,
        "mcp-method": method,
    }

    src = NAME_SOURCE.get(method)
    if src and src in params:
        headers["mcp-name"] = encode_header_value(params[src])

    if input_schema and method == "tools/call":
        args = params.get("arguments") or {}
        for path, header_name in collect_header_annotations(input_schema).items():
            value = extract_at_path(args, path)
            if value is None:
                continue          # spec: omit the header, server MUST NOT expect it
            headers[f"mcp-param-{header_name.lower()}"] = encode_header_value(value)

    return headers, raw


# --------------------------------------------------------------------------
# Server side: validate headers against the body
# --------------------------------------------------------------------------

def validate_request(headers, body, *, input_schema_for=None, require_modern=True):
    """Validate mirrored headers against the body.

    Returns None when valid, or (http_status, jsonrpc_error_dict) when not.

    The body is the source of truth. This exists to stop the split-brain case
    the spec calls out: a load balancer routing on the header while the server
    executes the body.
    """
    def hdr(name):
        return headers.get(name) or headers.get(name.lower())

    version = hdr("mcp-protocol-version")
    if version is None:
        if require_modern:
            return 400, _err(body, HEADER_MISMATCH, "missing required MCP-Protocol-Version header")
        version = "2025-03-26"          # permitted legacy assumption

    meta = (body.get("params") or {}).get("_meta") or {}
    if version != PROTOCOL_2025 and meta.get(META_PROTOCOL) != version:
        return 400, _err(body, HEADER_MISMATCH,
                         f"MCP-Protocol-Version {version!r} does not match _meta "
                         f"{meta.get(META_PROTOCOL)!r}")

    method = body.get("method")
    h_method = hdr("mcp-method")
    if h_method is None:
        return 400, _err(body, HEADER_MISMATCH, "missing required Mcp-Method header")
    if h_method != method:
        return 400, _err(body, HEADER_MISMATCH,
                         f"Mcp-Method header {h_method!r} does not match body {method!r}")

    src = NAME_SOURCE.get(method)
    if src:
        h_name = hdr("mcp-name")
        if h_name is None:
            return 400, _err(body, HEADER_MISMATCH, "missing required Mcp-Name header")
        body_name = (body.get("params") or {}).get(src)
        if decode_header_value(h_name) != body_name:
            return 400, _err(body, HEADER_MISMATCH,
                             f"Mcp-Name header {decode_header_value(h_name)!r} does not match "
                             f"body {src} {body_name!r}")

    if input_schema_for is not None:
        err = _validate_param_headers(headers, body, input_schema_for)
        if err:
            return err

    return None


def _validate_param_headers(headers, body, input_schema):
    args = (body.get("params") or {}).get("arguments") or {}
    annotations = collect_header_annotations(input_schema)
    for path, header_name in annotations.items():
        key = f"mcp-param-{header_name.lower()}"
        raw = headers.get(key)
        value = extract_at_path(args, path)
        if value is None:
            if raw is not None:
                return 400, _err(body, HEADER_MISMATCH,
                                 f"{key} sent but no value at {'.'.join(path)} in body")
            continue
        if raw is None:
            # Client omitted a header for a value present in the body.
            return 400, _err(body, HEADER_MISMATCH,
                             f"missing {key} for body value at {'.'.join(path)}")
        decoded = decode_header_value(raw)
        if isinstance(value, bool):
            ok = decoded == ("true" if value else "false")
        elif isinstance(value, int):
            # Spec: compare integers numerically, so "42.0" == 42.
            try:
                ok = float(decoded) == float(value)
            except ValueError:
                ok = False
        else:
            ok = decoded == value
        if not ok:
            return 400, _err(body, HEADER_MISMATCH,
                             f"{key} {decoded!r} does not match body value {value!r}")
    return None


def _err(body, code, message):
    return {"jsonrpc": "2.0", "id": body.get("id"), "error": {"code": code, "message": message}}


# --------------------------------------------------------------------------
# Caching hints (spec: server/utilities/caching)
# --------------------------------------------------------------------------

CACHEABLE_METHODS = {
    "tools/list", "prompts/list", "resources/list",
    "resources/templates/list", "resources/read",
}


def is_fresh(received_at_ms, ttl_ms, now_ms):
    """now < t_received + ttlMs. Absent or negative ttlMs is treated as 0."""
    if ttl_ms is None or ttl_ms < 0:
        ttl_ms = 0
    return now_ms < received_at_ms + ttl_ms
