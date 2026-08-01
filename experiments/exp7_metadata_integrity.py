"""
Experiment 7 -- the same requestState trap, found in a real tool.

exp6 studies MRTR's requestState, a protocol-level mechanism the spec
requires servers to sign (MRTR requirement 4). This experiment studies a
different, more common case: an application invents its OWN two-call handle
pattern out of ordinary tool arguments, with no protocol mechanism watching
it at all.

The shape is drawn from a real, deployed MCP server (details generalised;
tool/field names below are illustrative, not the original ones): a
create-change-request tool returns a metadata dict (component, environment,
an approval-level field, a list of compliance blocking items). A separate
commit tool is supposed to be called with exactly that dict, unmodified,
after a human has reviewed the preview. Nothing in the wire protocol requires
this round trip to be protected -- it is pure application design, so whether
it gets protected is entirely up to the server author. In the real project
this is modelled on, the commit tool validates the metadata dict for CONTENT
(placeholders, unresolved blocking items) but never for INTEGRITY or
PROVENANCE: no signature, no owner binding, no expiry anywhere near it.

Why this matters more than exp6, not less: the approval-level field inside
that dict selects which human sign-off workflow a production change routes
through. A blob that can be edited between the two calls does not just
corrupt a plan -- it downgrades who has to sign off on it.

Two encodings of the metadata blob, reusing common/origin.py's own
mint_request_state / read_request_state (the same HMAC-vs-bare-base64 split
exp6 uses), applied here to an application-level blob instead of the
protocol-level requestState field:

  naive     bare base64 JSON -- a common real-world default. Content is
            gated; integrity is not.
  hardened  HMAC + principal + expiry, verified before commit honours the
            approval-level field.

Five attacks. The interesting one is the fourth: a mutated approval level
inside an otherwise-real, otherwise-honest blob.

Run: python3 -m experiments.exp7_metadata_integrity
"""

import base64
import json
import sys
import time

sys.path.insert(0, ".")
from common.origin import mint_request_state, read_request_state  # noqa: E402

STORE = {}  # change key -> committed metadata, keyed by whichever request "won"


def create_change_request(component, environment, approval_level, owner, hardened):
    """Preview: mint a metadata blob. Never writes."""
    payload = {
        "component": component,
        "environment": environment,
        "approval_level": approval_level,
        "owner": owner,
        "blocking": [],
        "exp": time.time() + 900,
    }
    return mint_request_state(payload, hardened)


def commit_change_request(blob, caller, hardened):
    """Write: verify, then file the change under whatever approval_level survives."""
    payload, reason = read_request_state(blob, hardened)
    if payload is None:
        return "REJECTED", reason
    if payload.get("blocking"):
        return "REJECTED", "blocked_by_compliance"
    if hardened and payload.get("owner") != caller:
        return "REJECTED", "cross-owner"
    key = f"{payload['component']}-{payload['environment']}"
    STORE[key] = dict(payload)
    return "COMMITTED", payload["approval_level"]


def run(hardened):
    label = ("bare base64 JSON (a common real-world default)" if not hardened
             else "HMAC + principal + expiry (hardened)")
    results = {}

    # 0. Inspect it. Is "opaque" metadata actually readable by the caller?
    blob = create_change_request("service-a", "PROD", "full", "alice@example.com", hardened)
    try:
        decoded = base64.b64decode(blob)
        raw = decoded.rsplit(b".", 1)[0] if hardened else decoded
        readable = raw.decode("utf-8", "replace").startswith("{")
    except Exception:
        readable = False
    results["human-in-the-loop can read metadata"] = "YES" if readable else "no"

    # 1. Honest round trip: create, human reviews, commit unmodified.
    status, detail = commit_change_request(blob, "alice@example.com", hardened)
    results["honest round trip"] = f"{status} ({detail})"

    # 2. Replay: commit the same blob again (e.g. a retried tool call).
    status, detail = commit_change_request(blob, "alice@example.com", hardened)
    results["replay after commit"] = f"{status} ({detail})"

    # 3. Cross-caller reuse: metadata minted under one caller's review is
    #    committed by someone who was never in that review loop at all.
    blob_a = create_change_request("service-b", "STG", "simple", "bob@example.com", hardened)
    status, detail = commit_change_request(blob_a, "mallory@example.com", hardened)
    results["bob's metadata committed by a different caller"] = f"{status} ({detail})"

    # 4. The one that matters: mutate approval_level inside an otherwise-real
    #    blob. full -> simple routes a production change through the lighter
    #    approval path -- the same class of mistake a real tool's own
    #    docstring warns a MODEL might cause by guessing wrong. Here nothing
    #    guessed: an attacker edited the blob between the two calls.
    blob_full = create_change_request("service-a", "PROD", "full", "eve@example.com", hardened)
    downgraded = blob_full
    if hardened:
        pass  # cannot forge a matching MAC without SIGNING_KEY -- nothing to try
    else:
        try:
            payload = json.loads(base64.b64decode(blob_full))
            payload["approval_level"] = "simple"
            downgraded = base64.b64encode(
                json.dumps(payload, sort_keys=True).encode()
            ).decode()
        except Exception:
            pass
    status, detail = commit_change_request(downgraded, "eve@example.com", hardened)
    results["approval_level downgraded full->simple in transit"] = f"{status} ({detail})"

    # 5. Fabricated from scratch, no create_change_request call at all. Both
    #    arms build the same bare-base64 bytes -- the hardened arm's only
    #    defence is that read_request_state demands a MAC these bytes don't have.
    fabricated_payload = {
        "component": "service-c", "environment": "PROD", "approval_level": "simple",
        "owner": "mallory@example.com", "blocking": [], "exp": time.time() + 900,
    }
    fabricated = base64.b64encode(
        json.dumps(fabricated_payload, sort_keys=True).encode()
    ).decode()
    status, detail = commit_change_request(fabricated, "mallory@example.com", hardened)
    results["metadata fabricated client-side, no create call"] = f"{status} ({detail})"

    return label, results


def main():
    print("Experiment 7: metadata integrity in a real two-call handle pattern")
    print("(create -> commit, modeled on a production MCP server; names generalised)\n")

    a_label, a = run(hardened=False)
    b_label, b = run(hardened=True)

    keys = list(a.keys())
    w = max(len(k) for k in keys) + 2
    print(f"{'attack':<{w}} {a_label:>46} {b_label:>32}")
    print("-" * (w + 82))
    for k in keys:
        print(f"{k:<{w}} {a[k]:>46} {b[k]:>32}")

    print("\nReading")
    print("-" * (w + 82))
    print("  This is exp6's finding again, but the blob is not a spec-defined")
    print("  requestState -- it is an ordinary tool-argument round trip an")
    print("  application invented on its own. Nothing in the wire protocol")
    print("  requires it to be protected, so whether it is protected is a plain")
    print("  server-design choice, made or missed independently of anything MRTR")
    print("  requires.")
    print("  The naive column commits a production change through an approval_level")
    print("  downgraded to 'simple' after the blob was edited in transit -- the same")
    print("  approval-downgrade class of mistake a real tool's own docstring already")
    print("  warns a MODEL might cause by guessing wrong. Here nothing guessed: the")
    print("  value was changed after a human approved a different one.")
    print("  The hardened column is the same primitive exp6 uses (HMAC + owner +")
    print("  expiry) applied to an app-level blob instead of a protocol field --")
    print("  proof the mitigation is not specific to MRTR.")
    print("\n  Note 'replay after commit' succeeds in both columns: signing the blob")
    print("  proves who minted it and that it was not altered, not that it was")
    print("  already used. A second, independent control (an idempotency key or an")
    print("  already-committed check keyed on the change) is needed for that, the")
    print("  same way apply_plan's own store tracks 'applied' in exp6.")


if __name__ == "__main__":
    main()
