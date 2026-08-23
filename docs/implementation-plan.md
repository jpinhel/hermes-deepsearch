# Deepsearch Hermes Skill — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Skill Hermes native `deepsearch` — recherche web profonde à coût token borné (boucle markovienne par délégation + heavy mode opt-in), publiable en opensource.

**Architecture:** Le parent orchestre via `delegate_task` : chaque enfant leaf reçoit exactement `(question, résumé du rapport, sous-objectif)` — propriété de Markov par construction, le parent ne voit jamais une page brute. Workspace sur fichiers (`workspace.md`/`sources.md`/`report.md`). Heavy mode = 3 explorateurs parallèles + synthèse depuis rapports compressés.

**Tech Stack:** Markdown pur (skill Hermes), tools natifs Hermes (`web_search`, `web_extract`, `delegate_task`, fichiers). Zéro script, zéro dépendance.

**Spec:** `docs/design-spec.md` (ce repo)

## Global Constraints

- Repo de dev : `~/Documents/workspace/perso/hermes-deepsearch` (nouveau, dédié, MIT).
- **Contenu de la skill en anglais** (cible opensource) ; docs de pilotage en français restent dans homelab.
- Zéro dépendance : uniquement tools Hermes natifs. Aucun binaire, aucune API key supplémentaire.
- Doit marcher sur config Hermes stock : `max_spawn_depth=1`, `max_concurrent_children=3`, enfants `role=leaf` uniquement.
- Frontmatter Hermes exact : `name: deepsearch`, `version: 0.1.0`, `license: MIT`, `metadata.hermes.tags: [research, deep-research, web, delegation]`.
- Budgets (spec §5) : normal = rounds min 2 / cap 5, 3 extracts/enfant, digest ≤1500 tokens ; heavy = 3 explorateurs, 8 extracts, rapport compressé ≤3000 tokens.
- Checklist plafonnée à 8 sous-objectifs. Contradictions jamais silencieusement supprimées.
- Heavy mode : chargé depuis `references/heavy-mode.md` UNIQUEMENT sur demande explicite.
- En heavy, les explorateurs n'écrivent PAS dans `sources.md` (course en append) : sources dans leur `explorer-<i>.md`, le parent fusionne/dédoublonne/renumérote.
- Install locale : symlink `~/.hermes/skills/research/deepsearch` → racine du repo.
- SKILL.md suit les sections canoniques Hermes (CONTRIBUTING.md) : When to Use / Procedure / Pitfalls / Verification. `references/` chargées via `skill_view(name, path)` (progressive disclosure tier 2), jamais par chemin absolu.
- Pas de bundle : toute skill installée est déjà un slash command `/deepsearch`.
- Fichiers écrits SANS BOM UTF-8 (un BOM en tête fait ignorer silencieusement le frontmatter).

---

### Task 1: Bootstrap du repo dédié

**Files:**
- Create: `~/Documents/workspace/perso/hermes-deepsearch/` (git init)
- Create: `LICENSE` (MIT), `.gitignore`

**Interfaces:**
- Produces: repo racine = future racine de la skill (SKILL.md à la racine, `references/` à côté — structure exigée par le layout `~/.hermes/skills/<category>/<skill>/`).

- [ ] **Step 1: Vérifier le repo (déjà initialisé avec docs/)**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git log --oneline -1   # commit initial : spec + plan
mkdir -p references
```

- [ ] **Step 2: LICENSE MIT + .gitignore**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
cat > LICENSE <<'EOF'
MIT License

Copyright (c) 2026 Jeremy Pinhel

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
EOF
printf 'deepsearch-runs/\n.DS_Store\n' > .gitignore
```

- [ ] **Step 3: Vérifier**

Run: `ls ~/Documents/workspace/perso/hermes-deepsearch` → attend `LICENSE  docs  references` (+ `.gitignore`).

- [ ] **Step 4: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add -A && git commit -m "chore: add MIT license and gitignore"
```

---

### Task 2: `references/explorer-brief.md` — contrat enfant

**Files:**
- Create: `references/explorer-brief.md`

**Interfaces:**
- Produces: bloc `CHILD BRIEF` que le parent inline verbatim dans le `context` de chaque `delegate_task`. Placeholders consommés par Task 3 (normal) et Task 4 (heavy, avec overrides) : `<question>`, `<run-dir>`, `<n0>`, `<visited-urls>`, `<extract-cap>`, `<digest-cap>`, `<sources-instruction>`.

- [ ] **Step 1: Écrire le fichier**

Contenu exact de `references/explorer-brief.md` :

````markdown
# Explorer brief

Parent-side instructions. Loaded ONCE at workspace bootstrap via
`skill_view("deepsearch", "references/explorer-brief.md")`. For every
`delegate_task` call, inline the CHILD BRIEF block below into the child's
`context`, replacing every `<placeholder>`.

Placeholder semantics:
- `<question>`: the user's research question, verbatim.
- `<run-dir>`: absolute path of `deepsearch-runs/<slug>/`.
- `<n0>`: next free source number (count existing `[n]` entries in sources.md + 1).
- `<visited-urls>`: newline list of every URL already in sources.md (or "none yet").
- `<extract-cap>`: 3 in normal mode, 8 in heavy mode.
- `<digest-cap>`: 1500 tokens in normal mode, 3000 in heavy mode.
- `<sources-instruction>`: normal mode → "Append each source you use to
  `<run-dir>/sources.md`, one line each: `[n] URL · title · accessed YYYY-MM-DD ·
  key claims (1-2 lines)`. Number from [<n0>]." ; heavy mode → the override
  defined in references/heavy-mode.md.

--- CHILD BRIEF (inline verbatim, placeholders filled) ---
You are a focused research subagent. Main research question: <question>

Your budget: 1 web_search (2 if the first returns nothing usable) and up to
<extract-cap> web_extract calls. Spend them on the most load-bearing sources.

Rules:
- NEVER fetch a URL on this already-visited list: <visited-urls>
- Prefer primary sources (papers, official docs, original announcements) over
  commentary when both surface.
- <sources-instruction>
- Facts you assert must be traceable: attach [n] refs to every finding.

Return ONLY this digest (max <digest-cap> tokens, no preamble):
NEW FINDINGS: bullets, each carrying its [n] refs
REDUNDANT CONFIRMATIONS: claims already present in the report summary you were given
CONTRADICTIONS: "source [a] says X, source [b] says Y" — only real conflicts
SUGGESTED SUB-GOALS: 0-3, only if clearly required to answer the main question
--- END CHILD BRIEF ---
````

- [ ] **Step 2: Vérifier la cohérence des placeholders**

Run: `grep -o '<[a-z-]*>' ~/Documents/workspace/perso/hermes-deepsearch/references/explorer-brief.md | sort -u`
Expected: exactement les 7 placeholders listés dans Interfaces (+ `<slug>` dans le texte descriptif, toléré).

- [ ] **Step 3: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add references/explorer-brief.md && git commit -m "feat: explorer brief (child contract, structured digest)"
```

---

### Task 3: `SKILL.md` — boucle normale

**Files:**
- Create: `SKILL.md` (racine du repo)

**Interfaces:**
- Consumes: bloc CHILD BRIEF + placeholders de Task 2.
- Produces: workspace layout (`workspace.md`, `sources.md`, `report.md`) et règles de terminaison que Task 4 (heavy) et Tasks 6-8 (validation) référencent. Statuts checklist : `EMPTY | PARTIAL | COVERED`.

- [ ] **Step 1: Écrire le fichier**

Contenu exact de `SKILL.md` :

````markdown
---
name: deepsearch
description: "Use for any question needing multi-step web research: 'research X', 'deepsearch X', 'compare X and Y', state-of-the-art reviews, or whenever a single web_search would be superficial. Runs a Markovian delegation loop producing a cited report at bounded token cost. Heavy mode (3 parallel explorers) only on explicit request."
version: 0.1.0
author: Jeremy Pinhel
license: MIT
metadata:
  hermes:
    tags: [research, deep-research, web, delegation]
    related_skills: [research-workflows]
    requires_toolsets: [web]
---

# Deepsearch — Markovian deep research

Multi-round web research with bounded context cost. You (the orchestrator)
never read a raw web page: focused subagents fetch and compress; you merge
their digests into an evolving report on disk. Each delegation carries exactly
(question, current report summary, one sub-goal) — the Markov property by
construction (architecture after Tongyi DeepResearch, arXiv 2510.24701).

## When to use

- "research X", "deepsearch X", comparisons, state-of-the-art reviews.
- Any question where one web_search would give a superficial answer.
- NOT for single-fact lookups — use web_search directly.

## Modes

- **normal** (default): sequential delegation rounds. Everything below.
- **heavy**: 3 parallel explorers + synthesis. ONLY when the user explicitly
  asks ("heavy", "exhaustive", "approfondi"). At that moment — not before —
  load it with `skill_view("deepsearch", "references/heavy-mode.md")` and
  follow it instead of the round procedure below.
- **fallback**: if delegate_task is not available in your toolset, run the
  loop yourself: same workspace files, same budgets (3 extracts per round),
  same termination rules. Write findings to the workspace after EVERY extract
  and keep only the workspace summary in mind — do not accumulate raw pages.

## Workspace bootstrap

1. Slug: 3-5 lowercase hyphenated words from the question.
2. Create `deepsearch-runs/<slug>/` in the working directory.
3. Load `skill_view("deepsearch", "references/explorer-brief.md")` ONCE. You
   will inline its CHILD BRIEF block (placeholders filled) into every child's
   `context`.
4. Write `workspace.md`:

```
# Deepsearch: <question verbatim>
Started: <YYYY-MM-DD>

## Checklist
- [ ] SG1: <verifiable sub-goal> (EMPTY)
- [ ] SG2: ... (EMPTY)
```

Derive 3-6 sub-goals from the question — each one verifiable ("covered means
we can state X with sources"), together they answer the whole question. Hard
cap 8 for the entire run, suggestions included.

```
## Evolving report
(empty — grows every round; this becomes report.md)

## Round log
```

5. Write `sources.md` with the header line `# Sources`.

## Round procedure (min 2 rounds, hard cap 5)

1. Read `workspace.md`. Pick 1-2 sub-goals with status EMPTY or PARTIAL.
2. For each picked sub-goal, one `delegate_task` (role=leaf):
   - goal: "Research this sub-goal, return the structured digest defined in
     your brief: <sub-goal text>"
   - context: the CHILD BRIEF from explorer-brief.md with placeholders filled
     (normal-mode values: extract-cap 3, digest-cap 1500, sources-instruction
     = append to sources.md) + a 5-10 line summary of the Evolving report.
3. Merge each digest into `workspace.md`:
   - NEW FINDINGS → integrate into Evolving report, keep the [n] citations.
   - CONTRADICTIONS → record under a `### Contradictions` heading inside the
     Evolving report. Never drop or silently resolve them.
   - SUGGESTED SUB-GOALS → append to Checklist ONLY if they serve the original
     question and the 8-cap allows.
   - Update sub-goal statuses: EMPTY → PARTIAL → COVERED.
4. Append one line to Round log:
   `round N: SGx,SGy · new/redundant ratio ≈ X/Y`.
5. Termination test (evaluated only after round 2):
   - STOP if every sub-goal is COVERED,
   - or if this round's digests were ≥50% redundant confirmations
     (evidence saturation),
   - or at round 5 (hard cap).
   Otherwise loop.

## Final report

Write `deepsearch-runs/<slug>/report.md`:
- Title + 3-6 sentence executive summary.
- Body organized by the checklist's sub-goals (merge small ones).
- Every major claim carries its [n] citation.
- `## Contradictions` section if any were recorded.
- `## Sources` section: copy of sources.md entries.

Answer the user with the executive summary + the report path.

## Budgets

| | normal | heavy |
|---|---|---|
| Parent rounds | min 2, cap 5 | 1 |
| web_extract per child | 3 | 8 per explorer |
| Children per round | 1-2 | 3 parallel |
| Child digest | ≤1500 tokens | ≤3000 tokens |

User can modulate: "quick" → cap 2 rounds; "heavy/exhaustive" → heavy mode.

## Pitfalls

- Delegating micro-gaps instead of whole sub-goals → coordination overhead
  dwarfs the research (over-granulation). One child = one full sub-goal.
- Forgetting the visited-URL list in a child's context → duplicate fetches,
  wasted tokens.
- Stopping after round 1 because "it looks answered" → premature termination;
  minimum 2 rounds is a rule, not a suggestion.
- Letting suggested sub-goals inflate the checklist past 8 → runaway scope.
- Smoothing over contradictions in the final report → they are signal;
  keep the section.

## Verification

- `report.md` exists, ≥5 distinct [n] citations, every major claim traceable
  to a sources.md entry.
- Checklist statuses in workspace.md are all COVERED (or the stop reason is
  logged in Round log).
- No URL appears twice in sources.md.

## Config notes

Works on stock Hermes config (max_spawn_depth=1, max_concurrent_children=3).
Before a heavy run, if `delegation.child_timeout_seconds` < 1200, tell the
user once: `hermes config set delegation.child_timeout_seconds 1200`
(recommended, not blocking).
````

- [ ] **Step 2: Vérifier le frontmatter YAML**

Run:
```bash
python3 -c "
import yaml, pathlib
t = pathlib.Path('/Users/jeremypinhel/Documents/workspace/perso/hermes-deepsearch/SKILL.md').read_text()
fm = yaml.safe_load(t.split('---')[1])
assert fm['name'] == 'deepsearch' and fm['version'] == '0.1.0' and fm['license'] == 'MIT'
assert fm['metadata']['hermes']['tags'] == ['research', 'deep-research', 'web', 'delegation']
assert fm['metadata']['hermes']['requires_toolsets'] == ['web']
assert not t.startswith('\ufeff'), 'BOM would silently kill the frontmatter'
print('frontmatter OK')
"
```
Expected: `frontmatter OK`.

- [ ] **Step 3: Vérifier la cohérence interne**

Run: `grep -c 'references/explorer-brief.md\|references/heavy-mode.md' ~/Documents/workspace/perso/hermes-deepsearch/SKILL.md`
Expected: ≥ 3 (les deux références citées ; heavy-mode chargé au moment de l'usage seulement).

- [ ] **Step 4: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add SKILL.md && git commit -m "feat: SKILL.md — Markovian delegation loop (normal mode)"
```

---

### Task 4: `references/heavy-mode.md`

**Files:**
- Create: `references/heavy-mode.md`

**Interfaces:**
- Consumes: CHILD BRIEF (Task 2), workspace layout et budgets (Task 3).
- Produces: fichiers `explorer-1.md`, `explorer-2.md`, `explorer-3.md` (référencés par Task 8), sources locales numérotées `[i.k]` renumérotées par le parent en `[n]` dans `sources.md`.

- [ ] **Step 1: Écrire le fichier**

Contenu exact de `references/heavy-mode.md` :

````markdown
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

## 2. One delegate_task call, tasks = [3 leaf tasks]

Each task's context = CHILD BRIEF (from `skill_view("deepsearch",
"references/explorer-brief.md")`) with heavy overrides, plus:
- its angle, stated in 2-3 sentences;
- the two OTHER angles in one line each, prefixed "DO NOT cover:";
- `<extract-cap>` = 8, `<digest-cap>` = 3000;
- `<sources-instruction>` override — heavy explorers MUST NOT write to
  sources.md (parallel append race). Instead:
  "Write your full compressed report (≤3000 tokens) to
  `<run-dir>/explorer-<i>.md`: your angle, your findings with local citations
  [<i>.1], [<i>.2]..., a `## Contradictions` section, and a terminal
  `## Sources` list `[<i>.k] URL · title · accessed date · key claims`.
  Your returned digest is ONLY your report's executive summary (≤500 tokens)."

## 3. Synthesis (you, the parent)

Read the three explorer-<i>.md files — never their conversation traces.
1. Merge their `## Sources` lists into `sources.md`: dedupe by URL, renumber
   sequentially [1..n], keep a mapping `[i.k] → [n]`.
2. Write report.md integrating the three angles, rewriting citations via the
   mapping. Surface inter-explorer contradictions in `## Contradictions` —
   disagreement between angles is signal, never noise to smooth over.
3. The report must draw on all three explorers. If one produced nothing
   usable, say so explicitly in the report rather than papering over it.

## 4. Budget guard

One heavy pass ≈ 3 normal runs. Do not chain heavy passes: if the synthesis
reveals a hole, fill it with ONE normal-mode round (SKILL.md procedure), not
another heavy pass.
````

- [ ] **Step 2: Vérifier la cohérence avec SKILL.md**

Run: `grep -o '8 per explorer\|≤3000\|3 parallel' ~/Documents/workspace/perso/hermes-deepsearch/SKILL.md ~/Documents/workspace/perso/hermes-deepsearch/references/heavy-mode.md | sort | uniq -c`
Expected: budgets identiques des deux côtés (8 extracts, 3000 tokens, 3 parallèles).

- [ ] **Step 3: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add references/heavy-mode.md && git commit -m "feat: heavy mode — 3 parallel explorers + synthesis"
```

---

### Task 5: README + install symlink

**Files:**
- Create: `README.md`
- Create (hors repo): symlink `~/.hermes/skills/research/deepsearch`

**Interfaces:**
- Produces: skill visible par Hermes ; prérequis des Tasks 6-8.

- [ ] **Step 1: Écrire README.md**

````markdown
# deepsearch — Hermes Agent skill

Deep web research for [Hermes Agent](https://github.com/NousResearch/hermes-agent)
at bounded token cost. Markovian delegation loop (after
[Tongyi DeepResearch](https://arxiv.org/abs/2510.24701)): the orchestrator
never reads a raw web page — isolated subagents fetch and compress, the
orchestrator merges structured digests into an evolving on-disk report.

## Install

```bash
git clone https://github.com/jpinhel/hermes-deepsearch \
  ~/.hermes/skills/research/deepsearch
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
- `docs/design-spec.md` — full design rationale and sources.

MIT.
````

- [ ] **Step 2: Créer le symlink et vérifier la découverte**

```bash
mkdir -p ~/.hermes/skills/research
ln -sfn ~/Documents/workspace/perso/hermes-deepsearch ~/.hermes/skills/research/deepsearch
hermes skills list 2>&1 | grep -i deepsearch
```
Expected: la skill apparaît dans la liste. Si `hermes skills list` ne montre pas les skills locales, vérifier avec `ls -l ~/.hermes/skills/research/deepsearch/SKILL.md`.

- [ ] **Step 3: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add README.md && git commit -m "docs: README (install, use, design map)"
```

---

### Task 6: Validation — run normal borné (critères spec 1 + 4)

**Files:**
- Create: `docs/VALIDATION.md` (résultats)

**Interfaces:**
- Consumes: skill installée (Task 5).
- Produces: mesures token baseline vs deepsearch, consignées dans `docs/VALIDATION.md`.

- [ ] **Step 1: Run deepsearch normal**

```bash
mkdir -p /private/tmp/deepsearch-test && cd /private/tmp/deepsearch-test
hermes chat -q "deepsearch: what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources." --usage-file usage-deepsearch.json
```

- [ ] **Step 2: Vérifier critère 1**

```bash
cd /private/tmp/deepsearch-test
RUN=$(ls -d deepsearch-runs/*/ | head -1)
grep -c 'round' "$RUN/workspace.md"            # ≤ 3 rounds attendus
grep -oE '\[[0-9]+\]' "$RUN/report.md" | sort -u | wc -l   # ≥ 5 sources
```
Expected: convergence ≤ 3 rounds, ≥ 5 citations distinctes, chaque claim majeur du report traçable dans sources.md (lecture manuelle rapide).

- [ ] **Step 3: Run baseline (Hermes nu)**

```bash
cd /private/tmp/deepsearch-test
hermes chat -q "Using only web_search and web_extract directly (do not use any skill), research: what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources." --usage-file usage-baseline.json
```

- [ ] **Step 4: Comparer (critère 4) et consigner**

Comparer les totaux des deux `usage-*.json` ET la qualité (nombre de sources, profondeur). Consigner honnêtement dans `docs/VALIDATION.md` du repo : tokens deepsearch vs baseline, verdict. Si le design ne gagne pas, le dire — c'est une donnée, pas un échec du plan.

- [ ] **Step 5: Commit**

```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add docs/VALIDATION.md && git commit -m "test: normal-mode validation (bounded question + token baseline)"
```

---

### Task 7: Validation — question contestée (critère spec 2)

**Files:**
- Modify: `docs/VALIDATION.md`

- [ ] **Step 1: Run**

```bash
cd /private/tmp/deepsearch-test
hermes chat -q "deepsearch: is nuclear power cost-competitive with renewables in Europe as of 2026?" --usage-file usage-contested.json
```

- [ ] **Step 2: Vérifier critère 2**

```bash
RUN=$(ls -dt /private/tmp/deepsearch-test/deepsearch-runs/*/ | head -1)
sed -n '/## Contradictions/,/^## /p' "$RUN/report.md"
```
Expected: section Contradictions **non vide** (LCOE vs coûts système, au moins un désaccord sourcé des deux côtés).

- [ ] **Step 3: Consigner + commit**

Ajouter le résultat à `docs/VALIDATION.md`, puis :
```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add docs/VALIDATION.md && git commit -m "test: contested-question validation (contradictions surfaced)"
```

---

### Task 8: Validation — heavy mode (critères spec 3 + 5)

**Files:**
- Modify: `docs/VALIDATION.md`

- [ ] **Step 1: Config timeout recommandée**

```bash
hermes config set delegation.child_timeout_seconds 1200
```

- [ ] **Step 2: Run heavy**

```bash
cd /private/tmp/deepsearch-test
hermes chat -q "deepsearch heavy: state of the art of context management for LLM research agents in 2026" --usage-file usage-heavy.json
```

- [ ] **Step 3: Vérifier critère 3 (angles distincts)**

```bash
RUN=$(ls -dt /private/tmp/deepsearch-test/deepsearch-runs/*/ | head -1)
ls "$RUN"/explorer-*.md | wc -l          # = 3
head -5 "$RUN"/explorer-*.md             # 3 angles réellement différents
grep -c 'explorer' "$RUN/report.md"      # la synthèse cite les trois
```

- [ ] **Step 4: Vérifier critère 5 (anti-duplication)**

```bash
grep -oE 'https?://[^ ·]+' "$RUN/sources.md" | sort | uniq -d
```
Expected: sortie vide (aucune URL en double après fusion/dédup du parent).

- [ ] **Step 5: Consigner + commit final**

Compléter `docs/VALIDATION.md` (les 5 critères, verdicts, coûts mesurés), puis :
```bash
cd ~/Documents/workspace/perso/hermes-deepsearch
git add docs/VALIDATION.md && git commit -m "test: heavy-mode validation (distinct angles, source dedup)"
```

---

## Self-review (fait à l'écriture du plan)

- **Couverture spec :** §4.1→Tasks 2-4, §4.2→Task 3, §4.3→Task 4, §4.4→Tasks 3-4, §5→Global Constraints + Task 3, §6→Tasks 1+5, §7 critères 1-5→Tasks 6-8. Écart assumé vs spec : `skill_view` remplacé par lecture fichier (`references/` n'est pas une skill autonome) ; publication clawhub différée (spec §6, hors scope v0.1.0).
- **Placeholders :** aucun TBD ; les `<placeholder>` du CHILD BRIEF sont l'interface documentée, pas des trous de plan.
- **Cohérence types/noms :** statuts `EMPTY|PARTIAL|COVERED`, budgets 3/8 extracts et 1500/3000 tokens, numérotation `[n]` vs `[i.k]` — identiques entre Tasks 2, 3, 4 et les greps de vérification.
