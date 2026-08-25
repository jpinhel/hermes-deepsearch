# Heavy mode — parallel exploration + synthesis

Trigger: ONLY on explicit user request. Requires delegate_task with 3
concurrent children (stock Hermes: max_concurrent_children=3 — OK).
If `delegation.child_timeout_seconds` < 1200, recommend once:
`hermes config set delegation.child_timeout_seconds 1200`. Not blocking.

## 1. Decompose into 3 ANGLES

Angles are perspectives, NOT sub-topics. Pick 3 that fit the question, e.g.:
- empirical: what measured evidence exists (benchmarks, studies, data)
- critical: limitations, failure modes, dissenting expert views
- forward: trajectory, open problems, what practitioners recommend now

Each angle must be able to fill a full compressed report on its own.

In heavy mode the 3 angles REPLACE the sub-goal checklist: write them into
workspace.md's Checklist as `ANGLE 1/2/3: <angle> (EMPTY)` at bootstrap, and
status those three at close-out.

## 2. One delegate_task call, tasks = [3 leaf tasks]

Each task's context = CHILD BRIEF (from `skill_view("deepsearch",
"references/explorer-brief.md")`) with `<extract-cap>` = 8, plus:
- its angle, stated in 2-3 sentences;
- the two OTHER angles in one line each, prefixed "DO NOT cover:" (a local
  anti-convergence choice — Tongyi's explorers are fully independent);
- this REPLACEMENT for the brief's "Return ONLY this digest" block and its
  "Do NOT write any file" rule:
  "Write your full compressed report (≤3000 tokens) to
  `<run-dir>/explorer-<i>.md`: your angle, your findings with local citations
  [s1], [s2]..., a `## Contradictions` section, and a terminal `## Sources`
  list `[sk] URL · title · accessed date · key claims`. That file is the ONLY
  file you write. Return ONLY your report's executive summary (≤500 tokens)."

## 3. Synthesis and close-out (you, the parent)

Read the three explorer-<i>.md files — never their conversation traces.
1. Merge their `## Sources` lists into `sources.md`: dedupe by URL, number
   sequentially [1..n], keep a per-explorer mapping `[sk] → [n]`.
2. Write report.md (language of the user's question) integrating the three
   angles, rewriting citations via the mappings. Surface inter-explorer
   contradictions in `## Contradictions` — disagreement between angles is
   signal, never noise to smooth over.
3. The report must draw on all three explorers. If one produced nothing
   usable, say so explicitly in the report rather than papering over it.
4. Close out workspace.md so Verification holds: mark each checklist sub-goal
   COVERED / PARTIAL / EMPTY from the synthesized report, list PARTIAL/EMPTY
   ones under `## Not covered` in the report, and append
   `heavy: 3 explorers · N sources · <stop reason>` to the Round log.

## 4. Budget guard

One heavy pass costs roughly the same as one normal run (measured once: 347k
vs 537k total tokens — indicative, not statistical; see docs/VALIDATION.md).
Do not chain heavy passes: if the synthesis
leaves a sub-goal EMPTY, fill it with at most TWO normal-mode rounds (SKILL.md
round procedure; the min-2-rounds rule does not apply here — the heavy pass
already counts as evidence), not another heavy pass.
