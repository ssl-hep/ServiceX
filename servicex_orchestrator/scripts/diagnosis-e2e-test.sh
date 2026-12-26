#!/usr/bin/env bash
# The diagnosis of a failed lookup end to end on a throwaway Postgres: the real app
# (`flask run`), orchestrator worker and servicex-agent, on a local Temporal dev server,
# with a scripted language model. See tests/e2e/test_diagnosis_e2e.py.
#
# Needs docker (or CONTRACT_PG_HOSTPORT, as in CI) and poetry envs for servicex_app,
# servicex_orchestrator (with the test group) and servicex_agent.
# Usage: servicex_orchestrator/scripts/diagnosis-e2e-test.sh [extra pytest args]
set -euo pipefail

# shellcheck source=throwaway-postgres.sh
source "$(dirname "$0")/throwaway-postgres.sh"

echo "--- migrate and create the orchestrator role"
app flask db upgrade
create_orchestrator_role

echo "--- e2e test"
cd "$ROOT/servicex_orchestrator"
CONTRACT_ADMIN_URL="$ADMIN_URL" CONTRACT_ORCHESTRATOR_URL="$ORCH_URL" \
  E2E_APP_DIR="$ROOT/servicex_app" E2E_AGENT_DIR="$ROOT/servicex_agent" \
  PYTHONPATH=src poetry run python -m pytest -m e2e tests/e2e/test_diagnosis_e2e.py "$@"
