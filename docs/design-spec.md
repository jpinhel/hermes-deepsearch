# Deepsearch — skill Hermes de recherche profonde (design)

**Date :** 2026-08-21
**Statut :** approuvé en dialogue, en attente de relecture spec
**Cible :** skill Hermes native, opensourçable, calquée sur l'architecture Tongyi DeepResearch

## 1. Objectif

Doter Hermes Agent (v0.19.1) d'une capacité "deepsearch" comparable aux modes deep research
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

**`delegate_task` EST le workspace markovien.** Hermes ne peut pas réécrire l'historique
d'une conversation, mais chaque enfant délégué démarre avec un contexte vierge construit
uniquement de `goal + context`. En passant à l'enfant exactement `(question, résumé du
rapport courant, sous-objectif)`, on obtient la propriété de Markov par construction.
Le parent ne voit jamais une page web brute : son contexte est une série de digests
compressés. Les pages brutes vivent et meurent dans le contexte jetable des enfants.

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
     - checklist de sous-objectifs traçables (statut ✅ couvert / 🔶 partiel / ❌ vide)
     - rapport évolutif (vide au départ)
     - journal des rounds
  boucle (min 2 rounds, cap 5) :
  1. lit workspace.md → choisit 1-2 sous-objectifs ❌/🔶
  2. delegate_task(leaf) — context = question + résumé rapport + sous-objectif entier
     + URLs déjà visitées (depuis sources.md)
     enfant : 1 web_search + ≤3 web_extract → append sources.md → digest structuré
  3. parent fusionne le digest dans workspace.md, met à jour la checklist
  4. test d'arrêt : checklist couverte ET saturation (digests majoritairement
     "confirmations redondantes") → sortie ; sinon round suivant
  5. écrit report.md depuis le rapport évolutif + sources.md
```

Anti-modes-d'échec SearchSwarm :
- un enfant = un sous-objectif ENTIER, jamais un micro-gap (anti sur-granulation) ;
- l'enfant reçoit résumé du rapport + URLs visitées (anti contexte-insuffisant,
  anti re-fetch) ;
- format de digest imposé (agrégation mécanique) :

```
NOUVEAUX FINDINGS : …        (avec [n] refs vers sources.md)
CONFIRMATIONS REDONDANTES : …
CONTRADICTIONS : …           (source A dit X, source B dit Y)
SOUS-OBJECTIFS SUGGÉRÉS : …
```

### 4.3 Heavy mode (opt-in)

Déclencheurs : "deepsearch heavy", "recherche approfondie", ou demande explicite.
Le parent charge `references/heavy-mode.md` via `skill_view` — jamais en contexte sinon.

1. Parent décompose la question en 3 **angles** (perspectives — ex. empirique / critique /
   prospectif — adaptées à la question ; PAS un simple découpage en sous-sujets).
2. `delegate_task` batch : 3 enfants leaf **parallèles**. Chacun mène sa mini-boucle
   search→extract dans son contexte isolé, écrit `explorer-<i>.md` (rapport compressé +
   refs), append `sources.md`, retourne un digest ≤3 000 tokens. Chaque explorateur
   connaît les angles des deux autres (une ligne chacun) pour ne pas converger.
3. Parent synthétise les 3 rapports compressés en `report.md` — jamais les traces brutes
   (= Heavy Mode Tongyi).

### 4.4 Artefacts

```
deepsearch-runs/<slug>/
  workspace.md      # question + checklist + rapport évolutif + journal rounds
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
| Enfants par round | 1-2 | 3 parallèles |
| Digest enfant | ≤ 1 500 tokens | ≤ 3 000 tokens |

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

1. Run normal, question bornée factuelle → converge en ≤ 3 rounds ; `report.md` avec
   ≥ 5 sources `[n]` ; claims majeurs traçables dans `sources.md`.
2. Run normal, question contestée → section Contradictions non vide.
3. Run heavy → 3 `explorer-<i>.md` réellement distincts ; synthèse citant les trois.
4. Mesure token : run normal vs même question posée à Hermes nu (`web_search` en boucle) ;
   le design doit gagner sur les questions profondes — constat honnête si non.
5. Anti-duplication : sur un run heavy, aucune URL fetchée deux fois dans `sources.md`.

## 8. Décisions actées en dialogue

- Approche B retenue (markovien + heavy opt-in) ; A (mono-boucle) devient le fallback
  gracieux ; C (critique adversariale) explicitement différée — YAGNI.
- Zéro dépendance : condition de l'opensource.
- Pas de port des 16 étapes hyperresearch (~$60-120/run, deux copies à maintenir).
- Emplacement du repo de dev : à trancher au moment du plan d'implémentation
  (`hermes-skills/deepsearch/` dans ce repo vs repo dédié).
