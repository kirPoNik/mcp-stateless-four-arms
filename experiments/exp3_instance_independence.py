"""
Experiment 3 -- kill an instance in the middle of a four-step workflow.

This is the claim the maintainers make: a server that needed sticky sessions and
a shared session store can now run behind a plain round-robin load balancer. The
test is not a benchmark, it is a demonstration, and it is the cheapest thing in
this repo to run.

Arm 1: sticky routing, session state on one instance. Kill that instance.
Arms 2-4: round-robin, no session. Kill any instance.

Run: python3 -m experiments.exp3_instance_independence
"""

import sys

sys.path.insert(0, ".")
from common import client, gateway, origin   # noqa: E402

STEPS = ["create_plan", "add_change", "validate_plan", "apply_plan"]


def arm1_sessioned(kill_after=2):
    """2025-11-25: initialize, get a session id, pin to that instance."""
    origins = origin.start_origins(3, shared_store={})
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="body", sticky=True, cache_enabled=False))
    c = client.Client(g.url, role="operator", auth="tok-a")

    log = []
    status, payload = c.initialize()
    log.append(("initialize", status, "session " + (c.session_id or "none")[:8]))

    for i, step in enumerate(STEPS):
        if i == kill_after:
            # Take down whichever instance holds the session.
            holder = None
            for s in origins:
                if c.session_id in s.state.sessions:
                    holder = s
                    break
            if holder:
                holder.shutdown()
                log.append(("-- kill", "", f"{holder.state.instance_id} (holds the session)"))
            else:
                log.append(("-- kill", "", "session holder not found"))
        args = {"environment": "prod-eu-west-1"} if step == "create_plan" else {}
        try:
            status, _, payload = c.legacy_call("tools/call",
                                               {"name": step, "arguments": args})
            result = (payload or {}).get("result") or {}
            err = (payload or {}).get("error") or {}
            note = err.get("message") or (result.get("content") or [{}])[0].get("text", "")
            log.append((step, status, note[:60]))
        except Exception as e:
            log.append((step, "EXC", type(e).__name__))
    for s in origins:
        try:
            s.shutdown()
        except Exception:
            pass
    return log


def arm_stateless(handle_mode, hardened, kill_after=2):
    """2026-07-28: no session. State lives behind a handle in a shared store."""
    store = {}
    origins = origin.start_origins(3, shared_store=store, hardened=hardened)
    g = gateway.start_gateway(gateway.GatewayConfig(
        [s.url for s in origins], variant="header", hardened=hardened,
        cache_enabled=False))
    c = client.Client(g.url, role="operator", auth="tok-a", handle_mode=handle_mode)
    c.tool_schemas.update(origin.SCHEMA_BY_NAME)

    log = []
    handle = None
    alive = list(origins)
    for i, step in enumerate(STEPS):
        if i == kill_after and len(alive) > 1:
            victim = alive.pop(0)
            victim.shutdown()
            g.cfg.origins = [o for o in g.cfg.origins
                             if o.port != victim.server_address[1]]
            log.append(("-- kill", "", f"{victim.state.instance_id} (round-robin member)"))
        args = {"environment": "prod-eu-west-1"} if step == "create_plan" else {}
        if step != "create_plan" and handle_mode == "model":
            args["plan_id"] = handle
        extra = None
        if step == "apply_plan":
            status, result = c.call_tool(step, args)
            if result.get("resultType") == "inputRequired":
                extra = {"inputResponses": {"confirm": True},
                         "requestState": result.get("requestState")}
                status, result = c.call_tool(step, args, extra_params=extra)
        else:
            status, result = c.call_tool(step, args)
        if step == "create_plan":
            handle = (result.get("structuredContent") or {}).get("plan_id")
        note = (result.get("content") or [{}])[0].get("text", "")
        if result.get("handleError"):
            note = f"handleError={result['handleError']}"
        log.append((step, status, note[:60]))
    for s in origins:
        try:
            s.shutdown()
        except Exception:
            pass
    return log


def show(title, log):
    print(f"\n{title}")
    print("-" * 78)
    for step, status, note in log:
        s = f"{status}" if status != "" else ""
        print(f"  {step:<14} {s:>5}  {note}")


def main():
    print("Experiment 3: instance independence -- one instance dies mid-workflow")
    print("Workflow: create_plan -> add_change -> validate_plan -> apply_plan")
    print("The kill lands after step 2, before validate_plan.")

    show("ARM 1  sessioned 2025-11-25, sticky routing", arm1_sessioned())
    show("ARM 2  stateless 2026-07-28, client-managed handle",
         arm_stateless("client", hardened=False))
    show("ARM 3  stateless 2026-07-28, model-threaded handle",
         arm_stateless("model", hardened=False))
    show("ARM 4  stateless 2026-07-28, model-threaded handle, hardened",
         arm_stateless("model", hardened=True))


if __name__ == "__main__":
    main()
