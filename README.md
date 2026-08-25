# deepsearch — Hermes Agent skill

Deep web research for [Hermes Agent](https://github.com/NousResearch/hermes-agent)
with bounded orchestrator context: the orchestrator never ingests a raw page.
Markovian delegation loop (after
[Tongyi DeepResearch](https://arxiv.org/abs/2510.24701)): the orchestrator
never reads a raw web page — isolated subagents fetch and compress, the
orchestrator merges structured digests into an evolving on-disk report.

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

## Design

- `SKILL.md` — normal loop: checklist-driven sub-goals, structured digests
  (new / redundant / contradictions / suggestions), evidence-aware stop
  (min 2 rounds, saturation signal, hard cap 5).
- `references/explorer-brief.md` — the child contract.
- `references/heavy-mode.md` — loaded only when heavy is requested.
- `docs/design-spec.md` — full design rationale; `docs/bibliography.md` —
  the papers behind each design choice.

MIT.
