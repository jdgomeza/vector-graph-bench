#!/bin/bash
# Append the EC2 results to data/bench/results.jsonl (deduplicated by line).
cd "$(dirname "$0")"; source "${1:-config.sh}"
OUT=../../data/bench/results.jsonl; TMP=$(mktemp -d)
aws s3 sync "s3://$BUCKET/$PREFIX/bench/results/" "$TMP" --quiet
cat "$OUT" "$TMP"/*.jsonl 2>/dev/null | awk '!seen[$0]++' > "$TMP/merged" && mv "$TMP/merged" "$OUT"
echo "merged $(ls "$TMP" | wc -l) result files into $OUT"
