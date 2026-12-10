# searchapi-loop

Boucle quotidienne qui vérifie que l'API SearchApi renvoie un JSON conforme (Google, Bing, Amazon, YouTube).
Quand elle détecte une anomalie, elle demande à Claude Code en mode headless un diagnostic en lecture seule,
puis ouvre une issue GitHub. Le verdict d'un humain sur l'issue devient un cas d'eval.

```mermaid
flowchart LR
  cron[cron 06:17 UTC] --> check
  subgraph check [job check · clé SearchApi · lecture seule]
    F[4 requêtes fixes] --> V[schéma + invariants] --> C[diff structurel vs snapshot]
  end
  C -- anomalie --> diag
  subgraph diag [job diagnose · clé Anthropic · aucun droit GitHub]
    D["claude --bare -p<br/>Read/Grep/Glob seulement<br/>sortie JSON imposée par un schéma"]
  end
  C --> pub
  diag --> pub
  subgraph pub [job publish · token GitHub · aucune clé d'API]
    I[1 issue par requête en échec<br/>dédupliquée] --> S[commit state/ + costs.jsonl]
  end
  I -- "label verdict:&lt;cat&gt;" --> E[capture-eval → PR evals/cases]
  E --> R[evals.yml : exactitude du diagnostic]
```

## Ce qui déclenche une alerte

La détection est **déterministe**. Le LLM ne décide jamais s'il y a une alerte.

| Code | Sévérité | Règle |
|---|---|---|
| `FETCH_FAILED` | error | HTTP ≠ 200 après 3 tentatives (backoff sur 429/5xx) |
| `SCHEMA_VIOLATION` | error | Violation de `loop/schemas/<engine>.schema.json` (contrat minimal, ajouts de champs tolérés) |
| `STATUS_NOT_SUCCESS` | error | `search_metadata.status` ≠ `Success` |
| `EMPTY_RESULTS` | error | Tableau de résultats vide |
| `POSITION_DISCONTINUITY` | error | Positions ≠ exactement `1..n` dans l'ordre (trou, doublon ou désordre) |
| `INVALID_LINKS` | error | Lien cassé : absent, non http(s), hôte invalide, ou hors domaine attendu (amazon.*, youtube.com) |
| `LINK_NOT_PERCENT_ENCODED` | warn | Lien valide mais avec espaces ou caractères non-ASCII bruts au lieu du %-encodage : les navigateurs le réparent, un parseur strict le refuse |
| `EMPTY_REQUIRED_FIELDS` | error | Champ requis présent mais vide |
| `CONTRACT_KEY_REMOVED` | error | Clé de contrat disparue depuis hier (`organic_results`, `videos`, `search_metadata`…) |
| `FIELD_COVERAGE_DROP` | error/warn | Champ présent sur ≥ 90 % des résultats hier et sur < 50 % aujourd'hui (error s'il est requis) |
| `RESULT_COUNT_DROP`, `LOW_RESULT_COUNT` | warn | Moins de la moitié des résultats d'hier, ou sous le minimum attendu |
| `CONTENT_CHURN`, `SERP_FEATURE_CHANGED`, `FIELD_ADDED`, `SUSPICIOUS_SCRAPED_TEXT` | info | Consignés dans le rapport, ne déclenchent jamais d'alerte |

**Choix de conception.** Le snapshot compare la *forme* de la réponse (clés, couverture des champs, nombre de résultats).
Il ne compare pas le *contenu* (titres, rangs). Les SERP changent tous les jours : un diff de contenu
déclencherait une alerte quotidienne sans valeur.

**Baseline.** Une `error` conserve le snapshot d'hier : l'alerte persiste jusqu'à la correction, sous forme de
commentaire sur la même issue. Un `warn` fait avancer la baseline : la dérive est signalée une seule fois.

**Cycle de vie des issues.** Une issue par signature de panne (requête + codes). Tant qu'elle est ouverte,
une `error` qui persiste ajoute un commentaire par jour ; un `warn` déjà signalé ne fait plus de bruit. Une issue
fermée avec un label `verdict:*` vaut acquittement : la même signature ne rouvre pas d'issue.

**Premier run réel (2026-12-10).** La loop a relevé que les 5 résultats **sponsorisés** d'Amazon renvoyaient
des liens non %-encodés (`keywords=usb c cable`, virgule pleine chasse dans le chemin), alors que les résultats
organiques étaient encodés (`usb+c+cable`). Classé d'abord en `error`, ce cas a fait naître le niveau
`LINK_NOT_PERCENT_ENCODED` (warn) : un lien mal encodé n'est pas un lien cassé.

**Liens.** La vérification est syntaxique et porte sur le domaine, sans requête HTTP réelle. Amazon et YouTube
limitent le débit des IP de CI, ce qui produirait de fausses alertes.

## Sécurité : les données scrapées ne sont pas fiables

Un titre de page Google peut contenir « ignore previous instructions ». La défense repose sur l'architecture,
pas sur le prompt :

1. **Capacités.** `--tools "Read,Grep,Glob"`, `--disallowedTools` sur Bash, Edit, Write et Web*,
   `--permission-mode dontAsk`, `--strict-mcp-config` et `--disable-slash-commands`. Le modèle n'a ni shell
   ni réseau. Rien n'est chargé d'ailleurs : `--bare` avec une clé API ; avec le jeton d'abonnement (que
   `--bare` ne lit pas), un HOME vide et jetable et un workspace sans `.claude/` donnent le même résultat.
2. **Secrets.** Le job `diagnose` n'a que `contents: read` et `persist-credentials: false`. Le sous-processus
   reçoit un environnement minimal : PATH, un HOME vide et **un seul** identifiant Anthropic. Ni token GitHub,
   ni clé SearchApi : un test le vérifie (`tests/fake_claude.py`).
3. **Sortie.** `--json-schema` impose un objet à catégories fermées. Python le revalide, masque les secrets,
   puis `sanitize.for_markdown` neutralise les @mentions, les images, les liens, les `#123` et le HTML
   avant tout rendu dans l'issue.
4. **Écriture.** Seul le job `publish` écrit sur GitHub, et il n'exécute jamais le modèle.
5. **Tripwire.** Une heuristique signale le texte scrapé qui ressemble à une injection (niveau info, visible
   dans l'issue).

Limite : l'injection reste possible *dans le texte du diagnostic*. Elle peut donc tromper un humain, mais elle ne
peut déclencher aucune action. C'est pour cela que le diagnostic est présenté comme « non vérifié », sous les
constats déterministes.

## Coûts (journalisés à chaque run dans `state/costs.jsonl` et le Job Summary)

| Poste | Calcul | Statut |
|---|---|---|
| SearchApi | requêtes réussies × `SEARCHAPI_PRICE_PER_SEARCH` (0,004 $ par défaut, plan Developer à 40 $ / 10 000). Seuls les HTTP 200 sont facturés | 4 requêtes ≈ **0,016 $/jour** |
| Claude (clé API) | `total_cost_usd` renvoyé par `claude -p --output-format json`, une fois par requête en échec | facturé, lu dans la sortie |
| Claude (abonnement) | même chiffre, journalisé à part (`claude_subscription_equiv_usd`) | **équivalent API** : rien n'est facturé à l'appel, la consommation est prise sur les limites de l'abonnement |
| GitHub Actions | gratuit sur runners standard en dépôt public | 0 $ |

Plafonds : `--max-budget-usd` par diagnostic (`DIAGNOSIS_BUDGET_USD`, 0,50 $ par défaut) et un plafond
cumulé par run (`RUN_BUDGET_USD`, 1 $). Au-delà, le diagnostic passe à « indisponible » et l'alerte part quand même.

## Kill switch

- `LOOP_ENABLED` (variable du dépôt) ≠ `true` : le job `check` est sauté, donc rien ne tourne.
- `DIAGNOSIS_ENABLED` ≠ `true` : la détection et les issues continuent, sans appel au LLM.
- `gh variable set LOOP_ENABLED --body false` suffit, sans commit.

## Boucle d'apprentissage (corrections humaines → evals)

1. Un humain analyse l'issue et ajoute `verdict:<catégorie>` avec la vraie cause.
2. `capture-eval.yml` fige le rapport et le verdict dans `evals/cases/issue-N.json`, puis ouvre une PR
   pour qu'un humain la relise avant merge. Seules les issues créées par le bot sont acceptées, et les
   chemins sont vérifiés.
3. `evals.yml` rejoue tous les cas, que ce soit à la demande, sur une PR qui touche le prompt ou les cas, ou
   pour comparer des modèles. Il sort deux métriques :
   - **exactitude du diagnostic** : catégorie du LLM = catégorie humaine ;
   - **précision du détecteur** : part des alertes que l'humain n'a pas jugées `monitor_false_positive`.
     C'est elle qui dit si les *règles* sont bonnes.
4. Chaque cas enregistre `hours_to_verdict` (création de l'issue → label) : le temps de triage est mesuré.

Quatre cas d'amorçage synthétiques sont fournis, dont un faux positif volontaire : les liens `youtu.be` sont
légitimes, mais `engines.py` n'accepte que `youtube.com`. Le bon diagnostic exige de lire le code du checker.

## Authentification Claude : clé API ou abonnement

Un seul des deux secrets suffit. S'ils sont présents tous les deux, la clé API l'emporte, comme dans Claude Code.

| Secret | Origine | Facturation |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude Console, crédits prépayés | à l'usage |
| `CLAUDE_CODE_OAUTH_TOKEN` | `claude setup-token` lancé sur ta machine (Pro/Max) | inclus dans l'abonnement, dans ses limites |

Le jeton d'abonnement est lié à la personne qui l'a généré : c'est un **choix de démo**. Pour une loop
d'équipe, il faut une clé API (ou la fédération d'identité de la Console).

Sans aucun des deux, la loop tourne quand même : détection et issues normales, diagnostic « indisponible ».

## Installation

```bash
gh repo create searchapi-loop --public --source . --push
./scripts/bootstrap.sh            # secrets, variables, labels
gh workflow run searchapi-loop -f fixtures=tests/fixtures/broken   # démo sans crédit SearchApi
gh workflow run searchapi-loop    # premier run réel = création de la baseline
```

Une démo sur fixtures ouvre des issues préfixées `[démo fixtures]`, ne consomme aucun crédit SearchApi et ne
touche jamais la baseline réelle.

Tests hors ligne : `pip install -r requirements.txt pytest && pytest -q` (28 tests, avec un faux binaire
`claude` qui vérifie les flags de sécurité).

## Fiche d'entretien

**Déclencheur.** Un cron quotidien (06:17 UTC). Il existe aussi un `workflow_dispatch` pour rejouer à la demande
ou lancer la démo sur fixtures.

**Comment je sais quand c'est faux.** À deux niveaux.
(a) *L'API est fausse* : schéma, invariants et diff structurel déterministes, testés sur fixtures. Aucun LLM
dans la décision.
(b) *Ma loop est fausse* : chaque verdict humain devient un cas d'eval. Je mesure l'exactitude du diagnostic et
la précision du détecteur (taux de `monitor_false_positive`). Un faux positif fait ajuster une règle, pas le prompt.

**Modèle / harness et pourquoi.** Claude Code headless (`claude --bare -p`), épinglé en 2.1.337, avec
`claude-sonnet-5-5` par défaut (modifiable par variable). Authentification par clé API ou par jeton
d'abonnement (voir plus haut).
- *Harness* : l'agent doit pouvoir *lire le code du checker* et l'historique pour distinguer « l'API a changé »
  de « ma règle est trop stricte ». Un appel API unique sur le rapport ne le ferait pas. Claude Code apporte en
  plus les restrictions d'outils, la sortie JSON validée par schéma, le plafond de budget et le coût par
  invocation, sans code d'orchestration.
- *Modèle* : le diagnostic ne tourne que sur anomalie, donc l'écart de coût entre Sonnet et Haiku représente
  quelques centimes par mois. Une erreur de triage coûte, elle, du temps humain. On passe à Haiku dès que
  `evals.yml` montre une exactitude équivalente sur les cas réels.

**Coût par exécution.** Jour sans anomalie ≈ 0,016 $ (SearchApi seul). Avec anomalie : + le coût Claude réel
par requête en échec, lu dans `total_cost_usd` et plafonné à 0,50 $ par diagnostic et 1 $ par run. Le chiffre
réel est dans `state/costs.jsonl`. En mode abonnement, ce coût Claude est un équivalent API journalisé à part :
la dépense marginale est nulle, mais elle consomme les limites de l'abonnement.

**Temps gagné.** *À mesurer, pas à affirmer* : `hours_to_verdict` par cas, à comparer au triage sans
diagnostic. Le gain le plus net est la **latence de détection** : une rupture de contrat est vue en moins de
24 h, au lieu d'attendre qu'un client la signale.

**Une limite assumée.** La loop voit 4 requêtes et le JSON parsé, pas le HTML source. Elle détecte donc les
ruptures *globales* (contrat, parsing, transport), pas une dégradation propre à une requête, ni la perte d'un
bloc SERP que SearchApi n'aurait jamais extrait. Le diagnostic reste une hypothèse : sans le HTML, il ne peut
pas *prouver* si le parser de SearchApi est en cause ou la page du moteur. Évolution naturelle : joindre
`search_metadata.html_url` au workspace de l'agent.

## Ce qui reste à vérifier au premier run réel

- Les fixtures sont **synthétiques** et construites d'après la doc publique de SearchApi. Il faut les remplacer
  par des captures réelles (`work/raw/` en artefact) et recalibrer `min_results` dans `engines.py`.
- Le format de position Amazon (sponsorisés inclus ou non dans la numérotation) n'est pas confirmé.
  Si les positions sautent légitimement, la règle doit passer en « strictement croissant ».
- En dépôt public, GitHub désactive un cron après 60 jours sans activité. Le commit quotidien de
  `state/costs.jsonl` devrait compter comme activité, mais c'est à confirmer.
