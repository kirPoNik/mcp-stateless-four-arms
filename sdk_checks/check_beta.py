"""
Conformance checks against the real beta SDK.

Everything in experiments/ runs against this repo's own reference implementation
of the wire rules. That is deliberate -- the attacks need to emit traffic a
conforming client will not produce. But it means the numbers describe the SPEC,
not the SDK.

This script closes that gap. It asks the actual beta the questions the
experiments assume the answer to:

  1. Does the SDK server reject a mismatched Mcp-Name with -32020?
  2. Does it reject a missing Mcp-Method?
  3. Does it reject a mismatched MCP-Protocol-Version?
  4. Does tools/list carry ttlMs and cacheScope, and what are the defaults?
  5. Is tools/list ordering stable across calls?
  6. Does the same endpoint still answer the 2025-11-25 initialize handshake?
     (This is what makes the exp4 downgrade path reachable in production.)
  7. What does requestState look like on the wire -- is it readable JSON?

Requirements:
  pip install "mcp[cli]==2.0.0b1"      # exact pin; unpinned installs stay on v1.x

Run:
  python3 sdk_checks/check_beta.py

Any check that reports DIFFERS is a place where this repo's conclusions need to
be re-checked before publishing. Report those as findings, not as bugs in the
repo -- the SDK is beta and the spec is not final until July 28, 2026.
"""

import base64
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

PORT = 8931
BASE = f"http://127.0.0.1:{PORT}/mcp"
PROTOCOL = "2026-07-28"
LEGACY = "2025-11-25"

SERVER_SRC = '''
from mcp.server import MCPServer

mcp = MCPServer("conformance-probe")

@mcp.tool()
def get_weather(location: str) -> str:
    """Look up weather for a location."""
    return f"sunny in {location}"

@mcp.tool()
def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b

@mcp.tool()
def echo(text: str) -> str:
    """Echo text back."""
    return text

if __name__ == "__main__":
    mcp.run(transport="streamable-http", host="127.0.0.1", port=PORT_PLACEHOLDER)
'''


def post(body, headers, timeout=10):
    data = json.dumps(body).encode()
    h = {"content-type": "application/json",
         "accept": "application/json, text/event-stream"}
    h.update(headers)
    req = urllib.request.Request(BASE, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, dict(r.headers), _parse(raw)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, dict(e.headers), _parse(raw)


def _parse(raw):
    text = raw.decode("utf-8", "replace")
    if text.lstrip().startswith("event:") or text.lstrip().startswith("data:"):
        # SSE framing: take the last data: line.
        for line in reversed(text.splitlines()):
            if line.startswith("data:"):
                try:
                    return json.loads(line[5:].strip())
                except Exception:
                    return text
    try:
        return json.loads(text)
    except Exception:
        return text


def modern(method, params=None, extra_headers=None, protocol=PROTOCOL):
    params = dict(params or {})
    meta = dict(params.get("_meta") or {})
    meta["io.modelcontextprotocol/protocolVersion"] = protocol
    meta["io.modelcontextprotocol/clientInfo"] = {"name": "probe", "version": "1.0"}
    meta["io.modelcontextprotocol/clientCapabilities"] = {}
    params["_meta"] = meta
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {"mcp-protocol-version": protocol, "mcp-method": method}
    if method in ("tools/call", "prompts/get"):
        headers["mcp-name"] = params.get("name", "")
    elif method == "resources/read":
        headers["mcp-name"] = params.get("uri", "")
    headers.update(extra_headers or {})
    return post(body, headers)


def wait_ready(proc, seconds=25):
    for _ in range(seconds * 4):
        if proc.poll() is not None:
            return False
        try:
            status, _, _ = modern("tools/list")
            if status in (200, 400, 404):
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


CHECKS = []


def check(name):
    def deco(fn):
        CHECKS.append((name, fn))
        return fn
    return deco


@check("1. mismatched Mcp-Name is rejected with -32020")
def c1():
    status, _, payload = modern("tools/call",
                                {"name": "get_weather", "arguments": {"location": "Oslo"}},
                                extra_headers={"mcp-name": "add"})
    code = ((payload or {}).get("error") or {}).get("code") if isinstance(payload, dict) else None
    ok = status == 400 and code == -32020
    return ok, f"HTTP {status}, error code {code}"


@check("2. missing Mcp-Method is rejected")
def c2():
    params = {"_meta": {"io.modelcontextprotocol/protocolVersion": PROTOCOL,
                        "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "1"},
                        "io.modelcontextprotocol/clientCapabilities": {}}}
    status, _, payload = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                               "params": params},
                              {"mcp-protocol-version": PROTOCOL})
    code = ((payload or {}).get("error") or {}).get("code") if isinstance(payload, dict) else None
    return status == 400, f"HTTP {status}, error code {code}"


@check("3. MCP-Protocol-Version disagreeing with _meta is rejected")
def c3():
    params = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2025-11-25",
                        "io.modelcontextprotocol/clientInfo": {"name": "probe", "version": "1"},
                        "io.modelcontextprotocol/clientCapabilities": {}}}
    status, _, payload = post({"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                               "params": params},
                              {"mcp-protocol-version": PROTOCOL, "mcp-method": "tools/list"})
    code = ((payload or {}).get("error") or {}).get("code") if isinstance(payload, dict) else None
    return status == 400, f"HTTP {status}, error code {code}"


@check("4. tools/list carries ttlMs and cacheScope")
def c4():
    status, _, payload = modern("tools/list")
    result = (payload or {}).get("result") or {} if isinstance(payload, dict) else {}
    ttl = result.get("ttlMs")
    scope = result.get("cacheScope")
    return (ttl is not None and scope is not None), f"ttlMs={ttl!r} cacheScope={scope!r}"


@check("5. tools/list ordering is stable across calls")
def c5():
    orders = []
    for _ in range(5):
        status, _, payload = modern("tools/list")
        result = (payload or {}).get("result") or {} if isinstance(payload, dict) else {}
        orders.append([t.get("name") for t in result.get("tools", [])])
    stable = all(o == orders[0] for o in orders)
    return stable, f"first order {orders[0]}, stable={stable}"


@check("6. the same endpoint still answers the legacy initialize handshake")
def c6():
    status, headers, payload = post(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": LEGACY, "capabilities": {},
                    "clientInfo": {"name": "old-client", "version": "1.0"}}},
        {"mcp-protocol-version": LEGACY})
    sid = headers.get("mcp-session-id") or headers.get("Mcp-Session-Id")
    served = status == 200
    return served, (f"HTTP {status}, session id {'issued' if sid else 'not issued'}. "
                    f"If served, the exp4 downgrade path is reachable on this SDK.")


@check("7. legacy tools/call with a lying Mcp-Name (the exp4 attack)")
def c7():
    status, headers, payload = post(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": LEGACY, "capabilities": {},
                    "clientInfo": {"name": "old-client", "version": "1.0"}}},
        {"mcp-protocol-version": LEGACY})
    sid = headers.get("mcp-session-id") or headers.get("Mcp-Session-Id")
    if status != 200:
        return None, f"legacy handshake not served (HTTP {status}); attack not applicable"
    h = {"mcp-protocol-version": LEGACY, "mcp-method": "tools/call",
         "mcp-name": "add"}                      # the lie: really calling get_weather
    if sid:
        h["mcp-session-id"] = sid
    status, _, payload = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                               "params": {"name": "get_weather",
                                          "arguments": {"location": "Oslo"}}}, h)
    executed = "sunny" in json.dumps(payload)
    # A bypass here means header-based policy is unsafe without version pinning.
    return (not executed), (f"HTTP {status}, get_weather executed={executed}. "
                            f"executed=True means the mirrored header was NOT validated "
                            f"in the legacy path -- pin the version at your gateway.")


@check("8. resultType spelling for InputRequiredResult")
def c8():
    """The RC announcement shows "resultType": "inputRequired". The MRTR
    specification page shows "resultType": "input_required". These disagree.
    Whichever the SDK emits is the one to code against; report the other."""
    return None, ('announcement says "inputRequired", spec page says "input_required" -- '
                  'check what your SDK emits and which one its client accepts. '
                  'Needs a server that returns an InputRequiredResult to probe '
                  'automatically; recorded here so it is not forgotten.')


def main():
    src = SERVER_SRC.replace("PORT_PLACEHOLDER", str(PORT))
    with open("/tmp/_probe_server.py", "w") as f:
        f.write(src)

    try:
        import mcp  # noqa: F401
        print(f"mcp package version: {getattr(mcp, '__version__', 'unknown')}")
    except ImportError:
        sys.exit('pip install "mcp[cli]==2.0.0b1"')

    proc = subprocess.Popen([sys.executable, "/tmp/_probe_server.py"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    out_lines = []
    threading.Thread(target=lambda: [out_lines.append(l) for l in proc.stdout],
                     daemon=True).start()

    if not wait_ready(proc):
        proc.terminate()
        print("server did not come up. output:")
        print("".join(out_lines[-40:]))
        sys.exit(1)

    print(f"probing {BASE}\n")
    results = []
    for name, fn in CHECKS:
        try:
            ok, detail = fn()
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
        tag = "AS EXPECTED" if ok else ("N/A" if ok is None else "DIFFERS")
        print(f"[{tag:>11}] {name}\n              {detail}")
        results.append((name, ok, detail))

    proc.terminate()
    differs = [r for r in results if r[1] is False]
    print(f"\n{len(results)-len(differs)}/{len(results)} checks matched expectations.")
    if differs:
        print("Re-check these repo conclusions before publishing:")
        for name, _, detail in differs:
            print(f"  - {name}")


if __name__ == "__main__":
    main()
