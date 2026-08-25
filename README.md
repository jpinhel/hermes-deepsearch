# deepsearch — Hermes Agent skill

Deep web research for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
A Markovian delegation loop (after
[Tongyi DeepResearch](https://arxiv.org/abs/2510.24701)): the orchestrator
never reads a raw web page — isolated subagents fetch and compress, and the
orchestrator merges their structured digests into an evolving on-disk report,
so its context grows by compressed digests only.

## Install

```bash
git clone https://github.com/<owner>/hermes-deepsearch ~/.hermes/skills/research/deepsearch
```

Until the repo is public, install from a local checkout:

```bash
ln -sfn /path/to/hermes-deepsearch ~/.hermes/skills/research/deepsearch
```

No dependencies beyond a working Hermes web backend (`hermes config get web`).
Works on stock delegation config. Optional, for heavy mode:

```bash
hermes config set delegation.child_timeout_seconds 1200
```

## Use

- `research X` / `deepsearch X` → normal mode: 2-5 sequential rounds,
  cited report in `deepsearch-runs/<slug>/report.md`.
- `deepsearch heavy X` → 3 parallel explorers with distinct angles + synthesis.
- "quick" caps at 2 rounds.

Example:

```
$ hermes
> deepsearch what changed in HTTP/3 and QUIC adoption between 2024 and 2026?
...
Deepsearch complete. 4 rounds, 23 sources.
Full cited report: deepsearch-runs/http3-quic-adoption-20260823-1921/report.md
```

## How it works

The orchestrator derives 3-6 verifiable sub-goals from the question, then
loops: delegate ONE sub-goal per round to a fresh `delegate_task` child
(isolated context), which searches, extracts up to 3 pages, and returns a
structured digest (new findings / redundant confirmations / contradictions /
suggested sub-goals, with local citations). The orchestrator — sole owner of
`sources.md` — dedupes sources, renumbers citations, merges the digest into
an evolving on-disk report, and stops on evidence saturation (min 2 rounds,
hard cap 5). Contradictions between sources are kept and surfaced, never
smoothed over. Heavy mode replaces the checklist with 3 angle-assigned
parallel explorers whose compressed reports are synthesized by the parent.

Files: `SKILL.md` (normal loop), `references/explorer-brief.md` (the child
contract), `references/heavy-mode.md` (loaded only when heavy is requested),
`docs/bibliography.md` (the papers behind each design choice, with local
deviations stated).

## Measured behaviour

Validated on three real runs (bounded factual, contested, heavy) against
Hermes v0.19.1 — single runs, indicative not statistical:

- Contested questions produce a sourced `## Contradictions` section; heavy
  produces 3 genuinely distinct angle reports merged into one registry with
  zero duplicate URLs.
- On fresh tokens (input+output, cache excluded) a run cost 0.74× a
  skill-less `web_search` baseline while citing ~4× the sources; on
  cache-weighted `total_tokens` it cost 2.7× — pick your metric knowingly.
- A heavy pass measured ≈0.65× a normal run in total tokens, not the 3×
  you might expect.

MIT.
