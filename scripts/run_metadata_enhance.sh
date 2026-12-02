#!/bin/bash
# Run the 9-step offline metadata enhancement pipeline (paper §3.3).
#
# Usage:
#   bash scripts/run_metadata_enhance.sh bird
#   bash scripts/run_metadata_enhance.sh spider
#   bash scripts/run_metadata_enhance.sh dbqa
#
# Prerequisites: place raw databases under benchmark/ as described in
# benchmark/README.md, then run steps 1→9 in order.

set -euo pipefail
cd "$(dirname "$0")/.."

TARGET="${1:-bird}"

case "$TARGET" in
  bird)
    PKG=SlideSQL.metadata_enhance
    ;;
  spider)
    PKG=SlideSQL.metadata_enhance_spider1
    ;;
  dbqa)
    PKG=SlideSQL.metadata_enhance_dbqa
    ;;
  *)
    echo "Usage: $0 {bird|spider|dbqa}"
    exit 1
    ;;
esac

for step in \
  step1_basic_ddl \
  step2_data_range \
  step3_distribution \
  step4_sample_values \
  step5_bird_description \
  step6_llm_format \
  step7_functional_dependency \
  step8_redundant_columns \
  step9_basic_ddl_enhance
do
  echo ">>> $PKG.$step"
  python3 -m "$PKG.$step"
done

echo ">>> metadata enhancement done for $TARGET"
