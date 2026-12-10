#!/usr/bin/env bash
# Configure un dépôt GitHub pour la loop. Prérequis : gh auth login, être dans le clone du dépôt.
set -euo pipefail

echo "Secrets (saisie masquée) :"
gh secret set SEARCHAPI_API_KEY
# Authentification Claude : UNE des deux.
#  - abonnement Pro/Max : lancer `claude setup-token` sur ta machine, puis coller le jeton ici
#  - crédits Console    : remplacer par `gh secret set ANTHROPIC_API_KEY`
gh secret set CLAUDE_CODE_OAUTH_TOKEN

echo "Variables (kill switches + réglages) :"
gh variable set LOOP_ENABLED --body "true"          # kill switch global
gh variable set DIAGNOSIS_ENABLED --body "true"     # kill switch du LLM seul
gh variable set DIAGNOSIS_MODEL --body "claude-sonnet-5-5"
gh variable set DIAGNOSIS_BUDGET_USD --body "0.50"  # plafond par diagnostic
gh variable set RUN_BUDGET_USD --body "1.00"        # plafond Claude cumulé par run
gh variable set SEARCHAPI_PRICE_PER_SEARCH --body "0.004"  # plan Developer : 40 $ / 10 000 recherches
gh variable set CLAUDE_CODE_VERSION --body "2.1.337"

echo "Labels :"
gh label create loop-anomaly --color B60205 --description "Ouverte par la loop SearchApi" --force
for c in api_contract_change parsing_regression empty_or_degraded_results transport_error monitor_false_positive unknown; do
  gh label create "verdict:$c" --color 0E8A16 --description "Verdict humain -> cas d'eval" --force
done

cat <<'MSG'
À faire à la main (une fois) :
  Settings > Actions > General > Workflow permissions :
    cocher "Allow GitHub Actions to create and approve pull requests" (pour capture-eval).
Couper la loop :   gh variable set LOOP_ENABLED --body false
Couper le LLM :    gh variable set DIAGNOSIS_ENABLED --body false
Démo sans crédit : gh workflow run searchapi-loop -f fixtures=tests/fixtures/broken
MSG
