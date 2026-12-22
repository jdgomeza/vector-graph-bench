#!/bin/bash
# Push the benchmark code and one tier's data to S3 (sync: only changed files move).
set -euo pipefail
cd "$(dirname "$0")"; source "${1:-config.sh}"
ROOT=../..
aws s3 sync "$ROOT/bench" "s3://$BUCKET/$PREFIX/bench/code/bench" --exclude "__pycache__/*" --exclude "aws/.last-instance" --quiet
for f in pyproject.toml uv.lock; do aws s3 cp "$ROOT/$f" "s3://$BUCKET/$PREFIX/bench/code/$f" --quiet; done
aws s3 sync "$ROOT/data/bench/$TIER" "s3://$BUCKET/$PREFIX/bench/data/$TIER" --exclude "age/*" --exclude ".*" --exclude "vectors.f32.npy"
echo "uploaded code + data/bench/$TIER to s3://$BUCKET/$PREFIX/bench/"
