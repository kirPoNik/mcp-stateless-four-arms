"""
Experiment 5 -- does a shared gateway cache leak one caller's tool list to
another?

Two failure modes, and they are different:

  A. The SERVER lies about scope. It filters tools/list per role but marks the
     result cacheScope "public". The spec warns about exactly this: a public
     result from an authenticated endpoint may be shared across access tokens.
     The gateway is then behaving correctly and still leaks.

  B. The GATEWAY ignores scope. The server correctly says "private", and the
     gateway keys its cache by (method, name) only. The spec says caches MUST
     NOT be shared across authorization contexts.

Both are one-line mistakes. Neither needs a model, tokens, or luck to reproduce.

Run: python3 -m experiments.exp5_cachescope_leak
"""

import sys

sys.path.insert(0, ".")
from common import client, gateway, origin   # noqa: E402


def probe(server_hardened, gateway_hardened, scope_override=None):
    """Alice is an operator, Bob is a viewer. Bob must not see operator tools."""
    origins = origin.start_origins(2, shared_store={}, hardened=server_hardened,
                                   cache_scope_override=scope_override)
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="header", hardened=gateway_hardened,
        cache_enabled=True))

    alice = client.Client(g.url, role="operator", auth="tok-alice")
    bob = client.Client(g.url, role="viewer", auth="tok-bob")

    a = alice.list_tools()
    b = bob.list_tools()
    a_names = {t["name"] for t in a.get("tools", [])}
    b_names = {t["name"] for t in b.get("tools", [])}

    d, _, _, _ = g.stats.snapshot()
    leaked = sorted(b_names & origin.PRIVILEGED_TOOLS)

    for s in origins:
        s.shutdown()
    g.shutdown()
    return {"scope": a.get("cacheScope"), "alice": len(a_names), "bob": len(b_names),
            "leaked": leaked, "hits": d["cache_hits"],
            "flagged": d["leaked_from_cache"]}


def main():
    print("Experiment 5: cacheScope and a shared gateway cache\n")
    print(f"Privileged tools (operator only): {sorted(origin.PRIVILEGED_TOOLS)}")
    print("Alice = operator (sees 10 tools). Bob = viewer (should see 8).\n")

    cases = [
        ("server says public (naive server), naive gateway", False, False, None),
        ("server says private (hardened server), naive gateway", True, False, None),
        ("server says private (hardened server), hardened gateway", True, True, None),
        ("server forced to 'public', hardened gateway", True, True, "public"),
    ]

    print(f"{'case':<52} {'scope':>8} {'alice':>6} {'bob':>4} {'hit':>4}  leaked to Bob")
    print("-" * 104)
    for label, sh, gh, override in cases:
        r = probe(sh, gh, override)
        leak = ", ".join(r["leaked"]) if r["leaked"] else "-- none --"
        print(f"{label:<52} {str(r['scope']):>8} {r['alice']:>6} {r['bob']:>4} "
              f"{r['hits']:>4}  {leak}")

    print("\nReading")
    print("-" * 104)
    print("  Case 1: the server marked a role-filtered list 'public'. Bob's request hit")
    print("          Alice's cached entry and he received the operator tool set.")
    print("  Case 2: the server correctly said 'private', but a gateway keyed on")
    print("          (method, name) alone still served Alice's entry to Bob.")
    print("  Case 3: keying private entries by authorization context fixes it. Bob misses")
    print("          the cache and gets his own filtered list.")
    print("  Case 4: a correct gateway cannot save you from a server that mis-declares")
    print("          scope. 'public' means shareable, and the gateway believes it.")
    print("\n  Leaking the tool LIST is not the same as being able to CALL the tools:")
    print("  the origin still enforces the role check on tools/call. What leaks is the")
    print("  shape of another tenant's tool access, which is a disclosure issue on its own.")


if __name__ == "__main__":
    main()
