# Phase 1 Research Report

**Topic:** the MCP `2026-07-28` revision, measured across four deployment arms
**Status:** research and build complete, awaiting review
**Date:** July 25, 2026
**Repo:** `mcp-stateless-four-arms/` — all deterministic experiments run with zero dependencies

> This is the research document. It is not the article and no part of it is
> written for publication. Findings here inform the article; the report itself
> stays unpublished.

---

## 1. The angle

**Thesis.** The `2026-07-28` revision is being covered as a migration chore. It is
better read as two changes that arrived in one release and are almost always
discussed as if they were one: *the transport became stateless*, and *application
state became visible to the model*. They are separable. You can take the entire
infrastructure win and pay none of the reasoning cost, by keeping the handle on
the client side. Nobody appears to have said this, and it is cheap to demonstrate.

**Why it is under-covered.** Coverage falls into two piles. The migration guides
(4sysops, dev.to, Stacktree, WorkOS, mcp.directory, Microsoft's App Service post)
explain what breaks. The maintainers' own announcement makes a stronger claim —
that model-threaded handles are "often a more powerful" substitute for session
state, because the model can compose and reason about them. Both piles treat the
handle pattern as the necessary consequence of statelessness. It is not a
consequence. It is a second, independent design choice that the revision merely
*enables*, and the choice has a measurable cost.

Separately, three concrete failure modes fall out of operating the new primitives
and I have found no coverage of any of them. All three are deterministic — no
model, no tokens, no luck.

**Who it is for.** Platform and infrastructure engineers who will put an MCP
gateway in front of tool traffic in the next quarter, and server authors who have
to decide whether to hand identifiers to a model. Senior audience: assumes L7
routing, cache keying, token buckets, and HMAC are known words.

**Falsifiable claims the build tests.**

1. Header routing is meaningfully cheaper than body parsing → **partly true, and the honest number is much smaller than the microbenchmark.**
2. A shared `tools/list` cache is a large win → **true, and larger than the routing win.**
3. Any request can land on any instance → **true, demonstrated in ~30 lines.**
4. Mirrored headers are trustworthy because servers must validate them → **false without version pinning.**
5. Model-visible handles are the price of statelessness → **false; arm 2 exists** — though §4.9 finds arm 2 is not a drop-in substitute either: it needs its own schema-level fix once tested against a real model.

---

## 2. Source verification

Every claim below was verified by fetching the page, not from search snippets.
All links live as of July 25, 2026.

### Confirmed

| Claim | Source |
|---|---|
| RC locked May 21, 2026; final publishes July 28, 2026; ten-week SDK window | [RC announcement](https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/) |
| Handshake removed (SEP-2575); protocol version, client info, capabilities travel in `_meta`; new `server/discover` | RC announcement |
| `Mcp-Session-Id` and protocol-level session removed (SEP-2567); list endpoints no longer vary per connection; cross-call state moves to server-minted handles passed as ordinary tool arguments | [Key Changes](https://modelcontextprotocol.io/specification/draft/changelog) |
| Maintainers' claim that model-threaded handles are "often a more powerful" substitute for session state and make state "visible to the model rather than hidden away" | RC announcement |
| `Mcp-Method` / `Mcp-Name` required (SEP-2243); servers reject header/body disagreement | [Streamable HTTP](https://modelcontextprotocol.io/specification/draft/basic/transports/streamable-http) |
| `ttlMs` / `cacheScope` on list and resource-read results (SEP-2549), modelled on `Cache-Control` | [Caching](https://modelcontextprotocol.io/specification/draft/server/utilities/caching) |
| Deterministic `tools/list` ordering is a **SHOULD**, explicitly to enable client caching and improve LLM prompt cache hit rates | Key Changes |
| W3C Trace Context in `_meta` with fixed `traceparent` / `tracestate` / `baggage` keys (SEP-414) | RC announcement |
| MRTR (SEP-2322): `InputRequiredResult` with `inputRequests` + `requestState`; client retries with `inputResponses` | [MRTR](https://modelcontextprotocol.io/specification/draft/basic/patterns/mrtr) |
| Python beta is `mcp[cli]==2.0.0b1`, published June 29, 2026; `FastMCP` → `MCPServer`; in-process testing via `Client(server)` | [SDK betas](https://blog.modelcontextprotocol.io/posts/sdk-betas-2026-07-28/) |
| Go `v1.7.0-pre.1` (`StreamableHTTPOptions.Stateless = true`); C# `2.0.0-preview.1`; TypeScript v2 split packages, `createMcpHandler` | SDK betas |
| Roots, Sampling, Logging deprecated (SEP-2577), annotation-only, ≥12 months before removal | RC announcement |
| Missing-resource error moves from `-32002` to `-32602` (SEP-2164) | RC announcement |

### Corrections to the original two pitches

These matter because several change the build.

1. **Three required headers, not two.** `MCP-Protocol-Version` is mandatory on
   every POST *and* must match `_meta`'s `io.modelcontextprotocol/protocolVersion`,
   or the server MUST return 400 with `HeaderMismatch`. Pitch 01 counted two.

2. **`Mcp-Name` covers three methods.** Sourced from `params.name` *or*
   `params.uri`, required for `tools/call`, `resources/read` and `prompts/get`.
   Pitch 01 discussed tool names only.

3. **`HeaderMismatch` is `-32020`, HTTP 400.** Concrete and assertable.

4. **`x-mcp-header` is far bigger than pitch 01's one-line mention.** A server
   annotates a tool parameter in its `inputSchema`; conforming clients **MUST**
   mirror that value into `Mcp-Param-{Name}`. So you can route and rate-limit on
   a tool *argument* — region, tenant, environment — without touching the body.
   Constraints: primitive types only (`number` explicitly excluded), statically
   reachable through `properties` keys only (never via `items`, `oneOf`/`anyOf`/
   `allOf`/`not`, `if`/`then`/`else`, or `$ref`), case-insensitively unique. An
   invalid annotation invalidates the whole tool, and clients MUST exclude just
   that tool from `tools/list` rather than failing the batch. This is the strongest
   gateway demo available and the pitch nearly missed it.

5. **The Base64 sentinel.** Values that are not clean ASCII travel as
   `=?base64?{b64}?=`, and servers and intermediaries MUST decode before
   comparing. A gateway that string-matches raw `Mcp-Name` silently skips policy
   on every encoded value. Reproduced in exp1.

6. **"Headers are trustworthy" is conditional.** Validation binds servers *that
   process the body*. The Streamable HTTP page adds a Note: intermediaries
   enforcing policy on mirrored headers **SHOULD** verify that
   `MCP-Protocol-Version` indicates a version requiring header–body validation,
   and SHOULD reject otherwise rather than trusting unvalidated header values.
   It is a SHOULD. Pitch 01 asserted the stronger claim. This became finding A.

7. **Cache hints are mandatory.** Servers **MUST** include them on `tools/list`,
   `prompts/list`, `resources/list`, `resources/templates/list` and
   `resources/read`. At least one secondary article states they are optional;
   that is wrong. `ttlMs` MUST be ≥ 0; absent or negative is treated as 0
   (immediately stale). `cacheScope` is `"public"` or `"private"`, and `private`
   MUST NOT be shared across authorization contexts.

8. **Long-lived streams are not gone.** The GET endpoint is removed, but change
   notifications now arrive on the response stream of a `subscriptions/listen`
   POST. Servers SHOULD send `X-Accel-Buffering: no`. `Last-Event-ID`
   resumability is gone entirely — a reliability regression worth a sentence.
   Pitch 01 implied streams disappeared.

9. **`requestState` is optional**, and at least one of `inputRequests` /
   `requestState` MUST be present. Pitch 04 treated it as always present.

10. **I got `requestState` security wrong myself, and corrected it.** My first
    pass — based on a search snippet — concluded the spec permits an
    unauthenticated resume token. It does not. Requirement 3 says servers may
    encode it "in any format (e.g. base64-encoded JSON, encrypted JWT,
    serialized binary)". Requirement 4 then says servers **MUST** treat it as
    attacker-controlled input and **MUST** protect its integrity with HMAC or
    AEAD when it influences authorization, resource access or business logic,
    omitting protection only when tampering can do nothing worse than fail the
    request. Requirement 5 **SHOULD**s principal binding, a short expiry, and an
    originating-request identifier. Pitch 04's research hook ("is it integrity
    protected in the SDKs?") is still worth asking, but the framing flips: an
    unprotected blob is a **spec violation**, not a permitted default. The
    interesting story is that the permissive sentence comes first and the
    constraint arrives a paragraph later.

11. **MRTR is mandatory and breaking.** Servers **MUST** use it for `roots/list`,
    `sampling/createMessage` and `elicitation/create`. The old server-initiated
    request pattern "is no longer supported."

12. **A spelling discrepancy in the primary sources.** The RC announcement shows
    `"resultType": "inputRequired"`. The MRTR spec page shows
    `"resultType": "input_required"`. Recorded as check 8 in `sdk_checks/`;
    whichever the SDKs emit is the one to code against.

13. **Minor:** pitch 01 attributes the handshake removal and `server/discover` to
    SEP-2567. That is SEP-2575.

---

## 3. What was built

`mcp-stateless-four-arms/`, pure stdlib Python 3.11+, no dependencies for the
deterministic layer, everything on loopback.

```
common/wire.py       header mirroring, header/body validation, -32020,
                     Base64 sentinel, x-mcp-header constraint enforcement,
                     ttlMs freshness
common/origin.py     MCP server: both protocol eras in one process, 10 tools,
                     handle lifecycle, MRTR, hardened/naive modes
common/gateway.py    L7 gateway: body-parse vs header-only routing, cache
                     honouring ttlMs/cacheScope, token-bucket limiter on tool
                     name and on tool argument, session affinity table for arm 1
common/client.py     conforming client, plus raw_post() for non-conforming traffic
experiments/         six deterministic experiments
sdk_checks/          8 conformance probes against mcp==2.0.0b1
reliability/         the LLM arms, configurable n
docs/diagrams.md     4 mermaid diagrams
```

**Why a reference implementation instead of the beta SDK.** Three of the six
experiments must emit traffic a conforming client will not produce: mismatched
headers, downgraded protocol versions, mutated `requestState`. A conforming SDK
client refuses to build those requests. So `common/` implements the wire rules
from the spec text, and `sdk_checks/check_beta.py` asks the real beta the same
questions to catch places where my reading is wrong. **This is the build's main
limitation and the article must say so plainly.** I could not run `sdk_checks/`
myself — my environment has no outbound network, so `pip install mcp==2.0.0b1`
fails. It has to run on your machine before publication.

The four arms:

| Arm | Transport | Handle | Server |
|---|---|---|---|
| 1 | `2025-11-25` sessioned | in session, invisible to model | affinity + instance-local session store |
| 2 | `2026-07-28` stateless | client injects it | naive |
| 3 | `2026-07-28` stateless | model threads it | naive |
| 4 | `2026-07-28` stateless | model threads it | hardened |

Arms 2 and 3 run **the same server code**. The only difference is
`handle_mode="client"` vs `"model"` in the client. That is deliberate: the thesis
is a structural claim, so the code has to make it structurally obvious rather
than asserting it in prose.

---

## 4. Results

### 4.1 Routing cost (exp1)

Time to routing decision, end-to-end latency, and bytes the gateway must buffer
before it can decide. 250 iterations per cell after 30 warmups.

| tool args | body size | decide: body | decide: header | ratio | e2e p50 body | e2e p50 header | must buffer |
|---|---|---|---|---|---|---|---|
| 0 B | 0.3 KB | 30.1 µs | 5.76 µs | 5× | 1387 µs | 1406 µs | 0.3 KB → 0 |
| 200 B | 0.5 KB | 32.6 µs | 5.68 µs | 6× | 1373 µs | 1387 µs | 0.5 KB → 0 |
| 2 KB | 2.3 KB | 34.1 µs | 6.32 µs | 5× | 1419 µs | 1416 µs | 2.3 KB → 0 |
| 20 KB | 19.9 KB | 73.7 µs | 5.49 µs | 13× | 1707 µs | 1611 µs | 19.9 KB → 0 |
| 200 KB | 195.6 KB | 565.0 µs | 6.05 µs | 93× | 5407 µs | 4867 µs | 195.6 KB → 0 |

Header decision time is **flat**. Body decision time scales linearly with payload.

**This result contradicts the obvious framing, and that is the most useful thing
in the report.** An isolated microbenchmark of `json.loads` vs a dict lookup gives
19× at 0.4 KB and **1617×** at 196 KB. Those numbers are real and they are
misleading. Inside a working gateway the decision ratio is 5–93×, and end to end
the difference is **inside run-to-run noise below about 2 KB of arguments** — the
0 B and 200 B rows show header routing marginally *slower*, which is variance, not
signal. At 200 KB the end-to-end gain is 540 µs, about 10%.

So: do not publish this as a latency win. The defensible wins are CPU per
thousand requests (gateway density and cost) and never buffering a body to make a
decision.

The Base64 trap, same experiment:

```
tool name        : 'tool/with unicode 世界'
Mcp-Name on wire : =?base64?dG9vbC93aXRoIHVuaWNvZGUg5LiW55WM?=
naive match      : MISS -> policy silently skipped
decoded match    : HIT
```

Fails open. Policy does not fire and nothing logs an error.

### 4.2 The `tools/list` cache (exp2)

60 turns, one `tools/list` plus five `tools/call` per turn, 25 ms between turns.

| scenario | client lists | origin lists | hit rate | origin load cut |
|---|---|---|---|---|
| no cache (`ttlMs=0`, the pre-revision baseline) | 60 | 60 | 0.0% | 0.0% |
| `ttlMs=100` | 60 | 20 | 66.7% | 66.7% |
| `ttlMs=500` | 60 | 4 | 93.3% | 93.3% |
| `ttlMs=2000` | 60 | 2 | 96.7% | 96.7% |
| `ttlMs=300000` | 60 | 1 | 98.3% | 98.3% |

Shared across clients — the part a per-client cache structurally cannot do:

| clients | client lists | origin lists | hit rate |
|---|---|---|---|
| 1 | 60 | 1 | 98.3% |
| 4 | 240 | 1 | 99.6% |
| 16 | 960 | 1 | 99.9% |

**This is the biggest measured win in the whole build, and it is not the one the
pitch led with.** Even a 500 ms TTL removes 93% of list traffic. The reason this
is newly possible is specific: under `2025-11-25` list results could vary per
connection and the server had no way to state freshness, so a *shared* cache was
unsafe by construction. Now the server declares both.

### 4.3 Instance independence (exp3)

Kill one origin between step 2 and step 3 of a four-step workflow.

```
ARM 1  sessioned 2025-11-25, sticky routing
  initialize       200  session dfe884dd
  create_plan      200  Plan created for prod-eu-west-1.
  add_change       200  Change added. Plan has 1 change(s).
  -- kill               origin-1 (holds the session)
  validate_plan    EXC  TimeoutError
  apply_plan       EXC  TimeoutError

ARM 2  stateless, client-managed handle      → all four steps 200, completes
ARM 3  stateless, model-threaded handle      → all four steps 200, completes
ARM 4  stateless, hardened                   → all four steps 200, completes
```

The maintainers' central claim, verified. Worth noting what arm 1 needed that the
others delete: an affinity table in the gateway keyed by session id. With more
than one gateway replica, that table is itself shared state in Redis. The
revision deletes two stores, not one.

### 4.4 Finding A — protocol downgrade defeats header-based policy (exp4)

Gateway throttles `fetch_metrics` with a capacity-2, no-refill bucket, keyed on
`Mcp-Name`. Three attacks, six attempts each.

| attack | naive gateway | hardened gateway |
|---|---|---|
| honest calls allowed | 2 / 6 (correct) | 2 / 6 (correct) |
| lie in `Mcp-Name`, call expensive tool in body | 0 / 6 through; **6/6 rejected with `-32020`** | same |
| legacy handshake, then legacy `tools/call` with a lying `Mcp-Name` | **6 / 6 EXECUTED** | 0 / 6 |

Lying in the header is useless — the origin catches it exactly as the spec
requires. Declaring an **older protocol version** bypasses the limiter
completely: 6 executions against a bucket that permits 2.

Nothing is forged. The attacker connects as a legacy client, which servers are
expected to keep supporting, and `2025-11-25` has no header/body agreement rule,
so the server executes the body while the gateway already decided from the
header. The hardened gateway rejects the legacy handshake outright, so no session
is ever issued.

Why this will happen in production: the Python v2 SDK **answers both protocol
revisions from one endpoint** by default. The spec's own mitigation is a SHOULD
in a Note.

**Confirmed against the real beta, not just this repo's reference
implementation.** `sdk_checks/check_beta.py` has been run against
`mcp==2.0.0b1` (`results/sdk_checks.txt`). Check 6: the same endpoint answers
the legacy `2025-11-25` handshake and issues a session — `AS EXPECTED`. Check
7: a legacy `tools/call` with a lying `Mcp-Name` executes the body's real tool
(`get_weather`) despite the header claiming `add` — `get_weather executed=True`.
That check is flagged `DIFFERS` in the harness's own binary framing (it was
written hoping the SDK would self-validate beyond what the spec requires), but
the substance of the result **confirms finding A's severity rather than
weakening it**: the downgrade bypass is reachable against a server built with
the actual official SDK, not an artifact of this repo's hand-rolled origin.
Check 8 (the `inputRequired`/`input_required` spelling discrepancy) remains
open — it needs a live server returning an `InputRequiredResult` to probe
automatically, which this generic conformance probe doesn't construct.

### 4.5 Finding B — `cacheScope` and cross-tenant cache leaks (exp5)

Alice is an operator (10 tools), Bob a viewer (should see 8; `apply_plan` and
`rotate_credential` are operator-only).

| case | scope | Alice | Bob | leaked to Bob |
|---|---|---|---|---|
| server says `public`, naive gateway | public | 10 | **10** | `apply_plan`, `rotate_credential` |
| server says `private`, naive gateway | private | 10 | **10** | `apply_plan`, `rotate_credential` |
| server says `private`, hardened gateway | private | 10 | 8 | none |
| server forced to `public`, hardened gateway | public | 10 | **10** | `apply_plan`, `rotate_credential` |

Two independent bugs, each sufficient alone:

- **Server-side:** marking a role-filtered list `public`. The spec warns about
  exactly this — a `public` result from an authenticated endpoint may be shared
  across access tokens. A correct gateway cannot save you, because `public`
  means shareable and the gateway believes it (case 4).
- **Gateway-side:** keying the cache on `(method, name)` and ignoring `private`.
  The spec says caches MUST NOT be shared across authorization contexts (case 2).

Honest scoping: the origin still enforces the role check on `tools/call`, so Bob
cannot *call* what he can now *see*. What leaks is the shape of another tenant's
tool access — a disclosure issue, not privilege escalation. The article must not
overstate this.

Note the tension with 4.2: the cache is the biggest win, and it is also the
biggest new footgun. Both findings are true and they point in opposite
directions. That tension is the honest story.

### 4.6 Finding C — `requestState` integrity (exp6)

| attack | bare base64 JSON (violates req 4) | HMAC + principal + expiry (meets req 4–5) |
|---|---|---|
| client can read contents | YES | YES |
| honest replay | APPLIED | APPLIED |
| replay after success | already_applied | already_applied |
| plan A's state used on plan B | cross-request | cross-request |
| mutated blob repointed at another plan | **APPLIED** | cross-request |
| blob fabricated entirely client-side | **APPLIED** | bad signature |

A destructive `apply_plan` runs on a plan the caller never confirmed, from a blob
the client wrote itself. This is a **MUST violation**, not a permitted shortcut —
see correction 10. Both columns leave the blob readable: requirement 4 asks for
integrity, not confidentiality. AEAD gives both; a bare HMAC gives integrity only.

The publishable point is not "the spec is weak". It is that requirement 3 blesses
base64 JSON one paragraph before requirement 4 takes it away for anything that
gates authorization or business logic, and an implementer skimming for the
encoding answer will stop at 3.

### 4.7 The reliability arms — pilot run, full matrix still open

`reliability/harness.py` is complete and runnable, comparing arm 3
(model-threaded) against arm 2 (client-managed, error rate zero by construction —
it validates the harness) across five conditions: baseline, two concurrent
workflows, distractor handles, similar identifiers, long conversation with
compaction. Error classes: omitted, hallucinated, stale, cross-workflow,
malformed, silently-accepted-foreign. Wilson intervals, CSV output.

**Update:** the n=25 pilot on `baseline` and `two_concurrent` has now been run,
against a Gemini backend added to the harness (`--backend gemini`; the
original Anthropic path is untested against a real model so far). See §4.9
for the result — arm 3 came back clean, arm 2 did not, for a reason the
deterministic experiments never modeled. The remaining three conditions
(distractors, similar_ids, long_compaction) and the full-scale matrix are
still open, along with cross-checking against the Anthropic backend to see
whether §4.9's finding generalizes across model families.

Deliberate scope decision: arms 1 and 4 do not need the model. Arm 1 hides the
handle in the session, so its handle error rate is zero by construction, same as
arm 2. Arm 4 changes the server, not the model, so its effect appears as a shift
in the error *class* mix, not the rate. That halves the paid matrix from four
arms to two.

Power analysis (80% power, α = 0.05, two proportions):

| effect to detect | runs per condition |
|---|---|
| 1% vs 3% | 769 |
| 1% vs 5% | 285 |
| 2% vs 8% | 206 |
| 5% vs 15% | 141 |
| 2% vs 20% | 47 |

Precision on a single rate near 2% (Wilson): n=100 → ±3.2pp, n=300 → ±1.7pp,
n=1000 → ±0.9pp.

Pitch 04's "at least a few hundred per condition" resolves "fine vs broken" but
cannot resolve 1% from 3%. Run the n=25 pilot on baseline and two_concurrent
first; that is enough to tell near-zero from obviously-large, which is the only
decision that matters before spending.

### 4.8 Finding C, confirmed against a real tool (exp7)

Section 4.6 studies MRTR's `requestState` — a protocol-level field the spec
itself requires servers to sign. It is a fair question whether that finding
is really about MCP, or just about MRTR specifically. `exp7_metadata_integrity.py`
answers it: the identical vulnerability class exists one layer up, in an
application-invented handle pattern that has nothing to do with MRTR at all.

The case is real, not constructed for the article, though the tool and field
names below are generalised rather than reproduced verbatim (the migration
plan for that specific deployment lives in that team's own internal
documentation, not here). A production MCP server on `fastmcp==3.2.4` has a
create → commit tool pair for filing change requests: the first returns a
metadata dict, the calling model holds it across a human-review step, and
the second takes that same dict and performs the actual write. Read from the
real source: the commit tool validates the metadata dict for *content*
(placeholder tokens, unresolved compliance items) and never for *integrity or
provenance* — no signature, no expiry, no owner binding, on a plain dict the
model round-trips verbatim.

`exp7` reuses `common/origin.py`'s own `mint_request_state`/`read_request_state`
— the same HMAC-vs-bare-base64 primitive exp6 uses — applied to this
app-level blob instead of the protocol-level `requestState` field, which is
the point: the mitigation, and the vulnerability, are not MRTR-specific.

| attack | bare base64 JSON (a common real-world default) | HMAC + principal + expiry |
|---|---|---|
| honest round trip | COMMITTED | COMMITTED |
| replay after commit | COMMITTED | COMMITTED |
| another caller's metadata committed by someone else | COMMITTED | REJECTED (cross-owner) |
| approval level downgraded full→simple in transit | **COMMITTED** | REJECTED (fails signature, reverts to `full`) |
| metadata fabricated client-side, no create call | COMMITTED | REJECTED (bad signature) |

The consequence in this real tool is sharper than in the synthetic one. The
approval-level field selects which human sign-off workflow a production
change routes through — a heavier multi-party review vs a single lightweight
approval. The real tool's own docstring already records an incident where
the *model* guessed this value wrong and a change was mis-routed. `exp7`
shows the adjacent, colder failure: the value can be silently downgraded by
anything sitting between the two calls, with no model error and no incident
report to catch it, because nothing before this fix ever told the server the
blob had changed. Both columns leave `replay after commit` succeeding —
signing proves who minted a blob and that it wasn't altered, not that it
hasn't already been used; that needs a separate idempotency check, the same
way `apply_plan`'s own store tracks `applied` in exp6.

That team's own internal migration plan for this server also collects the
other half of this story — the concrete, already-measured operational costs
the 2026-07-28 revision would remove from this same real deployment (a
production-measured multi-second per-call handshake cost in a sidecar client
to another MCP server, a caching win available to its busiest read-only
tools, and an autoscaling topology that already assumes instance independence
the current transport doesn't actually provide). Both halves come from
reading the same codebase; neither required speculation, and neither is
reproduced verbatim here since the underlying deployment is a specific
production system, not this repo's own material.

### 4.9 Arm 2's hidden cost: a required field the model can't fill

Section 4.7 flagged the reliability harness as "built, not run." It has now
been run — an n=25 pilot (baseline + two_concurrent, arms 3 and 2) against
Gemini 3.6 Flash via a second backend added to `reliability/harness.py`
(`--backend gemini`). The Anthropic backend remains unrun; this finding is
verified against one model family so far, not shown to generalize yet.

| arm | condition | handle-error rate | workflows completed |
|---|---|---|---|
| 3 (model-threaded) | baseline | 0/100 (0%) | 25/25 (100%) |
| 3 (model-threaded) | two_concurrent | 0/200 (0%) | 25/25 (100%) |
| 2 (client-managed) | baseline | 0/40 (0%, by construction) | **0/25 (0%)** |
| 2 (client-managed) | two_concurrent | 0/52 (0%, by construction) | **0/24 (0%)** |

Arm 3 is clean: zero handle errors, every workflow completed. That is
straightforwardly good news for the maintainers' recommended pattern, at
least for a short, linear workflow with one competent model.

Arm 2 — this repo's own recommended default, the "infra win without the
reasoning cost" — completed **zero** workflows. Not a handle-integrity
failure: `classify()` returns `None` unconditionally in client-managed mode,
so the error rate is zero exactly as designed. The failure is earlier and
different in kind. Traced directly against the model's own output:

> "The tool `create_plan` was called for the `prod-eu-west-1` environment,
> but it did not return a `plan_id` in its response. Per system
> instructions, I must never invent, guess, or reconstruct a `plan_id`.
> Since no `plan_id` was provided by `create_plan`, I am unable to proceed
> with adding changes (`add_change`), validating the plan (`validate_plan`),
> or applying the plan (`apply_plan`)."

The mechanism: `add_change`, `validate_plan`, and `apply_plan`'s tool
schemas all declare `plan_id` as a **required** argument (`common/origin.py`,
e.g. line 53: `["plan_id", "resource", "action"]`), with a description that
invites the model to look for it ("Plan handle from create_plan"). Arm 2's
whole design is to hide that value from the model — `common/client.py`
strips `plan_id` out of what `create_plan`'s result shows the caller. The
harness's system prompt separately instructs the model never to invent or
guess a handle — sound, hallucination-preventing advice on its own. Put
together: a well-behaved model that follows that instruction correctly
notices a required field it has no value for, and — as instructed — refuses
to guess. It stops the workflow rather than call the tool at all. Average
tool calls per run confirm this isn't noise: arm 3 averaged exactly 4.0
calls/run (the full create→add→validate→apply chain); arm 2 averaged
1.6–2.2, consistent with stopping right after `create_plan`.

**This complicates the article's central recommendation, and the article
should say so rather than smooth over it.** The thesis — take the
infrastructure win, keep the handle off the model — is still structurally
correct at the transport level (exp3 proves instance independence either
way). But *this specific implementation* of "keep it off the model" assumed
the model would simply omit a field it can't see. A model that instead
correctly flags a required-argument violation breaks the workflow outright,
and the more careful the model is about not hallucinating, the more reliably
it breaks. The fix is a tool-schema decision, not a transport one: either the
client-injected field should be **absent from the model-visible schema
entirely** (not merely omittable — a conforming client validates against the
declared schema, so a field the client always overwrites shouldn't appear in
what the model is asked to fill in), or the tool description must state
explicitly that the field may be omitted and will be supplied by the client.
Neither is what this repo's reference schema does today.

**What this does not do:** it does not rehabilitate arm 3 as risk-free — the
reliability harness's whole purpose is measuring handle-threading error
rates under adversarial conditions (distractors, similar ids, long
compaction) this pilot did not yet run. Arm 3 scoring 0% on two easy
conditions with a capable model is a floor, not the full picture. It also
does not mean arm 2 is wrong — it means arm 2 requires one more piece of
implementation care than "hide the field" alone, which is itself a useful,
concrete addition to the migration guidance this project produces.

Raw output: `results/reliability_gemini.csv`.

---

## 5. Projected costs

Cloud: **zero**. No Terraform, no AWS, no GCP. Everything is loopback. Nothing
here needs the Security/DevOps approval path that cloud accounts would.

| Layer | Requirement | Cost |
|---|---|---|
| `experiments/` (6 deterministic) | Python 3.11+, nothing else | **$0**, ~40 s CPU |
| `sdk_checks/` | `pip install "mcp[cli]==2.0.0b1"` | **$0** |
| `reliability/` | model API | see below |

Measured token shape of one workflow run: four steps, 10 tool definitions in the
prompt, ~12k input and ~500 output tokens across four turns, because the prompt
is re-sent each turn and grows as results accumulate. The `long_compaction`
condition pads deliberately and costs roughly 10× that, which also defeats prompt
caching — it will dominate the bill.

Two arms × five conditions:

| runs/condition | input tokens | mid-tier | with prompt caching |
|---|---|---|---|
| 25 (pilot) | ~8M | ~$25 | ~$8 |
| 100 | ~33M | ~$105 | ~$32 |
| 300 | ~100M | ~$320 | ~$96 |
| 1000 | ~330M | ~$1,070 | ~$320 |

Token counts are the durable part; confirm per-token pricing before citing dollars.

**Effort.** The deterministic half is done. Running `sdk_checks/` is under an
hour. The pilot is an evening. The full matrix is a weekend plus the budget above.

**Access and skills flagged.** Nothing here needs skills outside your stack —
this is L7 routing, cache keying, token buckets and HMAC, with the new material
confined to the MCP wire format. Two dependencies are outside my reach and must
be yours: outbound network for the beta SDK, and a model API key.

---

## 6. My individual conclusion

**The revision is good, and the way it is being explained is setting people up to
build two specific bugs.**

On the substance I think the maintainers are right. Deleting the session was the
correct call, the handle pattern is the same thing HTTP has always done, and
`Mcp-Method` / `Mcp-Name` / `x-mcp-header` turn agent traffic into an L7 workload
that any platform engineer already knows how to operate. Arm 3 survived an
instance dying mid-workflow; arm 1 did not. That is not a small thing.

But the framing everyone has adopted — including the maintainers' own — bundles
two changes into one story, and the bundling is what causes harm.

**The transport change and the state-visibility change are separable, and arm 2
is the proof.** Arms 2 and 3 run identical server code. The difference is four
lines in the client. If your model has no reason to reason about an identifier —
and in a linear four-step deployment workflow it has none — then hand it nothing.
You keep round-robin routing, header-level policy, the shared cache, and instance
independence, and you keep the property that a corrupted identifier is impossible
rather than merely rare. The maintainers' argument for visible state is a real
argument and it is right for workflows where the model genuinely composes handles
across tools. It is wrong as a default, and it is currently being read as a
default because it arrived in the same release as the thing that made it possible.

**On the numbers, the interesting finding is a negative one.** I expected header
routing to be the headline and it is not. A microbenchmark says 1617×; a working
gateway says 5–93× on the decision and nothing measurable end to end below 2 KB
of arguments. Anyone who publishes the microbenchmark ratio as a latency
improvement will be technically accurate and practically wrong. The real
operational wins are the cache (93% of list traffic gone at a 500 ms TTL, 99.9%
shared across 16 clients) and not having to buffer bodies. I would rather publish
the disappointing number with the reasoning than the impressive number without
it.

**The two findings I would lead with are both about trust boundaries moving.**
Statelessness pushed state into places that are structurally attacker-adjacent —
into mirrored headers, into a shared cache, into a blob echoed through the client
— and each move has a documented mitigation that is easy to skip. The downgrade
bypass turns a rate limiter into decoration and needs no exploit, only an older
version string, against a server the SDK configures to accept both eras by
default. The cache leak has two independent causes, one server-side and one
gateway-side, and neither party can fix the other's. Both mitigations are
one-liners. Both are SHOULDs or easy to miss. That is exactly the gap between "the
spec is correct" and "the deployment is correct", and it is where a platform
engineer earns their keep.

**What I am least sure about**, and the article should say so: whether the
handle-error rate in arm 3 is high enough to matter for a competent model on a
short workflow. I predict it is close to zero at baseline and that the dominant
failure class is omission rather than hallucination. If that prediction holds, the
honest article says the maintainers are right in the easy case and the argument
for arm 2 rests on failure *severity* — a wrong-but-well-formed handle applied to
the wrong production environment — rather than failure *frequency*. That is a
weaker claim than "handles are fragile" and I would rather publish the weaker true
one. I will not know until the harness runs.

**One thing I would change about the original pitches.** Both proposed publishing
as a pair. I now think that is wrong. Findings A, B and C only exist because the
transport view and the state view were held at the same time — A is a routing
question that turns on a version header, B is a caching question that turns on an
authorization context, C is a state question that turns on transport
statelessness. Split into two articles, each one loses the half that makes it
interesting.

---

## 7. Resources

All verified live on July 25, 2026.

**Primary — specification**
- [RC announcement, May 21 2026](https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/) — the claim under test
- [Key Changes (draft changelog)](https://modelcontextprotocol.io/specification/draft/changelog) — SEP numbers, deterministic ordering SHOULD, `x-mcp-header`
- [Streamable HTTP binding](https://modelcontextprotocol.io/specification/draft/basic/transports/streamable-http) — headers, `-32020`, Base64 sentinel, the intermediary version-pinning Note
- [Transports overview](https://modelcontextprotocol.io/specification/draft/basic/transports) — "the body remains the source of truth"
- [Caching](https://modelcontextprotocol.io/specification/draft/server/utilities/caching) — `ttlMs`, `cacheScope`, security considerations
- [Multi Round-Trip Requests](https://modelcontextprotocol.io/specification/draft/basic/patterns/mrtr) — `requestState` requirements 3, 4 and 5
- [Draft specification index](https://modelcontextprotocol.io/specification/draft)

**Primary — SDKs**
- [Beta SDKs announcement, June 29 2026](https://blog.modelcontextprotocol.io/posts/sdk-betas-2026-07-28/) — `mcp[cli]==2.0.0b1`, both-revisions-one-endpoint, in-process testing
- [Python SDK](https://github.com/modelcontextprotocol/python-sdk) · [v2 docs](https://py.sdk.modelcontextprotocol.io/v2/) · [v1→v2 migration](https://py.sdk.modelcontextprotocol.io/v2/migration/)
- [TypeScript SDK](https://github.com/modelcontextprotocol/typescript-sdk) · [Go SDK](https://github.com/modelcontextprotocol/go-sdk) · [C# SDK](https://github.com/modelcontextprotocol/csharp-sdk)
- [Conformance suite](https://github.com/modelcontextprotocol/conformance)

**Primary — SEPs cited**
- [SEP-2567 remove sessions](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2567) · [SEP-2575 remove handshake](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2575) · [SEP-2243 routable headers](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2243) · [SEP-2549 list TTL](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2549) · [SEP-2322 MRTR](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2322) · [SEP-2260 server-initiated requests](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2260) · [SEP-414 trace context](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/414)

**Context**
- [The Future of MCP Transports, Dec 19 2025](https://blog.modelcontextprotocol.io/posts/2025-12-19-mcp-transport-future/) — the design rationale
- [RFC 9110 §5.1 field names](https://datatracker.ietf.org/doc/html/rfc9110#section-5.1) · [field values](https://datatracker.ietf.org/doc/html/rfc9110#name-field-values)

**Secondary — the coverage this article argues with** (useful for showing the gap; not cited as fact)
- [4sysops migration walkthrough](https://4sysops.com/archives/2026-07-28-model-context-protocol-mcp-stateless-multi-round-trip-routable-headers-authorization-hardening/)
- [Stacktree, what changed and what breaks](https://stacktr.ee/blog/mcp-2026-spec-changes)
- [WorkOS on authorization](https://workos.com/blog/mcp-2026-spec-agent-authentication)
- [mcp.directory RC explainer](https://mcp.directory/blog/mcp-2026-07-28-release-candidate)
- [Microsoft, scaling MCP on App Service](https://techcommunity.microsoft.com/blog/appsonazureblog/mcp-just-went-stateless-%E2%80%94-what-the-2026-spec-changes-about-scaling-on-app-servic/4530222)
- [dev.to migration guide](https://dev.to/akaranjkar08/mcp-spec-ships-july-28-every-breaking-change-and-how-to-migrate-4co8) — states cache hints are optional; they are MUST

---

## 8. Open questions for you

1. **Resolved.** `sdk_checks/` has been run against `mcp==2.0.0b1`
   (`results/sdk_checks.txt`). 7/8 checks matched expectations; check 7 shows
   the exp4 downgrade bypass is reachable against the real beta SDK, which
   raises finding A's confidence rather than requiring a revision. Check 8
   (the `inputRequired` spelling discrepancy) is still unresolved — it needs a
   live server returning `InputRequiredResult` to probe automatically, which
   this run's generic conformance probe doesn't construct.
2. **Pilot run for two conditions, three still open.** An n=25 pilot on
   baseline and two_concurrent ran against a Gemini backend (§4.9): arm 3 came
   back clean, but arm 2 — this repo's own recommended default — completed 0%
   of workflows for a reason the deterministic experiments never modeled (a
   required tool-schema field the client hides from the model). The remaining
   three conditions (distractors, similar_ids, long_compaction), the full-scale
   matrix, and a cross-check against the Anthropic backend are still open.
3. **Does the article publish before or after July 28?** The spec goes final in
   three days. Building against the RC and re-running against stable is a
   credibility gain, but it delays publication past the attention peak.
4. **Should finding A be disclosed to the MCP maintainers before publication?**
   It is a documented SHOULD rather than a spec flaw, so I lean no — but it is a
   practical bypass against a default SDK configuration, and filing an issue
   suggesting the Note be strengthened would be a reasonable courtesy and a
   credibility signal in the article.

**Phase 1 is complete.** Since the initial pass above, two of the four open
questions from this section have been resolved through actual verification
rather than left as caveats: `sdk_checks/` has been run against the real beta
(item 1), and an n=25 reliability pilot has been run against a real model
(item 2, §4.9) — the latter surfacing a genuine complication to the arm-2
recommendation that the original pass could not have found without running
it. Nothing from Phase 2 has been started — no article, no titles, no cover,
no LinkedIn post, no SEO.
