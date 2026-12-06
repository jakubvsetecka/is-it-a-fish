#!/usr/bin/env bash
# Run the whole pipeline from top to bottom.
# Usage: ./run_all.sh [full|dev]   (default: full)
set -euo pipefail
cd "$(dirname "$0")"
PROFILE="${1:-full}"
for step in fetch_wikidata fetch_gbif fetch_traitbank join evaluate; do
  echo "=== $step ($PROFILE) ==="
  python scripts/$step.py --profile "$PROFILE"
done
