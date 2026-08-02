# Cost note

## Deterministic experiments — $0

`experiments/` needs no cloud account, no API key and no network. It runs three
origins, one gateway and a client on loopback. Whole suite is about 40 seconds of
laptop CPU.

## SDK conformance checks — $0

`sdk_checks/check_beta.py` needs `pip install "mcp[cli]==2.0.0b1"` and starts a
local server. No paid services.

## Reliability harness — the only real cost

Model calls for the handle-threading arms. Measured shape of one run: a four-step
workflow with 10 tool definitions in the prompt, roughly 12k input tokens and
500 output tokens across four turns, because the prompt is re-sent each turn and
grows as tool results accumulate.

The token shape above was measured on the Anthropic backend (flat messages
array, full history resent per turn). The Gemini backend (`--backend gemini`)
chains turns server-side via `previous_interaction_id` instead of resending
history, so its actual token/cost profile per turn is likely lower, but has
not been measured — re-measure before citing a Gemini-specific cost figure.

Per condition per arm, input tokens scale as `n x ~12k`, except
`long_compaction`, which pads to force compaction and costs roughly 10x that.

Estimated totals for **2 arms x 5 conditions** (arms 1 and 4 do not need the
model — see the harness docstring):

| runs/condition | input tokens | mid-tier model | with prompt caching |
|---|---|---|---|
| 25 (pilot) | ~8M | ~$25 | ~$8 |
| 100 | ~33M | ~$105 | ~$32 |
| 300 | ~100M | ~$320 | ~$96 |
| 1000 | ~330M | ~$1,070 | ~$320 |

Confirm current per-token pricing before relying on these; the token counts are
the durable part, the dollar figures are not.

## Choosing n

Statistical power for a two-proportion comparison at 80% power, alpha 0.05:

| effect to detect | runs per condition |
|---|---|
| 1% vs 3% | 769 |
| 1% vs 5% | 285 |
| 2% vs 8% | 206 |
| 5% vs 15% | 141 |
| 2% vs 20% | 47 |

Precision on a single rate near 2%: n=100 gives about +/-3.2pp, n=300 about
+/-1.7pp, n=1000 about +/-0.9pp (Wilson).

Run the pilot first. n=25 will not resolve 1% from 3%, but it will tell you
whether the effect is near zero or obviously large, and that is the decision that
determines whether the full matrix is worth paying for.
