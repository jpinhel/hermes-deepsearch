# Contributing

Issues and PRs welcome — this is a small, opinionated skill; the bar for
inclusion is "serves the research loop" not "could be useful".

- **Bugs / version incompatibilities**: open an issue with your Hermes version
  (`hermes --version`), the command you ran, and the relevant lines of
  `workspace.md` / the run transcript.
- **Changes to SKILL.md or references/**: keep the contracts in sync — the
  CHILD BRIEF placeholders (`explorer-brief.md`), the Budgets table
  (`SKILL.md` ↔ `heavy-mode.md`), and the citation flow (`[sk]` local →
  `[n]` final, parent-owned `sources.md`). CI checks the frontmatter and
  encoding; contract coherence is on you and the reviewer.
- **Validation claims**: any number added to README or docs/VALIDATION.md
  must come from a real measured run (`hermes -z … --usage-file`) with the
  raw JSON quoted.
- Files are UTF-8 **without BOM** (a BOM silently kills the frontmatter).
- English only in shipped files.
