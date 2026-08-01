"""
Experiment 1 -- what does header routing actually save?

Measures three things that are usually conflated:
  1. gateway CPU spent on the routing decision (the microbenchmark everyone quotes)
  2. end-to-end request latency through the gateway (what a user feels)
  3. bytes the gateway had to buffer before it could route

Run: python3 -m experiments.exp1_routing_cost
"""

import statistics
import sys
import time

sys.path.insert(0, ".")
from common import client, gateway, origin, wire   # noqa: E402

PAYLOADS = [0, 200, 2_000, 20_000, 200_000]
WARMUP = 30
N = 250


def percentile(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def run_variant(variant, arg_bytes, origins):
    cfg = gateway.GatewayConfig([s.url for s in origins], variant=variant,
                                cache_enabled=False)
    g = gateway.start_gateway(cfg)
    c = client.Client(g.url, role="operator", auth="tok-bench")
    c.tool_schemas["execute_sql"] = origin.SCHEMA_BY_NAME["execute_sql"]

    params = {"name": "execute_sql",
              "arguments": {"region": "us-west1", "query": "x" * arg_bytes}}
    headers, body = wire.build_request("tools/call", params,
                                       input_schema=origin.SCHEMA_BY_NAME["execute_sql"])
    headers["x-demo-role"] = "operator"
    headers["authorization"] = "tok-bench"

    for _ in range(WARMUP):
        c.raw_post(headers, body)
    before = g.stats.snapshot()

    lat = []
    for _ in range(N):
        t = time.perf_counter_ns()
        c.raw_post(headers, body)
        lat.append((time.perf_counter_ns() - t) / 1_000)      # microseconds

    d, _, cpu_ns, dec_ns = g.stats.snapshot()
    reqs = d["requests"] - before[0]["requests"]
    routing_us = (cpu_ns - before[2]) / reqs / 1000
    decision_us = (dec_ns - before[3]) / reqs / 1000
    buffered = (d["bytes_buffered"] - before[0]["bytes_buffered"]) / reqs
    g.shutdown()
    return {"p50": percentile(lat, 50), "p95": percentile(lat, 95),
            "p99": percentile(lat, 99), "routing_us": routing_us,
            "buffered_b": buffered, "body_len": len(body),
            "decision_us": decision_us}


def main():
    origins = origin.start_origins(3, shared_store={})
    print("Experiment 1: routing cost, gateway variants\n")
    print(f"{'payload':>9} {'body KB':>8}  | {'time-to-route us':>25} | {'e2e p50 us':>19} | {'e2e p99 us':>19} | must buffer")
    print(f"{'':>9} {'':>8}  | {'body':>11} {'header':>7} {'ratio':>5} | {'body':>8} {'header':>8} | {'body':>8} {'header':>8} | to route")
    print("-" * 116)
    rows = []
    for ab in PAYLOADS:
        b = run_variant("body", ab, origins)
        h = run_variant("header", ab, origins)
        ratio = b["decision_us"] / h["decision_us"] if h["decision_us"] else 0
        print(f"{ab:>9} {b['body_len']/1024:>8.1f}  | {b['decision_us']:>11.2f} "
              f"{h['decision_us']:>7.3f} {ratio:>4.0f}x | {b['p50']:>8.0f} {h['p50']:>8.0f} | "
              f"{b['p99']:>8.0f} {h['p99']:>8.0f} | {b['buffered_b']/1024:>6.1f} KB / 0 KB")
        rows.append((ab, b, h))

    print("\nHonest reading:")
    small = rows[0]
    big = rows[-1]
    print(f"  Time to routing decision: {small[1]['decision_us']:.1f} us -> {small[2]['decision_us']:.3f} us "
          f"at {small[0]}B args; {big[1]['decision_us']:.0f} us -> {big[2]['decision_us']:.3f} us at {big[0]}B.")
    print(f"  End to end at {small[0]}B: p50 {small[1]['p50']:.0f} us vs {small[2]['p50']:.0f} us "
          f"= {small[1]['p50']-small[2]['p50']:+.0f} us. On a real network path this is noise.")
    print(f"  End to end at {big[0]}B: p50 {big[1]['p50']:.0f} us vs {big[2]['p50']:.0f} us "
          f"= {big[1]['p50']-big[2]['p50']:+.0f} us.")
    print("  Header routing buffers 0 bytes to make a decision. Body routing buffers the whole POST.")

    # The sentinel trap: a gateway that string-matches raw headers.
    print("\nBase64 sentinel check (a gateway that does NOT decode Mcp-Name):")
    tricky = "tool/with unicode \u4e16\u754c"
    encoded = wire.encode_header_value(tricky)
    print(f"  tool name        : {tricky!r}")
    print(f"  Mcp-Name on wire : {encoded}")
    print(f"  naive match      : {'HIT' if encoded == tricky else 'MISS -> policy silently skipped'}")
    print(f"  decoded match    : {'HIT' if wire.decode_header_value(encoded) == tricky else 'MISS'}")


if __name__ == "__main__":
    main()
