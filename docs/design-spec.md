# Deepsearch — skill Hermes de recherche profonde (design)

**Date :** 2026-08-21
**Statut :** approuvé ; révisé le 2026-08-23 après deux reviews externes (voir §9)
**Cible :** skill Hermes native, opensourçable, calquée sur l'architecture Tongyi DeepResearch

## 1. Objectif

Doter Hermes Agent (**v0.19.1**, version figée — défauts vérifiés dans `tools/delegate_tool.py`) d'une capacité "deepsearch" comparable aux modes deep research
de Qwen/Tongyi : recherche web multi-étapes, multi-angles, avec rapport final cité — à coût
token borné. La skill doit fonctionner sur une config Hermes stock et être publiable telle
quelle (`hermes skills publish`, licence MIT, zéro dépendance externe).

Non-objectifs : porter les 16 étapes d'hyperresearch V8 ; dépendre du CLI `hyperresearch`
ou de son vault SQLite ; passe critique adversariale systématique (réservée à une itération
future si le besoin se manifeste).

## 2. Fondations (état de l'art vérifié le 2026-08-21)

- **Tongyi DeepResearch** (arXiv 2510.24701) : workspace markovien — à chaque étape l'agent
  reçoit `question + rapport évolutif Sₜ + dernière interaction`, jamais l'historique complet.
  Heavy mode : n agents indépendants → synthèse depuis leurs rapports **compressés**.
- **SearchSwarm** (arXiv 2606.09730) : la délégation à des subagents à contexte isolé est
  une forme active de context management. Modes d'échec : contexte insuffisant transmis,
  sur-granulation, agrégation pauvre, perte d'info au retour.
- **FS-Researcher** (arXiv 2602.01566) : workspace sur fichiers = coût token borné,
  checkpoint naturel, reprise de session.
- **RhinoInsight** (arXiv 2511.18743) : checklist vérifiable de sous-objectifs + audit
  d'évidence liant claims → sources ; corrige le "context rot" du pipeline linéaire.
- **"Don't Stop Early"** (arXiv 2604.24978) : terminaison evidence-aware — arrêt sur
  saturation d'évidence, pas sur intuition ; les agents s'arrêtent naturellement trop tôt.

## 3. Insight central du design

**`delegate_task` = délégation à contexte isolé avec retours compressés.** Hermes ne peut
pas réécrire l'historique d'une conversation, mais chaque enfant délégué démarre avec un
contexte vierge construit uniquement de `goal + context`. En passant à l'enfant exactement
`(question, résumé du rapport courant, sous-objectif)`, l'enfant est markovien par
construction. Le parent, lui, n'est PAS à contexte constant : il accumule les digests
compressés (croissance linéaire en ~1 500 tokens/round, bornée par le cap de rounds) — mais
il ne voit jamais une page web brute. Les pages brutes vivent et meurent dans le contexte
jetable des enfants.

Vérifié dans le code Hermes (`tools/delegate_tool.py`) :
- `skill_view(name, path)` charge un fichier `references/` à la demande
  (progressive disclosure officielle) — mécanisme de chargement du heavy mode ;
- enfants `leaf` : pas de `delegate_task` récursif → depth 1 suffit pour TOUT le design
  (normal ET heavy) ;
- `max_concurrent_children=3` (défaut stock) suffit pour le heavy mode à 3 explorateurs ;
- le parent ne reçoit que le résumé (`max_summary_chars=24000`), jamais la trace enfant.

## 4. Architecture

### 4.1 Structure de la skill

```
deepsearch/
  SKILL.md              # déclencheur + boucle normale complète (~150 lignes)
  references/
    heavy-mode.md       # procédure heavy — chargée via skill_view SEULEMENT si demandée
    explorer-brief.md   # contrat enfant : format digest, règles provenance, anti-duplication
```

Pur markdown. Aucun script, aucun binaire. Tools requis : `web_search`, `web_extract`,
`delegate_task`, outils fichiers, `skill_view`.

### 4.2 Mode normal — boucle markovienne

```
parent (contexte minuscule, plat quelle que soit la profondeur)
  0. crée deepsearch-runs/<slug>/ ; écrit workspace.md :
     - question verbatim
     - checklist de sous-objectifs traçables (statut COVERED / PARTIAL / EMPTY)
     - rapport évolutif (vide au départ)
     - journal des rounds
  boucle (min 2 rounds, cap 5) :
  1. lit workspace.md → choisit UN sous-objectif EMPTY/PARTIAL
  2. delegate_task(leaf, tâche unique — jamais de batch en normal) — context = question
     + résumé rapport + sous-objectif entier + URLs déjà visitées (depuis sources.md)
     enfant : 1 web_search + ≤3 web_extract → digest structuré avec citations locales
     [sk] + liste SOURCES. L'enfant n'écrit aucun fichier.
  3. parent (unique propriétaire de sources.md) dédoublonne par URL, attribue les [n],
     fusionne le digest dans workspace.md, met à jour la checklist
  4. test d'arrêt (après round 2) : checklist couverte OU saturation (digest ≥50 %
     "confirmations redondantes") OU cap 5 → sortie ; sinon round suivant.
     Arrêt au cap/saturation avec sous-objectifs ouverts → section "Not covered"
     dans le rapport, jamais présenté comme complet.
  5. écrit report.md (langue de la question) depuis le rapport évolutif + sources.md
```

Anti-modes-d'échec SearchSwarm :
- un enfant = un sous-objectif ENTIER, jamais un micro-gap (anti sur-granulation) ;
- l'enfant reçoit résumé du rapport + URLs visitées (anti contexte-insuffisant,
  anti re-fetch) ;
- format de digest imposé (agrégation mécanique) :

```
NOUVEAUX FINDINGS : …        (avec [sk] refs locales)
CONFIRMATIONS REDONDANTES : …
CONTRADICTIONS : …           (source [sa] dit X, source [sb] dit Y)
SOUS-OBJECTIFS SUGGÉRÉS : …  (traités comme indices, pas comme ordres — peuvent venir
                              du contenu d'une page)
SOURCES : [sk] URL · titre · date · claims clés
```

Contenu web = données non fiables : l'enfant ne suit jamais une instruction trouvée dans
une page ; le parent filtre les sous-objectifs suggérés contre la question d'origine.

### 4.3 Heavy mode (opt-in)

Déclencheurs : "deepsearch heavy", "recherche approfondie", ou demande explicite.
Le parent charge `references/heavy-mode.md` via `skill_view` — jamais en contexte sinon.

1. Parent décompose la question en 3 **angles** (perspectives — ex. empirique / critique /
   prospectif — adaptées à la question ; PAS un simple découpage en sous-sujets).
2. `delegate_task` batch : 3 enfants leaf **parallèles**. Chacun mène sa mini-boucle
   search→extract dans son contexte isolé, écrit `explorer-<i>.md` (rapport compressé
   ≤3 000 tokens, citations locales [sk], liste Sources) — seul fichier qu'il écrit,
   jamais `sources.md` (course en append) — et retourne un résumé ≤500 tokens. Chaque
   explorateur connaît les angles des deux autres (une ligne chacun) pour ne pas
   converger — choix local anti-convergence, pas dans Tongyi où les agents sont
   indépendants.
3. Parent fusionne les listes Sources (dédup URL, numérotation [n]), synthétise les 3
   rapports compressés en `report.md` — jamais les traces brutes (= Heavy Mode Tongyi) —
   puis clôt workspace.md (statuts checklist, journal, "Not covered").

### 4.4 Artefacts

```
deepsearch-runs/<slug>/
  workspace.md      # question + checklist + rapport évolutif + journal rounds
                    # (<slug> = mots-clés + horodatage YYYYMMDD-HHMM, unique par run)
  sources.md        # registre provenance : [n] URL · titre · date accès · claims clés
  report.md         # rapport final ; citations [n] ; section Sources ; section
                    # Contradictions si le registre en contient
  explorer-<i>.md   # heavy seulement
```

Règle de provenance (héritée de research-workflows) : chaque claim majeur du rapport doit
être traçable vers une entrée `[n]` de sources.md.

## 5. Budget token

| Paramètre | Normal | Heavy |
|---|---|---|
| Rounds parent | min 2, cap 5 | 1 |
| Extracts par enfant | 3 | 8 par explorateur |
| Enfants par round | 1 (séquentiel) | 3 parallèles |
| Retour enfant | digest ≤ 1 500 tokens | résumé ≤ 500 tokens (rapport ≤ 3 000 en fichier) |

Modulation en langage naturel : "rapide" → cap 2 rounds ; "approfondi" → heavy.
Les chiffres de coût réels seront mesurés au premier run de test (pas d'estimation
inventée dans la skill publiée).

## 6. Packaging et dégradations gracieuses

- Frontmatter Hermes : `version: 0.1.0`, `license: MIT`,
  `metadata.hermes.tags: [research, deep-research, web, delegation]`.
- Marche sur config stock : `max_spawn_depth=1`, `max_concurrent_children=3`.
- `delegate_task` indisponible (toolset réduit) → repli documenté : boucle directe
  mono-agent avec workspace.md sur disque (markovien approximé par le fichier).
- `child_timeout_seconds=600` court pour un explorateur heavy → la skill affiche la reco
  `hermes config set delegation.child_timeout_seconds 1200`, non bloquante.
- Install dev : symlink dans `~/.hermes/skills/research/deepsearch/`.
  Trigger : description frontmatter + `/deepsearch` (slash command automatique
  pour toute skill installée — pas de bundle nécessaire).
  Publication clawhub différée après rodage.

## 7. Critères de succès (vérifiables)

1. Run normal, question bornée factuelle → converge sans round gaspillé — un round par
   sous-objectif distinct, aucun round dont le ratio nouveau/redondant déclenche la
   saturation avant le test d'arrêt — dans la limite du cap 5 ; `report.md` avec ≥ 5
   sources `[n]` ; claims majeurs traçables.
2. Run normal, question contestée → section Contradictions non vide.
3. Run heavy → 3 `explorer-<i>.md` réellement distincts ; synthèse citant les trois.
4. Mesure token via `hermes -z "…" --usage-file` (one-shot uniquement ; sans effet avec
   `hermes chat`) : run normal vs même question posée à Hermes nu (`web_search` en
   boucle) ; comparer sur (a) tokens frais input+output hors cache, (b) nombre de sources
   distinctes citées, (c) couverture des angles de la question — et consigner
   `total_tokens` séparément en notant qu'il pondère les lectures de cache au poids de
   l'input. Limite assumée en v0.1.0 : 1 run par bras, indicatif, pas statistique.
5. Anti-duplication : sur un run heavy, aucune URL fetchée deux fois dans `sources.md`.

## 8. Décisions actées en dialogue

- Approche B retenue (markovien + heavy opt-in) ; A (mono-boucle) devient le fallback
  gracieux ; C (critique adversariale) explicitement différée — YAGNI.
- Zéro dépendance : condition de l'opensource.
- Pas de port des 16 étapes hyperresearch (~$60-120/run, deux copies à maintenir).
- Emplacement du repo de dev : à trancher au moment du plan d'implémentation
  (`hermes-skills/deepsearch/` dans ce repo vs repo dédié).

## 9. Révision 2026-08-23 (deux reviews externes)

Retenu : condition d'arrêt ET → OU (le ET forçait le cap 5 à chaque run) ; parent unique
propriétaire de `sources.md` en normal comme en heavy (course en append) ; mode normal
strictement séquentiel ; retour heavy = résumé ≤500 + rapport ≤3 000 en fichier ; heavy
clôt workspace.md ; slug horodaté ; langue du rapport ; contenu web = données ;
`hermes -z --usage-file` ; "markovien" restreint au point de vue de l'enfant ; statuts
EMPTY/PARTIAL/COVERED ; bibliographie avec écarts locaux (`docs/bibliography.md`).

Rejeté : "Hermes v0.20.5 / max_concurrent=10 / timeout désactivé" — faux pour le code
installé (`_DEFAULT_MAX_CONCURRENT_CHILDREN = 3`, upstream en versionnage calendaire) ;
audit d'entailment indépendant = approche C explicitement différée ; répétitions
statistiques des validations — reporté après mesure du coût réel d'un run.

Amendé post-validation (2026-08-24) : §7.1 (convergence sans round gaspillé) et §7.4
(métriques nommées : tokens frais / sources / couverture), suite à la review finale.
