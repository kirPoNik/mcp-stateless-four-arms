# mcp-stateless-four-arms

A local test bench for the MCP `2026-07-28` revision, built to answer one
question: the revision makes agent traffic cheap to operate, so what did that
cheapness cost somewhere else?

Four configurations of the same four-step deployment workflow:

| Arm | Transport | Where the handle lives | What it isolates |
|---|---|---|---|
| 1 | `2025-11-25` sessioned | in the session, invisible to the model | the baseline you are migrating from |
| 2 | `2026-07-28` stateless | client holds it, injects it | the infra win **without** the reasoning cost |
| 3 | `2026-07-28` stateless | the model threads it | the spec's recommended pattern |
| 4 | `2026-07-28` stateless | the model threads it, server hardened | what mitigation actually buys |

Arm 2 is the point. Statelessness and model-visible handles are usually treated
as one change. They are two, and you can take the first without the second.

## Quickstart

Python 3.11+. The deterministic experiments need **no dependencies at all** — no
SDK, no network, no API key, no cloud account.

```bash
git clone <your-fork> && cd mcp-stateless-four-arms
./run_all.sh                       # every deterministic experiment, ~40s
```

Or individually:

```bash
python3 -m experiments.exp1_routing_cost          # header vs body routing cost
python3 -m experiments.exp2_cache                 # ttlMs cache hit rate
python3 -m experiments.exp3_instance_independence # kill an instance mid-workflow
python3 -m experiments.exp4_header_trust          # can you bypass header policy?
python3 -m experiments.exp5_cachescope_leak       # does the cache leak across tenants?
python3 -m experiments.exp6_requeststate          # is requestState forgeable?
python3 -m experiments.exp7_metadata_integrity    # same trap, found in a real MCP server's own handle
```

Everything binds to `127.0.0.1` on ephemeral ports and shuts down when the
script exits.

## What each experiment shows

**exp1 — routing cost.** Time to routing decision, end-to-end latency, and bytes
the gateway must buffer, for header routing vs body parsing, across payload sizes
from 0 to 200 KB. Also demonstrates the Base64 sentinel trap: a gateway that
string-matches `Mcp-Name` silently skips policy on any name that needed encoding.

**exp2 — cache.** `tools/list` hit rate and origin load reduction at several
`ttlMs` values, and with 1, 4 and 16 clients sharing one gateway cache. `ttlMs=0`
is the pre-revision baseline, because that is what clients must assume when the
field is absent.

**exp3 — instance independence.** Kills an origin between step 2 and step 3 of a
four-step workflow, in all four arms. Arm 1 dies. Arms 2–4 continue. This is the
maintainers' central claim, tested in about thirty lines.

**exp4 — header trust.** A gateway rate-limits one expensive tool by `Mcp-Name`.
Three attacks: honest, lie in the header, and declare an older protocol version.
The third one wins against a gateway that does not pin the version.

**exp5 — cacheScope.** Two independent ways a shared cache leaks one caller's
filtered tool list to another: a server that mis-declares `public`, and a gateway
that ignores `private`.

**exp6 — requestState.** Replay, cross-request reuse, mutation, and outright
fabrication, against a spec-conformant base64-JSON blob and against an
HMAC-signed one.

**exp7 — metadata integrity.** The same attack matrix as exp6, but against an
application-invented two-call handle (`create` → `commit`, modeled on a real
production MCP server, names generalised) instead of a protocol-level
`requestState`. Shows the same trap exists wherever an app threads a blob
through a model across two tool calls, whether or not MRTR is involved — and
that in the real tool this is modelled on, the field at risk (an
approval-level flag) selects a change-approval workflow, not just a plan's
contents.

## The two optional layers

```bash
pip install -r requirements-optional.txt
```

**`sdk_checks/check_beta.py`** — runs the same questions against the real
`mcp==2.0.0b1` beta. The experiments use this repo's own implementation of the
wire rules, because the attacks need to send traffic a conforming client will not
produce. This script confirms the beta agrees. Anything it reports as `DIFFERS`
is a repo conclusion to re-check before you cite it.

**`reliability/harness.py`** — the only part that costs money. Handle-threading
error rates for arm 3 against arm 2 as a control, across five conditions. Start
with `--n 25 --conditions baseline,two_concurrent` before paying for the full
matrix. See [COST.md](COST.md). Two backends, pick whichever you have a key
for -- both run the identical condition/arm/classification logic, so results
are comparable across backends.

```bash
# Anthropic (default)
export ANTHROPIC_API_KEY=...
python3 -m reliability.harness --n 25 --conditions baseline,two_concurrent

# Gemini
export GEMINI_API_KEY=...
python3 -m reliability.harness --backend gemini --n 25 --conditions baseline,two_concurrent
```

## Layout

```
common/
  wire.py       header mirroring, validation, Base64 sentinel, cache freshness
  origin.py     MCP server: both protocol eras, four arms, 10 tools, MRTR
  gateway.py    L7 gateway: two routing variants, cache, rate limiter, affinity
  client.py     conforming client, plus raw_post for non-conforming traffic
experiments/    seven deterministic experiments, no dependencies
sdk_checks/     conformance probe against mcp==2.0.0b1
reliability/    the LLM arms
docs/           mermaid diagrams, sanitized article source notes
results/        captured output
```

## Caveats

The `2026-07-28` specification is a release candidate, locked May 21, 2026, final
July 28, 2026. The SDKs are betas and their public APIs may still change. Every
number here comes from a reference implementation of the spec text on loopback,
which means:

- Absolute latencies are loopback latencies. Ratios travel; milliseconds do not.
- `common/` is a reading of the spec, not a conformance-tested implementation.
  `sdk_checks/` exists to catch places where that reading is wrong.
- The gateway is Python `http.server`. It cannot stream a body while routing, so
  exp1 reports time-to-decision separately from end-to-end latency. A real
  streaming gateway would show a larger architectural gap and a similar
  end-to-end one.

## Licence

MIT. See [LICENSE](LICENSE).
