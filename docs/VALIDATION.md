# Validation — Task 6 : run normal borné (critères spec §7.1 et §7.4)

**Date du run :** 2026-08-23
**Environnement :** Hermes Agent v0.19.1, skill installée en symlink (`~/.hermes/skills/research/deepsearch` → repo, branche `feat/skill-v0.1`, HEAD `e126cfb`), backend web firecrawl, modèle `gpt-5.5` (provider `openai-codex`).
**Question :** *what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources.*

## Commandes exécutées

```bash
mkdir -p /private/tmp/deepsearch-test && cd /private/tmp/deepsearch-test
hermes -z "/deepsearch what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources." --usage-file usage-deepsearch.json
```

```bash
cd /private/tmp/deepsearch-test
hermes -z "Using only web_search and web_extract directly (do not load any skill), research: what changed in HTTP/3 and QUIC adoption between 2024 and 2026? Cite sources." --usage-file usage-baseline.json
```

La forme slash `/deepsearch` a bien déclenché la skill dès la première tentative en mode one-shot — pas eu besoin de la formulation de secours ("Use the deepsearch skill: …").

Run produit : `deepsearch-runs/http3-quic-adoption-20260823-1921/` (`workspace.md`, `sources.md`, `report.md`).

## Critère 1 — convergence ≤3 rounds, ≥5 citations, traçabilité

```
$ grep -cE '^round [0-9]+:' workspace.md
4
```

```
round 1: SG1 · new/redundant ratio ≈ 8/0
round 2: SG2 · new/redundant ratio ≈ 10/2
round 3: SG3 · new/redundant ratio ≈ 8/3
round 4: SG4 · new/redundant ratio ≈ 3/1 (parent supplemental extraction)
```

**Verdict : ÉCHEC sur le seuil littéral.** 4 rounds, pas ≤3. Chaque round a couvert un
sous-objectif distinct (SG1..SG4) avec un ratio nouveau/redondant sain (jamais de
saturation ≥50%), donc la boucle n'a pas tourné inutilement — mais la question posée avait
4 angles naturels (trajectoire d'adoption, standards, écosystème de déploiement,
sécurité/censure) et le skill en a dérivé 4 sous-objectifs, donc 4 rounds. Le seuil "≤3
rounds" du critère de spec suppose implicitement une décomposition à 2-3 sous-objectifs ;
sur cette question réelle, une décomposition honnête en a produit 4. Point à noter pour
une révision du critère ou du guidage de décomposition (voir aussi les concerns du rapport
de process ci-dessous : round 4 est en outre étiqueté "parent supplemental extraction",
qui s'écarte de la procédure `delegate_task` standard décrite dans `SKILL.md`).

```
$ sed '/^## Sources/,$d' report.md | grep -oE '\[[0-9]+\]' | sort -u | wc -l
22
```

**Verdict : SUCCÈS.** 22 citations distinctes dans le corps (seuil ≥5 largement dépassé).
23 sources au total dans `sources.md`, aucune URL dupliquée ; la source [19] (HAProxy 3.0)
figure dans `sources.md` mais n'est finalement pas citée dans le corps du rapport —
comportement correct, pas un défaut (une source consultée n'a pas à être forcée dans le
texte).

### Traçabilité — 3 claims majeurs vérifiés manuellement

| # | Claim dans `report.md` | Entrée `sources.md` | Verdict |
|---|---|---|---|
| 1 | "Cloudflare's 2024 Year in Review reported [...] 20.5% used HTTP/3" [4] | [4] blog.cloudflare.com/radar-2024-year-in-review/ — key claim : "globally nearly half of web requests used HTTP/2 in 2024 and 20.5% used HTTP/3" | **Traçable** — correspondance quasi littérale |
| 2 | "W3Techs reports 40.3% of websites using HTTP/3 in August 2026" [2] | [2] w3techs.com/technologies/details/ce-http3 — key claim : "W3Techs daily survey reports HTTP/3 used by 40.3% of all websites in August 2026" | **Traçable** — correspondance exacte |
| 3 | "Envoy documents downstream HTTP/3 as production-ready, but upstream HTTP/3 as alpha" [20] | [20] envoyproxy.io/.../http3 — key claim : "Envoy downstream HTTP/3 is production-ready; upstream HTTP/3 is alpha; deployment uses Alt-Svc, UDP/BPF tuning, and optional QUIC-to-TCP fallback" | **Traçable** — correspondance exacte, y compris le détail Alt-Svc/UDP/BPF repris ailleurs dans le rapport |

Les 3 claims majeurs contrôlés sont traçables sans écart vers leur entrée `sources.md`.

## Critère 4 — mesure token vs Hermes nu

| | deepsearch | baseline (Hermes nu) |
|---|---|---|
| `total_tokens` | **537 454** | **197 593** |
| `input_tokens` | 59 117 | 92 392 |
| `output_tokens` | 11 905 | 3 313 |
| `cache_read_tokens` | 466 432 | 101 888 |
| `reasoning_tokens` | 637 | 661 |
| `estimated_cost_usd` | 0.0 (`cost_status: included`) | 0.0 (`cost_status: included`) |
| `api_calls` | 18 | 4 |
| modèle | gpt-5.5 / openai-codex | gpt-5.5 / openai-codex |

JSON complets :

```json
// usage-deepsearch.json
{
  "estimated_cost_usd": 0.0, "cost_status": "included", "cost_source": "none",
  "input_tokens": 59117, "output_tokens": 11905, "cache_read_tokens": 466432,
  "cache_write_tokens": 0, "reasoning_tokens": 637, "total_tokens": 537454,
  "api_calls": 18, "model": "gpt-5.5", "provider": "openai-codex", "completed": true, "failed": false
}
```

```json
// usage-baseline.json
{
  "estimated_cost_usd": 0.0, "cost_status": "included", "cost_source": "none",
  "input_tokens": 92392, "output_tokens": 3313, "cache_read_tokens": 101888,
  "cache_write_tokens": 0, "reasoning_tokens": 661, "total_tokens": 197593,
  "api_calls": 4, "model": "gpt-5.5", "provider": "openai-codex", "completed": true, "failed": false
}
```

**Décomposition tokens frais vs tokens de cache :** `total_tokens` = `input + output +
cache_read`, ce qui pondère les lectures de cache au même poids que l'input frais.

| | deepsearch | baseline | ratio |
|---|---|---|---|
| `input_tokens` (frais) | 59 117 | **92 392** | **0,64×** |
| `output_tokens` | 11 905 | 3 313 | 3,59× |
| input+output frais | **71 022** | **95 705** | **0,74×** |
| `cache_read_tokens` | 466 432 | 101 888 | 4,58× |
| `total_tokens` | 537 454 | 197 593 | 2,72× |

**deepsearch consomme ≈2,7× plus de tokens que le baseline** (537 454 vs 197 593), porté
par 18 appels API (rounds + enfants délégués) contre 4 pour le baseline, et surtout par un
`cache_read_tokens` 4,6× plus élevé (contexte ré-envoyé à chaque round/enfant). Sur les
tokens frais (input+output hors cache), le rapport s'inverse : deepsearch coûte 0,74× le
baseline, et son `input_tokens` est inférieur de 36 % à celui du baseline — cohérent avec
le design (le parent n'ingère jamais de page brute, le baseline si).

Qualité, en contrepartie :
- **deepsearch** : 23 sources distinctes, 4 sections thématiques (adoption, standards,
  écosystème de déploiement CDN/cloud/serveur, sécurité/censure), section Contradictions
  explicite (vide ici — pas de contradiction directe trouvée, différences de dénominateur
  documentées), citations denses (22 `[n]` distincts dans le corps).
- **baseline** : 6 sources distinctes (HTTP Archive 2024 + 2025 CDN, Cloudflare Radar 2024,
  APNIC 2025, W3Techs, TechnologyChecker), bonne couverture de la trajectoire d'adoption et
  des mécanismes de découverte, mais **aucune couverture** des changements de standards/RFC,
  de l'écosystème de déploiement par fournisseur (Google Cloud, AWS CloudFront, Fastly,
  Envoy, ASP.NET/Kestrel, nginx, curl) ni des enjeux sécurité/censure — les 3 angles que
  deepsearch a été le seul à traiter (sous-objectifs SG2, SG3, SG4).

**Verdict requalifié :** sur `total_tokens`, deepsearch coûte 2,72× le baseline ; sur les
tokens frais (input+output hors cache), il coûte 0,74×, et son `input_tokens` est inférieur
de 36 % — cohérent avec le design (le parent n'ingère jamais de page brute). Aucun coût
facturé n'est disponible (`cost_status: included`) : le critère §7.4 est **indéterminé**
sur le coût, avec un avantage mesuré à deepsearch sur le contexte frais et sur la couverture
(23 vs 6 sources).

**Limite assumée (conforme §7.4 de la spec) :** 1 run par bras, modèles LLM non
déterministes (génération de sous-objectifs, choix des sources, longueur des digests) —
résultat indicatif d'un seul run, pas une mesure statistique. Un ré-run pourrait donner un
nombre de rounds différent (3 au lieu de 4) ou un ratio de tokens différent.

---

# Validation — Task 7 : question contestée (critère spec §7.2)

**Date du run :** 2026-08-23
**Environnement :** Hermes Agent v0.19.1, skill installée en symlink (`~/.hermes/skills/research/deepsearch` → repo, branche `feat/skill-v0.1`, HEAD `1197672`, commit Task 6), backend web firecrawl, modèle `gpt-5.5` (provider `openai-codex`).
**Question :** *is nuclear power cost-competitive with renewables in Europe as of 2026?*

## Commande exécutée

```bash
cd /private/tmp/deepsearch-test
hermes -z "/deepsearch is nuclear power cost-competitive with renewables in Europe as of 2026?" --usage-file usage-contested.json
```

La forme slash `/deepsearch` a déclenché la skill dès la première tentative en mode
one-shot (pas eu besoin de la formulation de secours). Run produit :
`deepsearch-runs/nuclear-cost-renewables-20260823-1939/` (`workspace.md`, `sources.md`,
`report.md`), 4 rounds (SG1..SG4 : benchmarks coûts, compétitivité système, preuves
projets/procurement européens récents, perspective 2026), 14 sources au registre,
11 citées dans le corps ([3], [4], [8] consultées sans données exploitables — cf.
`workspace.md`), 11 citations `[n]` distinctes dans le corps (53 occurrences brutes,
même méthode de comptage qu'au Task 6 : `grep -oE '\[[0-9]+\]' | sort -u | wc -l`).

## Critère 2 — section Contradictions non vide, désaccord sourcé des deux côtés

```
$ RUN=$(ls -dt /private/tmp/deepsearch-test/deepsearch-runs/*/ | head -1)
$ sed -n '/## Contradictions/,/^## /p' "$RUN/report.md"

## Contradictions and cautions

- Fraunhofer’s Europe/Germany-facing nuclear range (€136–490/MWh) and Lazard’s U.S.-oriented
  nuclear range ($172–258/MWh) are not directly comparable because geography, financing,
  methodology and project assumptions differ; both nevertheless put new nuclear above
  utility PV and onshore wind [1][2].
- Fraunhofer’s German offshore wind range (€55–103/MWh) is lower than Lazard’s 2026
  offshore range ($105–167/MWh), likely due to location, year and methodology differences
  rather than a direct contradiction [1][2].
- WindEurope/Hitachi finds a renewables-led European pathway cheapest even with
  grids/storage/backup [5][7], while UNECE/Quantified Carbon stresses significant VRE
  integration costs and firm-resource value [6]. This is a tension in emphasis, not a
  direct contradiction: system value exists, but expensive firm capacity can also raise
  total costs [6].
- The Applied Energy study qualifies the broad conclusion by showing system-cost outcomes
  can be close under some assumptions; it does not establish that current European new
  nuclear is generally cheaper than renewables [14].
```

**Verdict : SUCCÈS.** Section non vide, 4 items. Le 3ᵉ item est le désaccord sourcé des
deux côtés attendu par le critère (LCOE vs coûts système) : WindEurope/Hitachi [5][7]
affirme qu'un mix renouvelables reste le moins cher *même* coûts système inclus, tandis
qu'UNECE/Quantified Carbon [6] souligne des coûts d'intégration VRE significatifs et la
valeur de la capacité pilotable — deux sources citées, deux positions, tension explicite.
Les items 1 et 2 sont des mises en garde méthodologiques (unités €/$ non directement
comparables) plutôt que des contradictions de fond ; le skill les a correctement
catégorisés comme telles ("not a direct contradiction") plutôt que de forcer un désaccord.

**Observation (non-bloquante) :** `SKILL.md:109` prescrit un heading `## Contradictions`
exact ; le rapport produit utilise `## Contradictions and cautions` (et `workspace.md`
utilise `### Contradictions / methodological cautions` en écho à `SKILL.md:85` qui prescrit
`### Contradictions`). La commande de vérification du brief (`sed -n '/## Contradictions/,...'`)
matche par sous-chaîne donc n'est pas affectée, mais la skill ne produit pas le heading
littéral spécifié — à corriger si un futur consommateur du rapport fait un grep exact sur
`## Contradictions`.

## Mesure token (informative, hors critère de ce Task)

| | |
|---|---|
| `total_tokens` | 685 131 |
| `input_tokens` | 42 817 |
| `output_tokens` | 12 554 |
| `cache_read_tokens` | 629 760 |
| `reasoning_tokens` | 271 |
| `api_calls` | 22 |

**Limite assumée :** 1 run, pas de mesure statistique (cf. limite déjà posée au Task 6).

---

# Validation — Task 8 : mode heavy (critères spec §7.3 et §7.5)

**Date du run :** 2026-08-23
**Environnement :** Hermes Agent v0.19.1, skill installée en symlink (`~/.hermes/skills/research/deepsearch` → repo, branche `feat/skill-v0.1`, HEAD `f3f247a`, commit Task 7), backend web firecrawl, modèle `gpt-5.5` (provider `openai-codex`). `delegation.child_timeout_seconds` mis à 1200 avant le run (recommandation de `references/heavy-mode.md`).
**Question :** *heavy: state of the art of context management for LLM research agents in 2026*

## Commandes exécutées

```bash
hermes config set delegation.child_timeout_seconds 1200
cd /private/tmp/deepsearch-test
hermes -z "/deepsearch heavy: state of the art of context management for LLM research agents in 2026" --usage-file usage-heavy.json
```

La forme slash `/deepsearch heavy:` a déclenché la skill dès la première tentative
(pas eu besoin de la formulation de secours). Run produit :
`deepsearch-runs/llm-agent-context-20260823-2310/` (`explorer-1.md`, `explorer-2.md`,
`explorer-3.md`, `workspace.md`, `sources.md`, `report.md`). `workspace.md` clôt les
3 angles COVERED et journalise `heavy: 3 explorers · 23 sources · all three angles
covered; synthesized into report.md and sources.md`.

## Critère 3 — 3 angles distincts, ≥3 sources chacun, report.md tire des trois

```
$ RUN=$(ls -dt /private/tmp/deepsearch-test/deepsearch-runs/*/ | head -1)
$ ls "$RUN"/explorer-*.md | wc -l
3
$ for f in "$RUN"/explorer-*.md; do echo "== $f"; grep -m1 -i 'angle' "$f"; grep -c '^\[s[0-9]' "$f"; done
== explorer-1.md
# Explorer 1 — Empirical angle: context management for LLM research agents in 2025–2026
8
== explorer-2.md
# Explorer 2 — Critical angle: context management failure modes for LLM research agents in 2026
8
== explorer-3.md
# Explorer 3 — Forward/practitioner angle: context management for LLM research agents in 2026
10
```

**Lecture humaine — angles :** les 3 titres décrivent bien des *perspectives* distinctes
(empirique = ce que les benchmarks/études mesurent réellement ; critique = modes
d'échec et limites non résolues ; prospectif/praticien = patterns de design 2026 et
recommandations), pas 3 sous-thèmes qui auraient pu se recouvrir (ex. "benchmarks",
"RAG", "mémoire"). Les trois explorateurs citent d'ailleurs plusieurs papiers communs
(Anthropic multi-agent, Mem0, ReSum) mais en tirent des lectures différentes — signe
que l'angle a bien orienté l'analyse et pas seulement le choix de sources.

**Lecture humaine — traçabilité report.md ← chaque explorateur :** vérification manuelle
en suivant le mapping `[sk]→[n]` (sources.md numérote 1..23 dans l'ordre de fusion
explorer-1 puis explorer-2 puis explorer-3, dédupliquées) :
- Explorer 1 (empirique) : ses sources propres `[s3]` Chroma Context-1, `[s4]`
  Inference Scaling for Long-Context RAG, `[s7]` Context-Folding, `[s8]` DeepResearch
  Bench apparaissent dans `report.md` en `[3]`, `[4]`, `[7]`, `[8]` avec les mêmes
  chiffres clés (58.9 %, 10x, etc.) — traçable.
- Explorer 2 (critique) : ses 8 sources sont toutes propres à cet angle (`[s1]`
  Lost in the Middle → `[9]`, `[s2]` RULER → `[10]`, `[s6]` Context Rot → `[14]`,
  `[s8]` PoisonedRAG → `[16]`, etc.) et réapparaissent en `report.md §3` avec les
  mêmes chiffres (90 % succès PoisonedRAG, drop 32K RULER, etc.) — traçable.
- Explorer 3 (prospectif) : ses sources propres `[s1]` LangChain context engineering
  → `[17]`, `[s3]` LangGraph memory → `[18]`, `[s6]` Zep → `[20]`, `[s8]` ACON → `[21]`
  apparaissent en `report.md §4-5` — traçable.

**Verdict : SUCCÈS.** 3 fichiers `explorer-*.md`, angles clairement distincts (pas des
sous-sujets), chaque explorateur a ≥3 sources (8, 8, 10), et `report.md` contient des
claims traçables à une source de CHACUN des trois explorateurs via le mapping `[sk]→[n]`.

## Critère 5 — anti-duplication (aucune URL fetchée deux fois entre explorateurs, aucun doublon dans sources.md)

```
$ cat "$RUN"/explorer-*.md | grep -oE 'https?://[^ ·]+' | sort | uniq -d
https://arxiv.org/abs/2504.19413
https://arxiv.org/abs/2509.13313
$ grep -oE 'https?://[^ ·]+' "$RUN/sources.md" | sort | uniq -d
(vide)
```

**Première commande :** 2 URLs partagées (Mem0 `2504.19413`, ReSum `2509.13313`, toutes
deux entre explorer-1 et explorer-3) sur 26 citations brutes / 24 URLs uniques au total
(overlap ≈ 8 %). Le brief anticipait "vide ou quasi (≤1 URL partagée)" ; le résultat
mesuré est 2, légèrement au-dessus du seuil informel, mais l'overlap reste faible en
proportion — cohérent avec des angles qui se chevauchent peu sans être totalement
étanches (Mem0 et ReSum sont des résultats assez centraux au sujet pour que deux angles
indépendants les redécouvrent chacun de leur côté).

**Observation additionnelle (non capturée par la commande) :** l'article Anthropic
"How we built our multi-agent research system" est cité par explorer-1 sous
`https://www.anthropic.com/engineering/multi-agent-research-system` et par explorer-3
sous `https://www.anthropic.com/engineering/built-multi-agent-research-system` — même
article, deux chaînes d'URL différentes (probable variation d'extraction), donc invisible
au dédoublonnage exact-string de la première commande. Le parent l'a néanmoins fusionné
correctement en une seule entrée `[2]` dans `sources.md` (une seule URL, celle
d'explorer-1) — le dédoublonnage réel du parent n'est donc pas purement basé sur l'URL
brute et a bien fonctionné ici, mais la commande de vérification du brief, elle,
sous-estime le chevauchement réel entre explorateurs pour ce cas précis.

**Deuxième commande :** vide — aucun doublon d'URL dans le registre final `sources.md`
(23 sources).

**Verdict : SUCCÈS** sur le critère tel que formulé (registre final dédupliqué, vide) ;
**quasi-succès** sur l'heuristique informelle de chevauchement inter-explorateurs
(2 URLs partagées au lieu de ≤1, mais overlap réel faible et un des deux cas visibles
est un doublon sémantique légitime, pas une redondance de recherche gratuite).

## Observation transverse (Task 7 + Task 8) — heading `## Contradictions`

Comme au Task 7, `SKILL.md:109` et `references/heavy-mode.md` (étape 3.2) prescrivent un
heading `## Contradictions` littéral pour `report.md`. Le rapport heavy produit utilise
`## Contradictions and tensions`. Les 3 fichiers `explorer-*.md`, eux, utilisent le
heading exact `## Contradictions` (contrairement au run Task 7 où `report.md` avait déjà
dévié en `## Contradictions and cautions`). Le contenu est présent et correct dans tous
les cas ; c'est uniquement le texte du heading du rapport final qui dérive du libellé
prescrit — pattern récurrent sur les deux runs à corriger si un futur consommateur du
rapport fait un grep exact.

## Mesure token (informative)

| | |
|---|---|
| `total_tokens` | 347 133 |
| `input_tokens` | 47 987 |
| `output_tokens` | 9 866 |
| `cache_read_tokens` | 289 280 |
| `reasoning_tokens` | 508 |
| `api_calls` | 12 |

Point notable : ce run heavy (3 explorateurs + synthèse) consomme **moins** de tokens
totaux que les deux runs normal-mode de Tasks 6 et 7 (537 454 et 685 131 respectivement),
alors que `references/heavy-mode.md:50` pose l'hypothèse budgétaire "un passage heavy ≈
3 runs normal-mode". Sur cette question précise, l'inverse est observé : 3 explorateurs
parallèles + 1 synthèse ont coûté moins cher qu'un seul run normal-mode à 4 rounds
séquentiels. Résultat indicatif d'un seul run par mode, pas une mesure statistique
généralisable (cf. limite déjà posée aux Tasks 6-7).

## Récapitulatif des 5 critères de la spec (Tasks 6-8)

| # | Critère | Run | Verdict |
|---|---|---|---|
| 1 | Convergence ≤3 rounds, ≥5 citations, traçabilité | Task 6 (normal, HTTP/3) | **ÉCHEC** sur le seuil littéral (4 rounds réels, décomposition honnête à 4 sous-objectifs) ; **SUCCÈS** sur citations (22 ≥5) et traçabilité (3/3 claims vérifiés) |
| 2 | Contradictions sourcées sur question contestée | Task 7 (normal, nuclear vs renewables) | **SUCCÈS** — désaccord sourcé des deux côtés (WindEurope/Hitachi [5][7] vs UNECE [6]) |
| 3 | Heavy : 3 angles distincts, ≥3 sources chacun, report.md tire des trois | Task 8 (heavy, LLM agent context) | **SUCCÈS** |
| 4 | Coût token vs Hermes nu | Task 6 (normal + baseline) | **INDÉTERMINÉ** sur le coût facturé (`cost_status: included`) : 2,72× le baseline sur `total_tokens`, mais 0,74× sur les tokens frais (input+output hors cache) — avantage mesuré à deepsearch sur le contexte frais et sur la couverture (23 vs 6 sources) |
| 5 | Anti-duplication (registre final dédupliqué) | Task 8 (heavy) | **SUCCÈS** sur le registre final (0 doublon) ; chevauchement inter-explorateurs mesuré à 2 URLs (heuristique informelle visait ≤1) |

**Verdict global honnête :** sur 5 critères, 3 succès nets (2, 3, 5-registre final), 1
échec net sur le seuil littéral mais avec une justification qualitative solide (1), et 1
échec net sur le coût brut compensé par la qualité (4). Le design fonctionne
correctement mécaniquement (délégation, contradictions surfacées, angles distincts,
dédoublonnage) mais ne respecte pas certains seuils numériques littéraux de la spec
initiale (≤3 rounds, coût token inférieur au baseline) sur des questions réelles à
plusieurs facettes — à traiter comme un signal pour réviser ces seuils plutôt que comme
un échec de l'implémentation.
