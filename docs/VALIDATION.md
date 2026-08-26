# Validation — measured behaviour on three real runs

Three real runs against Hermes Agent v0.19.1 (macOS, firecrawl web backend),
August 2026. **Single runs per arm — indicative, not statistical.** Raw usage
JSONs were captured with `hermes -z "…" --usage-file` and are versioned in
[`examples/usage/`](../examples/usage/); the full run artifacts of run 1 are
published in [`examples/http3-quic-adoption/`](../examples/http3-quic-adoption/).
**Caveat:** all three runs used one-shot `-z` sessions, where delegate_task is
synchronous. The interactive path (background delegation, digest arriving as a
later message) has NOT been validated yet.

## Run 1 — normal mode, bounded factual question

Question: *"what changed in HTTP/3 and QUIC adoption between 2024 and 2026?"*

- 4 rounds (one sub-goal each: adoption numbers, standards, deployment
  ecosystem, security/ops), round log ratios 8/0, 10/2, 8/3, 3/1 — no wasted
  round, no premature saturation.
- 23 sources in the registry, 22 distinct `[n]` citations in the report body,
  zero duplicate URLs.
- Traceability spot-check: 3 major claims manually followed to their sources —
  all supported.
- Deviation observed: round 4 was logged as "(parent supplemental extraction)"
  — the orchestrator extracted a page itself instead of delegating. This
  violates the design invariant; v0.1.0 added an explicit Pitfall and
  Verification line against it. Honest data point, not smoothed away.

### Token cost vs a skill-less baseline

Same question asked with plain `web_search`/`web_extract`, no skill:

| metric | deepsearch | baseline | ratio |
|---|---|---|---|
| input tokens (fresh) | 59,117 | 92,392 | **0.64×** |
| output tokens | 11,905 | 3,313 | 3.59× |
| fresh total (input+output) | 71,022 | 95,705 | **0.74×** |
| cache-read tokens | 466,432 | 101,888 | 4.58× |
| `total_tokens` | 537,454 | 197,593 | **2.72×** |
| API calls | 18 | 4 | 4.5× |
| distinct sources cited | 23 | 6 | ~4× |

Read this honestly: on **fresh tokens** (what scales with context growth)
deepsearch costs *less* than the baseline while citing ~4× the sources — its
orchestrator never ingests a raw page, the baseline does. On **cache-weighted
totals and API calls** it costs clearly more. No billed-cost data was
available (`cost_status: included`), so the billed comparison is
indeterminate. Pick your metric knowingly.

## Run 2 — normal mode, contested question

Question: *"is nuclear power cost-competitive with renewables in Europe as of 2026?"*

- Non-empty Contradictions section with a genuinely two-sided sourced
  disagreement (WindEurope/Hitachi vs UNECE/Quantified Carbon on system
  costs), 4 items total.
- 14 sources in the registry, 11 cited in the body ([3], [4], [8] consulted
  but exposed no usable numbers), 11 distinct citations / 53 raw brackets.
- Total tokens: 685,131.

## Run 3 — heavy mode

Question: *"state of the art of context management for LLM research agents in 2026"*

- 3 explorer reports with genuinely distinct angles (empirical / critical
  failure-modes / forward practitioner), 8/8/10 sources each.
- Final registry: 23 entries, zero duplicate URLs after parent-side merge;
  2 URLs were fetched by two explorers each (they run in parallel and cannot
  see each other's fetches — expected overlap, deduplicated by the parent).
- Synthesis draws on all three explorers (spot-checked via the local→final
  citation mapping).
- Total tokens: **347,133**. For scale: the normal run of run 1 cost 537,454
  — but on a different question, so this is NOT a controlled heavy-vs-normal
  comparison; it only refutes the naive "heavy ≈ 3× normal" assumption.

## Spec criteria outcome

| # | Criterion | Verdict |
|---|---|---|
| 1 | Convergence without wasted rounds; ≥5 citations; traceability | ✅ (an earlier literal "≤3 rounds" threshold was retired: with one sub-goal per round, a 4-sub-goal question mechanically needs 4 rounds) |
| 2 | Contested question surfaces sourced contradictions | ✅ |
| 3 | Heavy: 3 distinct angles, ≥3 sources each, synthesis uses all three | ✅ |
| 4 | Cost vs baseline | Mixed — wins on fresh tokens and coverage, loses on cache-weighted totals; billed cost indeterminate |
| 5 | No duplicate URL in the final registry | ✅ |

## Limitations of this validation

- One run per arm; LLM runs are non-deterministic.
- One machine, one web backend, one Hermes version (0.19.1).
- The baseline prompt asked the agent not to load any skill; compliance was
  observed, not enforced.
- Heavy vs normal token numbers come from different questions — no controlled
  mode comparison exists yet.
- Only the one-shot (`-z`) execution path was exercised; interactive
  background delegation is untested.
