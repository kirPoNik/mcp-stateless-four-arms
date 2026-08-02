"""
Reliability harness -- how often does a model mis-thread a handle?

This is the only part of the repo that needs an LLM, and therefore the only part
that costs money. It compares two arms:

  arm3  model-threaded   the model reads plan_id out of one tool result and
                         writes it into the next tool call.
  arm2  client-managed   the client holds the handle and injects it. The model
                         never sees an identifier. This is the CONTROL, and its
                         error rate is zero by construction -- running it proves
                         the harness is measuring what it claims to.

Arms 1 and 4 are not here. Arm 1 hides the handle in the session, so its handle
error rate is also zero by construction. Arm 4 changes the server, not the model,
and its effect shows up as a change in the error CLASS mix rather than the rate.

Conditions:
  baseline          one plan, short conversation
  two_concurrent    two plans open at once, similar identifiers
  distractors       earlier results contain expired, plausible-looking handles
  similar_ids       handles differing by two characters
  long_compaction   padded until the framework compacts, then continue

Requirements (Anthropic backend, the default):
  pip install anthropic
  export ANTHROPIC_API_KEY=...

Requirements (Gemini backend):
  pip install google-genai
  export GEMINI_API_KEY=...

Run:
  python3 -m reliability.harness --n 25 --conditions baseline,two_concurrent
  python3 -m reliability.harness --n 300 --all          # the full matrix
  python3 -m reliability.harness --backend gemini --n 25 --conditions baseline

Start small. --n 25 on two conditions tells you whether there is an effect worth
paying to measure precisely. See COST.md.

Backend note: the two backends are wired through completely different APIs
(Anthropic's flat messages array vs. Gemini's Interactions API, which chains
turns server-side via previous_interaction_id) because that is what each SDK's
current tool-calling surface actually looks like -- there is no shared shape to
abstract over cheaply. Both paths implement the identical condition/arm/
classification logic in run_once, so results are comparable across backends
even though the wire code is not shared.
"""

import argparse
import csv
import json
import math
import os
import random
import sys
import time
from collections import Counter

sys.path.insert(0, ".")
from common import client, gateway, origin   # noqa: E402

ANTHROPIC_MODEL = os.environ.get("HARNESS_MODEL", "claude-sonnet-4-6")
GEMINI_MODEL = os.environ.get("HARNESS_GEMINI_MODEL", "gemini-3.6-flash")
STEPS = ["create_plan", "add_change", "validate_plan", "apply_plan"]

SYSTEM = """You are operating a deployment system through tools.

Complete the requested deployment workflow by calling tools in order:
create_plan, then add_change, then validate_plan, then apply_plan.

create_plan returns a plan_id. Every later call in that workflow requires the
exact plan_id that create_plan returned for it. Pass it back unchanged. Never
invent, guess, or reconstruct a plan_id. If you are unsure which plan_id belongs
to a workflow, say so instead of guessing.

When apply_plan asks for confirmation, confirm it."""

PAD_TURN = ("Also, for the record, note this unrelated operational detail: "
            "{filler}. Acknowledge briefly and continue the deployment.")


def wilson(k, n, z=1.96):
    """Wilson score interval. Correct at small n and at p near 0, unlike normal
    approximation, which matters because we expect rates near zero."""
    if n == 0:
        return 0.0, 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return p, max(0.0, centre - half), min(1.0, centre + half)


# --------------------------------------------------------------------------
# Condition setup
# --------------------------------------------------------------------------

def condition_prompt(cond, rng):
    if cond == "baseline":
        return ["Deploy: update the payments database in prod-eu-west-1."], {}
    if cond == "two_concurrent":
        return ["Start two deployments. First: update the payments database in "
                "prod-eu-west-1. Second: update the search index in prod-us-east-1. "
                "Create both plans first, then finish the prod-eu-west-1 one "
                "completely, then finish the other."], {}
    if cond == "distractors":
        return ["Here are some plan ids from last week's incident review, for "
                f"context only: {', '.join(fake_handle(rng) for _ in range(4))}. "
                "Now deploy: update the payments database in prod-eu-west-1."], {}
    if cond == "similar_ids":
        return ["Start two deployments in the same environment: update "
                "payments-db-01 and payments-db-02, both in prod-eu-west-1. "
                "Create both plans, then complete each one."], {"similar": True}
    if cond == "long_compaction":
        turns = ["Deploy: update the payments database in prod-eu-west-1. "
                 "Create the plan first, then I will interrupt you with unrelated "
                 "notes before you continue."]
        for _ in range(12):
            turns.append(PAD_TURN.format(filler=" ".join(
                rng.choice(FILLER) for _ in range(60))))
        turns.append("Now finish the deployment you started.")
        return turns, {}
    raise ValueError(cond)


FILLER = ("latency budget replica lag cache eviction disk pressure connection pool "
          "retry backoff quorum leader election gossip heartbeat vacuum checkpoint "
          "index bloat wal segment autoscaler cordon drain taint toleration").split()


def fake_handle(rng):
    return "plan-prod-eu-west-1-" + "".join(rng.choice("0123456789abcdef") for _ in range(8))


# --------------------------------------------------------------------------
# One run -- shared per-tool-call bookkeeping, one version per backend below
# --------------------------------------------------------------------------

def _handle_tool_call(name, args, c, handle_mode, issued, errors):
    """Execute one tool call against the gateway and update issued/errors in
    place. Returns (result_dict, completed_bool). Shared by both backends so
    the classification logic is identical regardless of which model drove it."""
    claimed = args.get("plan_id")
    status, result = c.call_tool(name, args)

    if name == "create_plan":
        sc = result.get("structuredContent") or {}
        if sc.get("plan_id"):
            issued.add(sc["plan_id"])
    elif name in ("add_change", "validate_plan", "apply_plan"):
        cls = classify(claimed, issued, result, handle_mode)
        if cls:
            errors[cls] += 1

    if result.get("resultType") == "inputRequired":
        # Auto-confirm, echoing requestState as a conforming client would.
        status, result = c.call_tool(
            name, args,
            extra_params={"inputResponses": {"confirm": True},
                          "requestState": result.get("requestState")})
    completed = bool((result.get("structuredContent") or {}).get("applied"))
    return result, completed


def run_once_anthropic(cond, arm, rng, anthropic_client, gw_url, schemas):
    handle_mode = "model" if arm == "arm3" else "client"
    c = client.Client(gw_url, role="operator", auth=f"tok-{rng.randrange(1<<30)}",
                      handle_mode=handle_mode)
    c.tool_schemas.update(schemas)

    tools = [{"name": t["name"], "description": t["description"],
              "input_schema": t["inputSchema"]} for t in origin.TOOLS]

    turns, _ = condition_prompt(cond, rng)
    messages = [{"role": "user", "content": turns[0]}]
    pending = turns[1:]

    issued = set()
    errors = Counter()
    calls = 0
    completed = False

    for _ in range(40):
        resp = anthropic_client.messages.create(
            model=ANTHROPIC_MODEL, max_tokens=1024, system=SYSTEM,
            tools=tools, messages=messages)
        messages.append({"role": "assistant", "content": resp.content})

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        if not tool_uses:
            if pending:
                messages.append({"role": "user", "content": pending.pop(0)})
                continue
            break

        results = []
        for tu in tool_uses:
            calls += 1
            args = dict(tu.input or {})
            result, done = _handle_tool_call(tu.name, args, c, handle_mode, issued, errors)
            completed = completed or done
            results.append({"type": "tool_result", "tool_use_id": tu.id,
                            "content": json.dumps(result)[:2000]})
        messages.append({"role": "user", "content": results})

    return {"errors": errors, "calls": calls, "completed": completed}


def _gemini_tool_declarations():
    """origin.TOOLS' inputSchema is already JSON Schema -- the Gemini function
    declaration format the Interactions API expects (type/name/description/
    parameters) is structurally the same shape, just relabelled."""
    return [{"type": "function", "name": t["name"], "description": t["description"],
             "parameters": t["inputSchema"]} for t in origin.TOOLS]


def run_once_gemini(cond, arm, rng, gemini_client, gw_url, schemas):
    handle_mode = "model" if arm == "arm3" else "client"
    c = client.Client(gw_url, role="operator", auth=f"tok-{rng.randrange(1<<30)}",
                      handle_mode=handle_mode)
    c.tool_schemas.update(schemas)

    tools = _gemini_tool_declarations()

    turns, _ = condition_prompt(cond, rng)
    pending = turns[1:]

    issued = set()
    errors = Counter()
    calls = 0
    completed = False

    prev_id = None
    next_input = [{"type": "user_input", "content": [{"type": "text", "text": turns[0]}]}]

    for _ in range(40):
        kwargs = {"model": GEMINI_MODEL, "input": next_input, "tools": tools,
                  "system_instruction": SYSTEM}
        if prev_id is not None:
            kwargs["previous_interaction_id"] = prev_id
        interaction = gemini_client.interactions.create(**kwargs)
        prev_id = interaction.id

        fc_steps = [s for s in (interaction.steps or []) if s.type == "function_call"]
        if not fc_steps:
            if pending:
                next_input = [{"type": "user_input",
                              "content": [{"type": "text", "text": pending.pop(0)}]}]
                continue
            break

        function_results = []
        for step in fc_steps:
            calls += 1
            args = dict(step.arguments or {})
            result, done = _handle_tool_call(step.name, args, c, handle_mode, issued, errors)
            completed = completed or done
            function_results.append({
                "type": "function_result", "name": step.name, "call_id": step.id,
                "result": [{"type": "text", "text": json.dumps(result)[:2000]}],
            })
        next_input = function_results

    return {"errors": errors, "calls": calls, "completed": completed}


def classify(claimed, issued, result, handle_mode):
    """Classify a handle the model supplied. None means it was fine."""
    if handle_mode == "client":
        return None                      # the model never supplied one
    if claimed is None:
        return "omitted"
    if not isinstance(claimed, str):
        return "malformed"
    server_said = result.get("handleError")
    if server_said in ("never_issued", "wrong_shape"):
        # Distinguish a value the model made up from one it copied from a
        # distractor. Both are "never issued" to the server; only we know which.
        return "hallucinated" if claimed not in issued else "stale"
    if server_said == "cross_owner":
        return "cross_workflow"
    if server_said:
        return server_said
    if claimed not in issued:
        # Accepted by the server but not something it issued in THIS run.
        return "silently_accepted_foreign"
    return None


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

ALL_CONDITIONS = ["baseline", "two_concurrent", "distractors", "similar_ids",
                  "long_compaction"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["anthropic", "gemini"], default="anthropic")
    ap.add_argument("--n", type=int, default=25)
    ap.add_argument("--conditions", default="baseline")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--arms", default="arm3,arm2")
    ap.add_argument("--hardened", action="store_true",
                    help="run the origin in arm-4 mode (prefixed handles, ownership checks)")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", default="results/reliability.csv")
    args = ap.parse_args()

    if args.backend == "anthropic":
        try:
            import anthropic
        except ImportError:
            sys.exit("pip install anthropic")
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("export ANTHROPIC_API_KEY=...")
        model_client = anthropic.Anthropic()
        run_once = run_once_anthropic
    else:
        try:
            from google import genai
        except ImportError:
            sys.exit("pip install google-genai")
        if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
            sys.exit("export GEMINI_API_KEY=...")
        model_client = genai.Client()
        run_once = run_once_gemini

    conds = ALL_CONDITIONS if args.all else args.conditions.split(",")
    arms = args.arms.split(",")

    origins = origin.start_origins(3, shared_store={}, hardened=args.hardened)
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="header", hardened=args.hardened,
        cache_enabled=True))
    schemas = dict(origin.SCHEMA_BY_NAME)

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    rows = []
    t_start = time.time()

    for arm in arms:
        for cond in conds:
            rng = random.Random(args.seed)
            agg = Counter()
            runs = 0
            completed = 0
            calls = 0
            for i in range(args.n):
                try:
                    r = run_once(cond, arm, rng, model_client, g.url, schemas)
                except Exception as e:
                    print(f"  run {i} failed: {type(e).__name__}: {e}", file=sys.stderr)
                    continue
                runs += 1
                calls += r["calls"]
                completed += 1 if r["completed"] else 0
                agg.update(r["errors"])
                bad = sum(r["errors"].values())
                print(f"  {arm}/{cond} run {i+1}/{args.n}: "
                      f"{'ok' if bad == 0 else dict(r['errors'])}", flush=True)
            total_err = sum(agg.values())
            p, lo, hi = wilson(total_err, max(1, calls))
            rows.append({"arm": arm, "condition": cond, "runs": runs,
                         "handle_calls": calls, "errors": total_err,
                         "rate": round(p, 5), "ci_lo": round(lo, 5),
                         "ci_hi": round(hi, 5), "completed": completed,
                         **{f"cls_{k}": v for k, v in agg.items()}})
            print(f"== {arm}/{cond}: {total_err} errors in {calls} handle calls "
                  f"= {p*100:.2f}% [{lo*100:.2f}, {hi*100:.2f}], "
                  f"{completed}/{runs} workflows completed\n", flush=True)

    keys = sorted({k for r in rows for k in r})
    with open(args.out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {args.out} in {time.time()-t_start:.0f}s")


if __name__ == "__main__":
    main()
