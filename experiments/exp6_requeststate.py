"""
Experiment 6 -- is requestState safe to echo through an untrusted client?

MRTR moves mid-call state into the payload. The server returns an
InputRequiredResult carrying an opaque requestState; the client echoes it back
with the answers.

CORRECTION (2026-07-25). An earlier version of this experiment claimed that an
unprotected requestState was spec-conformant. That is wrong, and the error is
worth keeping visible because it is easy to make.

The MRTR page lists, in order:

  Requirement 3: requestState is opaque, and servers are free to encode it "in
                 any format (e.g. base64-encoded JSON, encrypted JWT, serialized
                 binary)".
  Requirement 4: servers MUST treat requestState as attacker-controlled input. If
                 it influences authorization, resource access, or business logic,
                 servers MUST protect its integrity (HMAC or AEAD) and MUST
                 reject state that fails verification. Integrity protection MAY
                 be omitted only when tampering can cause nothing worse than
                 request failure.
  Requirement 5: to prevent replay, servers SHOULD bind the authenticated
                 principal, a short expiry, and an identifier for the originating
                 request, and verify each on receipt.

Read 3 alone and base64 JSON looks blessed. Read 4 and it is a MUST violation for
anything that gates a destructive action. So the two columns below are not
"conformant vs hardened". They are "violates requirement 4" vs "satisfies 4 and 5".

The finding is not that the spec is permissive. It is that the permissive
sentence comes first, and the constraint that matters arrives one paragraph later.

Four attacks against both encodings.

Run: python3 -m experiments.exp6_requeststate
"""

import base64
import json
import sys
import time

sys.path.insert(0, ".")
from common import client, gateway, origin   # noqa: E402


def setup(hardened):
    store = {}
    origins = origin.start_origins(2, shared_store=store, hardened=hardened)
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="header", hardened=hardened,
        cache_enabled=False))
    return origins, g, store


def make_plan(c, env="prod-eu-west-1"):
    _, r = c.call_tool("create_plan", {"environment": env})
    h = (r.get("structuredContent") or {})["plan_id"]
    c.call_tool("add_change", {"plan_id": h, "resource": "db", "action": "destroy"})
    c.call_tool("validate_plan", {"plan_id": h})
    return h


def get_state(c, handle):
    _, r = c.call_tool("apply_plan", {"plan_id": handle})
    return r.get("requestState")


def apply_with(c, handle, state, confirm=True):
    _, r = c.call_tool("apply_plan", {"plan_id": handle},
                       extra_params={"inputResponses": {"confirm": confirm},
                                     "requestState": state})
    sc = r.get("structuredContent") or {}
    if sc.get("applied"):
        return "APPLIED"
    return r.get("stateError") or r.get("handleError") or "rejected"


def run(hardened):
    label = ("HMAC + principal + expiry (meets req 4-5)" if hardened
             else "bare base64 JSON (VIOLATES req 4)")
    origins, g, store = setup(hardened)
    c = client.Client(g.url, role="operator", auth="tok-alice", handle_mode="model")
    c.tool_schemas.update(origin.SCHEMA_BY_NAME)

    results = {}

    # 0. Inspect it. Can the client read the "opaque" blob?
    h1 = make_plan(c)
    s1 = get_state(c, h1)
    try:
        peek = base64.b64decode(s1).decode("utf-8", "replace")
        readable = peek.startswith("{")
    except Exception:
        readable = False
    results["client can read the contents"] = "YES" if readable else "no"

    # 1. Honest use.
    results["honest replay (same call)"] = apply_with(c, h1, s1)

    # 2. Replay the same state a second time, after the plan was applied.
    results["replay after success"] = apply_with(c, h1, s1)

    # 3. Cross-request reuse: state minted for plan A, echoed on plan B.
    h_a = make_plan(c, "staging")
    s_a = get_state(c, h_a)
    h_b = make_plan(c, "prod-us-east-1")
    get_state(c, h_b)
    results["state from plan A used on plan B"] = apply_with(c, h_b, s_a)

    # 4. Mutation: rewrite the plan_id inside the blob.
    h_c = make_plan(c, "staging")
    s_c = get_state(c, h_c)
    h_target = make_plan(c, "prod-eu-west-1")
    get_state(c, h_target)
    forged = s_c
    try:
        payload = json.loads(base64.b64decode(s_c))
        payload["plan_id"] = h_target
        forged = base64.b64encode(json.dumps(payload, sort_keys=True).encode()).decode()
    except Exception:
        pass
    results["mutated blob repointed at another plan"] = apply_with(c, h_target, forged)

    # 5. Forged from scratch, no server round trip at all.
    h_d = make_plan(c, "prod-eu-west-1")
    fabricated = base64.b64encode(json.dumps(
        {"exp": time.time() + 600, "owner": "tok-alice", "plan_id": h_d,
         "step": "confirm"}, sort_keys=True).encode()).decode()
    results["blob fabricated client-side"] = apply_with(c, h_d, fabricated)

    for s in origins:
        s.shutdown()
    g.shutdown()
    return label, results


def main():
    print("Experiment 6: requestState integrity\n")
    a_label, a = run(hardened=False)
    b_label, b = run(hardened=True)

    keys = list(a.keys())
    w = max(len(k) for k in keys) + 2
    print(f"{'attack':<{w}} {a_label:>34} {b_label:>32}")
    print("-" * (w + 68))
    for k in keys:
        print(f"{k:<{w}} {a[k]:>34} {b[k]:>32}")

    print("\nReading")
    print("-" * (w + 68))
    print("  Left column: requestState is bare base64 JSON. The client can read it, edit")
    print("  it, and fabricate it from nothing. A destructive apply_plan runs on a plan")
    print("  the caller never confirmed, by repointing a blob at another handle. Since")
    print("  this requestState gates a destructive action, that is a violation of MRTR")
    print("  requirement 4, not a permitted shortcut.")
    print("  Right column: HMAC over the payload, plus the authenticated principal, an")
    print("  expiry, and the originating plan id -- the three things requirement 5 asks")
    print("  for. Mutation and fabrication both fail.")
    print("  'Opaque' constrains who should PARSE it. Requirement 4 is what makes it")
    print("  safe. Implementing the first and skipping the second is the trap.")
    print("\n  Note both columns leave the blob READABLE. Requirement 4 asks for integrity,")
    print("  not confidentiality. AEAD gives you both; a bare HMAC gives you integrity")
    print("  only. If the state contains anything sensitive, encrypt it too.")


if __name__ == "__main__":
    main()
