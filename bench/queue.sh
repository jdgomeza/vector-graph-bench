#!/bin/bash
# Run engines one after another on one tier, each with a wall-clock cap; logs per engine in data/bench/logs/.
#   bench/queue.sh M 16g postgres falkordb arcadedb surrealdb
set -uo pipefail
cd "$(dirname "$0")/.."
TIER=$1; MEM=$2; shift 2
mkdir -p data/bench/logs
for e in "$@"; do
  echo "=== $e $TIER mem=$MEM start $(date +%T)"
  timeout ${CAP:-3h} uv run --group bench python -u bench/run.py "$e" "$TIER" --mem "$MEM" > "data/bench/logs/$e-$TIER.log" 2>&1
  rc=$?
  echo "=== $e $TIER exit $rc $(date +%T)"
  [ $rc -eq 0 ] || for p in ${e//+/ }; do docker compose -f bench/docker/compose.yml --profile "$p" down -v >/dev/null 2>&1; done
done
