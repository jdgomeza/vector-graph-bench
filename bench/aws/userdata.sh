#!/bin/bash
# Runs as root at boot (Amazon Linux 2023, arm64). Placeholders are filled in by launch.sh.
set -uxo pipefail
BUCKET=__BUCKET__; PREFIX=__PREFIX__; TIER=__TIER__; MEM=__MEM__; CPUS=__CPUS__; E="__ENGINE__"; CAP=__ENGINE_CAP__; MAX_MINUTES=__MAX_MINUTES__
export __ENGINE_ENV__
RUN=$(date -u +%Y%m%dT%H%M%SZ)-${E/+/-}
shutdown -h +$MAX_MINUTES                         # hard cap; shutdown behaviour is terminate
LOG=/var/log/bench.log
exec > >(tee -a $LOG) 2>&1
S3=s3://$BUCKET/$PREFIX/bench
( while sleep 60; do aws s3 cp $LOG $S3/logs/bench-$TIER-$RUN.log --quiet;
                     [ -f /opt/b/data/bench/results.jsonl ] && aws s3 cp /opt/b/data/bench/results.jsonl $S3/results/$TIER-$RUN.jsonl --quiet; done ) &
dnf install -y docker git
mkdir -p /usr/libexec/docker/cli-plugins
curl -fsSL "https://github.com/docker/compose/releases/latest/download/docker-compose-linux-aarch64" -o /usr/libexec/docker/cli-plugins/docker-compose
chmod +x /usr/libexec/docker/cli-plugins/docker-compose
BX=$(curl -fsSL https://api.github.com/repos/docker/buildx/releases/latest | grep -o '"tag_name": *"[^"]*"' | cut -d'"' -f4)   # compose build (custom postgres image) needs buildx >= 0.17
curl -fsSL "https://github.com/docker/buildx/releases/download/$BX/buildx-$BX.linux-arm64" -o /usr/libexec/docker/cli-plugins/docker-buildx
chmod +x /usr/libexec/docker/cli-plugins/docker-buildx
systemctl enable --now docker
export HOME=/root
curl -LsSf https://astral.sh/uv/0.13.6/install.sh | sh
export PATH=$HOME/.local/bin:$PATH
mkdir -p /opt/b/data/bench && cd /opt/b
aws s3 sync $S3/code/ . --quiet
aws s3 sync $S3/data/$TIER/ data/bench/$TIER/ --quiet
uv sync --frozen --python 3.13 --no-default-groups --group bench --quiet
lscpu | head -20; free -g; df -h /
echo "=== $E $TIER $(date -u +%T)"
timeout $CAP uv run --frozen --no-default-groups --group bench python -u bench/run.py "$E" $TIER --mem $MEM --cpus $CPUS
echo "=== $E exit $? $(date -u +%T)"
aws s3 cp data/bench/results.jsonl $S3/results/$TIER-$RUN.jsonl --quiet
aws s3 cp $LOG $S3/logs/bench-$TIER-$RUN.log --quiet
shutdown -h now
