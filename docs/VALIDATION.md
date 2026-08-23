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

**deepsearch consomme ≈2,7× plus de tokens que le baseline** (537 454 vs 197 593), porté
par 18 appels API (rounds + enfants délégués) contre 4 pour le baseline, et surtout par un
`cache_read_tokens` 4,6× plus élevé (contexte ré-envoyé à chaque round/enfant).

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

**Verdict honnête : le design NE gagne PAS sur le coût token brut** pour cette question —
il coûte 2,7× plus cher que Hermes nu avec `web_search`/`web_extract` en boucle libre. Il
produit en échange un rapport sensiblement plus large en couverture thématique et en nombre
de sources distinctes citées (23 vs 6), avec une structure d'artefact réutilisable
(`workspace.md`/`sources.md`/`report.md`) que le baseline n'a pas. Sur cette question précise,
le compromis n'est pas "deepsearch gagne partout" mais "deepsearch échange du budget token
contre de la largeur de couverture et de la traçabilité structurée" — pas le verdict
qu'annonçait le critère de spec §7.4 ("le design doit gagner sur les questions profondes").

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
projets/procurement européens récents, perspective 2026), 14 sources distinctes,
22 citations `[n]` dans le corps (comptage manuel).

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
