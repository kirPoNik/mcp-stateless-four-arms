# Article source notes: migration benefits, sanitized

Pre-scrubbed material for the article's "what does this actually buy you"
section, pulled from a real production MCP server's migration analysis and
generalized the same way `exp7_metadata_integrity.py` and
[RESEARCH_REPORT.md §4.8](RESEARCH_REPORT.md) were: the underlying facts and
numbers are real and were verified against live source code; the server
name, organization, vendor names, and internal file paths are removed or
replaced with generic placeholders. Use this directly in the article without
needing to re-sanitize.

Each point below is a *real, present-tense* pain point found in a deployed
server's own code and tool descriptions — not a projection from the spec's
own marketing. That framing (grounded evidence over recited benefits list)
is itself worth keeping in the article's voice.

---

## 1. The handshake cost is already measured, not projected

A production MCP server maintains a long-lived client session to a second,
sidecar MCP server purely to avoid repeating the connection handshake on
every call. The reason is recorded in that code's own comments: an earlier,
simpler implementation opened a fresh client connection per call, and each
call paid a new event loop, a new HTTP connection, and a full MCP
`initialize` handshake — one lightweight lookup call cost **6.8–7.1 seconds
wall-clock**, measured three times in a row, for a response that was a few
hundred bytes.

That number is not a benchmark from this research repo — it's a real,
production-measured cost, from the exact mechanism the 2026-07-28 revision's
handshake removal (SEP-2575) deletes outright. The workaround built to dodge
it is not small either: roughly 100 lines of thread/event-loop/connection
bookkeeping whose entire job is amortizing a cost that a 2026-07-28-era
client and server simply don't incur.

**Two independent mechanisms were built to dodge the same cost.** A
background keepalive process pings the sidecar on a timer, explicitly so no
real call ever pays the handshake. That two separate subsystems exist to
compensate for one protocol-level expense is a strong signal the expense
itself shouldn't exist — not that it needs two mitigations.

*Article framing:* this is a concrete, quantified "here's what teams are
already paying to work around, in production, today" opener — stronger than
citing the spec's own stated rationale, because it's independently verified
against a real deployment.

## 2. Cache hints would help exactly the tools that are called most often

The server has a pure catalogue-style tool — no per-caller filtering, "list
what's available" shape — whose own description explicitly instructs the
calling model to call it *first*, before every task, repeatedly, across
every task-driven conversation. That's structurally identical to `tools/list`
itself. The main research bench's own exp2 already measured what the new
spec's mandatory `ttlMs`/`cacheScope` hints buy a call shaped like this: a
500ms TTL alone cuts origin load by roughly 90%, and the cut compounds
further the more callers share one gateway cache.

A second tool — a read-only search — is similarly repeatable within a
session; its own description tells the calling model to keep searching
rather than stop early. Neither tool gets any caching benefit today, because
the old, session-based protocol era had nothing safe to cache at a shared
gateway: list results could vary per connection, so a shared cache would
have been unsafe by construction. The new spec removes that constraint by
having the server declare both freshness and shareability on every list-type
response.

*Article framing:* pairs well with exp2's own numbers (93% cache-hit rate at
a 500ms TTL, 99.9% shared across 16 clients) — this is a real tool that would
land in exactly that sweet spot, not a hypothetical one.

## 3. Autoscaling already outgrew session affinity

A production deployment of this server is configured to autoscale from one
instance up to ten under load — and nowhere in its deployment configuration
is session affinity (sticky routing) set up. The old protocol era's session
manager is internal to each server process. That means: today, if a session
is established on instance 3, and a later request in that same session
happens to route to instance 7, the request fails outright — a session-miss
error, not a graceful degrade.

This is not a synthetic risk invented to make a point. It's the *actual
current topology* of a real deployment, one autoscaling event away from
reproducing exactly the "arm 1" failure this research bench demonstrates in
about thirty lines (exp3): the deployment's own scaling configuration already
assumes any instance can serve any request; the current transport doesn't
actually guarantee that.

*Article framing:* the strongest of the benefit findings, because it says
"this isn't a future problem — the blast radius already exists in production
right now, waiting for the right autoscaling event." Recommend leading the
benefits section with this one.

## 4. Long-running requests are a second, sharper version of the same risk

The same server has a class of request that can legitimately run up to 15
minutes — a bounded, read-only investigative fan-out. Its timeout ceiling was
raised once already after a real run hit the previous limit and was killed
mid-request with no error logged, just a client-side timeout. A request held
open that long, on one instance, under an architecture where nothing but
that instance knows the call is in flight, has a much larger blast radius
if that instance gets recycled or scaled down mid-call than a quick tool
call would.

Migrating doesn't make any single request finish faster. What it removes is
the requirement that a *retry* of an interrupted long call land back on the
exact same instance — which matters specifically when a long call needs to
resume rather than restart from scratch.

*Article framing:* a good "it's not just chatty short calls that benefit"
counterpoint — worth a paragraph, not a headline; keep it secondary to
finding 3.

## 5. Cold-start cost already motivated eager warm-up — instance independence is the flip side

This server eagerly "warms" expensive resources (an embedding client, a
database connection) at process startup, because cold initialization costs
minutes — driven by cloud auth handshakes and database IAM logins, not
application logic. That warm-up already assumes a *process* is expensive to
start, which is exactly the argument for keeping such state instance-local.
But the deployment's startup-probe gating only protects against a *fresh*
instance receiving traffic too early — it does nothing for an *existing,
already-warm* instance whose in-flight session state disappears if a
follow-up request gets routed elsewhere.

Migrating doesn't make warm-up faster. It means the expensive part can stay
exactly where it is (instance-local, over a shared backing store) while
nothing *workflow-relevant* is lost if a request that continues a multi-step
operation happens to land on a different warm instance than the one that
handled the first step.

*Article framing:* useful nuance for readers who'll object "doesn't
statelessness mean giving up the warm-instance optimization?" — the answer,
demonstrated here, is no: the two are orthogonal.

## 6. What does NOT change — worth stating plainly

Every benefit above is free: none of it requires handing the calling model
any new identifier to reason about. The tools involved (the catalogue call,
the search tool, the metrics/logs wrappers) are single, one-shot calls —
there's no handle to thread either way. The one place this server *does*
already thread a model-visible handle across two calls (a preview-then-commit
pattern for filing change requests) is a separate, pre-existing design
choice, unrelated to any of the caching/instance-independence gains above —
see `RESEARCH_REPORT.md §4.8` and `exp7_metadata_integrity.py` for that half
of the story, which is a risk to manage, not a migration benefit.

*Article framing:* this is the thesis, stated on a real system: pure
infrastructure upside, zero new model-visible risk, for every tool except the
one that already had a model-threaded handle before this migration was ever
considered.

---

## Where these came from

Sourced from a private, read-only review of one production MCP server's
codebase and its own internal migration analysis (not published, not part of
this repo). Every number and claim above was verified against real source
comments and configuration at the time of review — re-verify before citing
if publishing significantly later, since the underlying deployment continues
to change independent of this article.
