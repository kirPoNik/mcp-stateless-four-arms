"""
Experiment 2 -- what does the ttlMs cache actually buy?

Under 2025-11-25 a shared gateway could not cache tools/list at all: list results
could vary per connection, and the server had no way to say how long a result
stayed fresh. Under 2026-07-28 the server MUST send ttlMs and cacheScope, so a
shared cache becomes legal.

Workload: a realistic agent mix. Each "turn" the client checks the tool list,
then makes some tool calls. That is the shape that makes list caching matter.

Run: python3 -m experiments.exp2_cache
"""

import sys
import time

sys.path.insert(0, ".")
from common import client, gateway, origin   # noqa: E402

TURNS = 60
CALLS_PER_TURN = 5
TURN_GAP_MS = 25


def scenario(ttl_ms, cache_enabled, label, n_clients=1):
    origins = origin.start_origins(3, shared_store={}, ttl_ms=ttl_ms,
                                   cache_scope_override="public")
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="header", cache_enabled=cache_enabled))

    clients = [client.Client(g.url, role="viewer", auth=f"tok-{i}")
               for i in range(n_clients)]
    for c in clients:
        c.tool_schemas["search_logs"] = origin.SCHEMA_BY_NAME["search_logs"]

    for turn in range(TURNS):
        for c in clients:
            c.call("tools/list")
            for _ in range(CALLS_PER_TURN):
                c.call("tools/call", {"name": "search_logs",
                                      "arguments": {"query": "error", "limit": 10}})
        time.sleep(TURN_GAP_MS / 1000)

    d, _, _, _ = g.stats.snapshot()
    origin_lists = sum(s.state.counters["tools_list"] for s in origins)
    total_lists = TURNS * n_clients
    hits = d["cache_hits"]
    g.shutdown()
    for s in origins:
        s.shutdown()
    return {"label": label, "ttl_ms": ttl_ms, "client_lists": total_lists,
            "origin_lists": origin_lists, "hits": hits,
            "hit_rate": hits / total_lists if total_lists else 0,
            "reduction": 1 - (origin_lists / total_lists) if total_lists else 0}


def main():
    print("Experiment 2: tools/list cache at the gateway\n")
    print(f"Workload: {TURNS} turns, 1 tools/list + {CALLS_PER_TURN} tools/call per turn, "
          f"{TURN_GAP_MS} ms between turns")
    print(f"Wall-clock span of the run: ~{TURNS*TURN_GAP_MS/1000:.1f} s\n")

    rows = []
    rows.append(scenario(0, True, "no cache (2025-11-25 equivalent)"))
    for ttl in (100, 500, 2_000, 300_000):
        rows.append(scenario(ttl, True, f"ttlMs={ttl}"))

    print(f"{'scenario':<36} {'client lists':>13} {'origin lists':>13} {'hit rate':>9} {'origin cut':>11}")
    print("-" * 86)
    for r in rows:
        print(f"{r['label']:<36} {r['client_lists']:>13} {r['origin_lists']:>13} "
              f"{r['hit_rate']*100:>8.1f}% {r['reduction']*100:>10.1f}%")

    print("\nMulti-client sharing (the part a per-client cache cannot do):")
    print(f"{'scenario':<36} {'client lists':>13} {'origin lists':>13} {'hit rate':>9} {'origin cut':>11}")
    print("-" * 86)
    for n in (1, 4, 16):
        r = scenario(300_000, True, f"ttlMs=300000, {n} clients", n_clients=n)
        print(f"{r['label']:<36} {r['client_lists']:>13} {r['origin_lists']:>13} "
              f"{r['hit_rate']*100:>8.1f}% {r['reduction']*100:>10.1f}%")

    print("\nNote: ttlMs=0 means immediately stale, which is also what clients MUST")
    print("assume when the field is absent. That is the pre-2026-07-28 behaviour.")


if __name__ == "__main__":
    main()
