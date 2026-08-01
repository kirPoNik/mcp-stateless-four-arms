# Diagrams

## 1. Architecture: what the revision deletes

```mermaid
flowchart LR
    subgraph ARM1["Arm 1 — sessioned (2025-11-25)"]
        C1["Client"] --> LB1["Load balancer<br/>session affinity table"]
        LB1 -.->|"pinned by<br/>Mcp-Session-Id"| O1A["origin 1"]
        LB1 -.-> O1B["origin 2"]
        LB1 -.-> O1C["origin 3"]
        O1A --- SS[("shared<br/>session store")]
        O1B --- SS
        O1C --- SS
        LB1 -->|"parse JSON body<br/>to read params.name"| DPI["policy: rate limit,<br/>route, authorize"]
    end

    subgraph ARM234["Arms 2–4 — stateless (2026-07-28)"]
        C2["Client"] --> GW["Gateway<br/>reads Mcp-Method / Mcp-Name /<br/>Mcp-Param-*, body untouched"]
        GW --> CACHE[("tools/list cache<br/>ttlMs + cacheScope")]
        GW -->|round robin| O2A["origin 1"]
        GW -->|round robin| O2B["origin 2"]
        GW -->|round robin| O2C["origin 3"]
        O2A --- DB[("application store<br/>keyed by handle")]
        O2B --- DB
        O2C --- DB
    end
```

Deleted: the affinity table, the session store, and the body parse on the hot
path. Added: a handle the application has to manage itself, and a cache the
gateway has to key correctly.

## 2. Where the state went

```mermaid
sequenceDiagram
    autonumber
    participant M as Model
    participant C as Client SDK
    participant S as MCP server

    rect rgb(240,240,240)
    note over M,S: Arm 1 — state in the session. The model never sees an identifier.
    C->>S: initialize
    S-->>C: Mcp-Session-Id: dfe884dd
    M->>C: create_plan(environment)
    C->>S: tools/call create_plan + session header
    S-->>C: "created" (plan id held server-side)
    M->>C: validate_plan()
    C->>S: tools/call validate_plan + session header
    S-->>C: ok
    end

    rect rgb(240,240,240)
    note over M,S: Arm 2 — stateless transport, handle hidden by the client.
    M->>C: create_plan(environment)
    C->>S: tools/call create_plan
    S-->>C: plan_id = plan-prod-eu-west-1-6f2a
    C->>C: store handle, strip it from what the model sees
    M->>C: validate_plan()
    C->>S: tools/call validate_plan(plan_id injected)
    S-->>C: ok
    end

    rect rgb(240,240,240)
    note over M,S: Arms 3–4 — the model threads the handle.
    M->>C: create_plan(environment)
    C->>S: tools/call create_plan
    S-->>C: plan_id = plan-prod-eu-west-1-6f2a
    C-->>M: plan_id = plan-prod-eu-west-1-6f2a
    M->>C: validate_plan(plan_id="plan-prod-eu-west-1-6f2a")
    note over M: everything that makes model output<br/>unreliable now applies to this value
    C->>S: tools/call validate_plan
    S-->>C: ok or handleError
    end
```

## 3. The version-downgrade bypass (experiment 4)

```mermaid
sequenceDiagram
    autonumber
    participant A as Attacker
    participant G as Gateway<br/>(throttles fetch_metrics by Mcp-Name)
    participant S as Server<br/>(serves both revisions)

    note over A,S: Honest path — policy holds
    A->>G: Mcp-Protocol-Version: 2026-07-28<br/>Mcp-Name: fetch_metrics
    G->>G: bucket for fetch_metrics — 2 left
    G->>S: forward
    S-->>A: result
    A->>G: 3rd, 4th, 5th, 6th attempt
    G-->>A: 429 rate limit exceeded

    note over A,S: Lie in the header — server catches it
    A->>G: Mcp-Name: list_environments<br/>body: fetch_metrics
    G->>G: bucket for list_environments — unlimited
    G->>S: forward
    S-->>A: 400 HeaderMismatch (-32020)

    note over A,S: Downgrade — nobody catches it
    A->>G: initialize, MCP-Protocol-Version: 2025-11-25
    G->>S: forward
    S-->>A: Mcp-Session-Id issued
    A->>G: 2025-11-25 tools/call<br/>Mcp-Name: list_environments<br/>body: fetch_metrics
    G->>G: bucket for list_environments — unlimited
    G->>S: forward
    note over S: this revision has no<br/>header/body agreement rule
    S-->>A: fetch_metrics result
    note over A,G: 6 of 6 executed against a capacity-2 bucket
```

## 4. The cacheScope leak (experiment 5)

```mermaid
flowchart TD
    A["Alice — operator<br/>authorization: tok-alice"] -->|tools/list| GW["Gateway cache"]
    GW -->|MISS| ORIGIN["Origin"]
    ORIGIN -->|"10 tools, filtered for operator<br/>ttlMs 300000"| GW
    GW -->|store| K{"cache key?"}
    K -->|"naive: (method, name)"| BAD[("one entry for everyone")]
    K -->|"correct: (method, name, auth)<br/>when cacheScope is private"| GOOD[("one entry per auth context")]
    B["Bob — viewer<br/>authorization: tok-bob"] -->|tools/list| GW
    BAD -->|HIT| LEAK["Bob receives 10 tools<br/>including apply_plan and rotate_credential"]
    GOOD -->|MISS| SAFE["Bob receives his own 8 tools"]
```

Two independent ways to get here: the server marks a per-user filtered list
`public`, or the gateway ignores `private`. The first is a server bug the gateway
cannot fix. The second is a gateway bug the server cannot fix.

## 5. The metadata-integrity gap (experiment 7)

```mermaid
sequenceDiagram
    autonumber
    participant M as Model
    participant H as Human reviewer
    participant A as Attacker (in transit)
    participant S as Server

    note over M,S: Honest path
    M->>S: create_change_request(component, environment, approval_level="full")
    S-->>M: metadata (opaque-looking, but unsigned)
    M->>H: show preview for review
    H-->>M: approved

    note over M,S: Naive server -- bare base64 JSON, no signature
    A->>A: intercept/edit metadata: approval_level "full" -> "simple"
    M->>S: commit_change_request(metadata)
    S-->>M: COMMITTED (approval_level=simple)
    note over S: change ships through the lighter approval path --<br/>no model error, no incident report, nothing caught it

    note over M,S: Hardened server -- HMAC + principal + expiry
    A->>A: same edit attempted
    M->>S: commit_change_request(metadata)
    S-->>M: REJECTED (bad signature)
    note over S: mutation caught; commit refused
```

The vulnerable pattern is not MRTR's `requestState` (experiment 6) -- it is an
ordinary tool-argument round trip an application invented on its own, with no
protocol mechanism watching it. The same HMAC-vs-bare-base64 primitive fixes
both, because the underlying problem is identical: an unsigned blob threaded
through a model across two separate tool calls.
