#!/bin/bash
# Prompt evolution quick start (paper §3.10).
#
# Usage (from repo root):
#   bash sage_sql/evolution/start_evolution.sh
#   bash sage_sql/evolution/start_evolution.sh sage_sql/evolution/prompts_seed --limit 100

set -euo pipefail
cd "$(dirname "$0")/../.."

DEFAULT_PROMPTS_DIR="sage_sql/evolution/prompts_seed"
DEFAULT_DATASET="bird_dev"
DEFAULT_LIMIT=200
DEFAULT_MAX_ITERS=10
DEFAULT_THREADS=4

PROMPTS_DIR="${1:-$DEFAULT_PROMPTS_DIR}"
if [[ $# -gt 0 ]]; then
  shift
fi

python3 -m sage_sql.evolution.run \
    --prompts-dir "$PROMPTS_DIR" \
    --dataset "$DEFAULT_DATASET" \
    --limit "$DEFAULT_LIMIT" \
    --max-iterations "$DEFAULT_MAX_ITERS" \
    --num-threads "$DEFAULT_THREADS" \
    "$@"
