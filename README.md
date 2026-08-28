# deepsearch — Hermes Agent skill

Adaptive deep research for [Hermes Agent](https://github.com/NousResearch/hermes-agent):
turn one broad question into an inspectable, citation-checked dossier — with
contradictions between sources surfaced instead of smoothed over.

Stock Hermes gives you the primitives (web tools, isolated subagents, cron).
deepsearch adds the missing protocol: a reproducible research loop whose every
artifact — checklist, round log, source registry, report — lands on disk where
you can audit it.

```
$ hermes
> deepsearch what changed in HTTP/3 and QUIC adoption between 2024 and 2026?
...
Deepsearch complete. 4 rounds, 23 sources.
Full cited report: deepsearch-runs/http3-quic-adoption-20260823-1921/report.md
```

That run is published verbatim in [`examples/http3-quic-adoption/`](examples/http3-quic-adoption/) —
report, source registry, and workspace, exactly as the skill wrote them.

## Install

```bash
git clone https://github.com/jpinhel/hermes-deepsearch ~/.hermes/skills/research/deepsearch
```

No dependencies beyond a working Hermes web backend (`hermes config get web`).
Works on stock delegation config.

## Use

- `research X` / `deepsearch X` → normal mode: sequential delegation rounds,
  cited report in `deepsearch-runs/<slug>/report.md`.
- `deepsearch heavy X` → 3 parallel explorers with distinct angles + synthesis.
- "quick" caps at 2 rounds.
- `deepsearch watch X` → watch mode: a scheduled dossier instead of a one-shot
  report. Also `deepsearch watch-status` and `deepsearch unwatch X`.

## Measured, not claimed

Validated on three real runs (bounded factual, contested, heavy) — raw numbers
and methodology in [`docs/VALIDATION.md`](docs/VALIDATION.md), including where
the design missed its own targets:

| | deepsearch | skill-less baseline |
|---|---|---|
| fresh tokens (input+output) | 71,022 | 95,705 |
| cache-weighted `total_tokens` | 537,454 | 197,593 |
| API calls | 18 | 4 |
| distinct sources cited | 23 | 6 |

Fresh-token cost is *lower* than a plain `web_search` loop while citing ~4×
the sources; cache-weighted totals and call counts are higher. Billed cost
was not measurable (`cost_status: included`). Raw usage JSONs are versioned
in [`examples/usage/`](examples/usage/). Details and caveats in the
validation doc.

## How it works

The orchestrator derives 3-6 verifiable sub-goals from the question, then
loops: delegate ONE sub-goal per round to a fresh `delegate_task` child
(isolated context), which searches, extracts up to 3 pages, and returns a
structured digest (new findings / redundant confirmations / contradictions /
suggested sub-goals, with local citations). The orchestrator — sole owner of
`sources.md` — dedupes sources, renumbers citations, merges the digest into
an evolving on-disk report, and stops on evidence saturation (min 2 rounds,
hard cap 5). By design it never ingests a raw web page — its context grows by
compressed digests only (a documented fallback mode relaxes this when
`delegate_task` is unavailable). Architecture after
[Tongyi DeepResearch](https://arxiv.org/abs/2510.24701); the papers behind
each design choice, with local deviations stated, are in
[`docs/bibliography.md`](docs/bibliography.md).

Files: `SKILL.md` (normal loop), `references/explorer-brief.md` (the child
contract), `references/heavy-mode.md` (loaded only when heavy is requested),
`references/watch-mode.md` (loaded only on a watch command).

## Watch mode

A report answers a question once. Watch mode keeps answering it: it maintains
a dossier of facts about one question and updates **what you believe**, not
just which URLs appeared. Each scheduled pass runs one discovery child,
classifies what it found against the facts already held, and commits the
result in a single transaction — so a pass either changes the dossier
completely or not at all.

```
> deepsearch watch which coastal ferry fares change on the island route?
> deepsearch watch-status
> deepsearch unwatch coastal-ferry-fares
```

Setup asks for a schedule and a delivery target, then creates one cron job
(`deepsearch-watch-all`) that runs the passes. Each pass returns its digest as
its response, or stays silent when nothing was found and the previous delivery
is known to have landed.

**Storage.** Everything lives under `deepsearch-watch/` in the project
directory: canonical state in `state.sqlite3` (mode 0600, directories 0700),
plus rendered `dossier.md`, `sources.md`, `facts-history.md`, and one
immutable `runs/<run-id>/digest.md` per pass. The extracted text of every
cited page is cached at rest inside that database — see
[SECURITY.md](SECURITY.md). The workdir must be on a local filesystem; network
mounts are refused at `init`. `deepsearch-watch/` is gitignored.

**Delivery limitation.** Hermes makes exactly one delivery attempt per pass.
After finalization but before or during that attempt, the digest may not reach
you — deepsearch does not know whether the transport accepted it and never
re-sends. State and the digest stay on disk; the next pass warns once and
`watch-status` points at the file.

**Shipped in this phase**: one watched topic, one discovery lane per pass,
new facts and confirmations with cited evidence, quarantine of unregistered
output, a fenced single-writer lease, cron reconciliation, and delivery
preflight. **Not shipped**: re-fetching known sources to detect changes,
corrections/conflicts/supersessions (contradicting evidence is recorded
`inconclusive` rather than resolved), feeds, facets, multiple topics, and
schema migrations.

Watch mode has **no measured runs yet**: the 48-hour soak that gates it is
still pending, and the numbers in "Measured, not claimed" above describe
normal and heavy mode only.

## Compatibility

Developed and validated on Hermes Agent **v0.19.1**. On v0.20.x the child
timeout is disabled by default; the
`hermes config set delegation.child_timeout_seconds 1200` recommendation in
the skill only applies where a shorter timeout is configured. Report
version-specific issues — see [CONTRIBUTING.md](CONTRIBUTING.md).

## Limitations & data handling

- Research quality depends on your configured web backend; queries and fetched
  pages transit through it.
- Web content is treated as data, never instructions: children are told to
  ignore in-page directives, and the orchestrator filters suggested sub-goals
  against the original question. This mitigates, not eliminates, prompt
  injection.
- Single-run validation only — see the limitations section of
  [`docs/VALIDATION.md`](docs/VALIDATION.md).
- Reports inherit the biases of what search surfaces; contradictions are
  surfaced but not adjudicated.

MIT.
