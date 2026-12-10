#!/usr/bin/env bash
# Configures a GitHub repository for the loop. Requires: gh auth login, run from the repo clone.
set -euo pipefail

echo "Secrets (input is hidden):"
gh secret set SEARCHAPI_API_KEY
# Claude authentication: ONE of the two.
#  - Pro/Max subscription: run `claude setup-token` on your machine, then paste the token here
#  - Console credits:      replace with `gh secret set ANTHROPIC_API_KEY`
gh secret set CLAUDE_CODE_OAUTH_TOKEN

echo "Variables (kill switches + settings):"
gh variable set LOOP_ENABLED --body "true"          # global kill switch
gh variable set DIAGNOSIS_ENABLED --body "true"     # LLM-only kill switch
gh variable set DIAGNOSIS_MODEL --body "claude-sonnet-5-5"
gh variable set DIAGNOSIS_BUDGET_USD --body "0.50"  # cap per diagnosis
gh variable set RUN_BUDGET_USD --body "1.00"        # total Claude cap per run
gh variable set SEARCHAPI_PRICE_PER_SEARCH --body "0.004"  # Developer plan: $40 / 10,000 searches
gh variable set CLAUDE_CODE_VERSION --body "2.1.337"

echo "Labels:"
gh label create loop-anomaly --color B60205 --description "Opened by the SearchApi loop" --force
for c in api_contract_change parsing_regression empty_or_degraded_results transport_error monitor_false_positive unknown; do
  gh label create "verdict:$c" --color 0E8A16 --description "Human verdict -> eval case" --force
done

cat <<'MSG'
Manual step (once):
  Settings > Actions > General > Workflow permissions:
    tick "Allow GitHub Actions to create and approve pull requests" (needed by capture-eval).
Stop the loop:         gh variable set LOOP_ENABLED --body false
Stop the LLM only:     gh variable set DIAGNOSIS_ENABLED --body false
Demo without credits:  gh workflow run searchapi-loop -f fixtures=tests/fixtures/broken
MSG
