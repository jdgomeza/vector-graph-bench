#!/bin/bash
# Option A at L on one self-terminating instance with a local NVMe disk (bench/ltest.py): build the LanceDB table
# (IVF_HNSW_SQ) and graph.duckdb, upload them to S3, pull them back into a fresh folder the way a new replica would
# (timed), then query that copy in fresh processes capped like small containers (2 CPUs; 16, 8 and 4 GB), page cache
# dropped before each cold run. Last, the IVF_PQ table from the AWS post (lower memory), if time allows.
# Run TIER=L ./upload.sh first (code only changes). Results: s3://$BUCKET/$PREFIX/bench/results/ltest-*.jsonl.
set -euo pipefail
cd "$(dirname "$0")"; source config.sh
INSTANCE_TYPE=${LT_INSTANCE:-r7gd.2xlarge}   # 8 vCPU, 64 GiB, 475 GB NVMe, $0.5443/h on demand (2026-12-21)
MAX_MINUTES=${LT_MAX_MINUTES:-120}
UD=$(mktemp)
cat > "$UD" <<USERDATA
#!/bin/bash
set -uxo pipefail
shutdown -h +$MAX_MINUTES
S3=s3://$BUCKET/$PREFIX/bench; RUN=\$(date -u +%Y%m%dT%H%M%SZ)
LOG=/var/log/ltest.log; exec > >(tee -a \$LOG) 2>&1
RES=/root/ltest.jsonl; touch \$RES
( while sleep 60; do aws s3 cp \$LOG \$S3/logs/ltest-\$RUN.log --quiet; aws s3 cp \$RES \$S3/results/ltest-\$RUN.jsonl --quiet; done ) &
DEV=\$(lsblk -dpno NAME,MODEL | awk '/Instance Storage/ {print \$1; exit}')
mkfs.xfs -q \$DEV && mkdir -p /opt/b && mount \$DEV /opt/b
export HOME=/root; curl -LsSf https://astral.sh/uv/0.13.6/install.sh | sh; export PATH=\$HOME/.local/bin:\$PATH
aws configure set default.s3.max_concurrent_requests 64; aws configure set default.s3.multipart_chunksize 64MB
mkdir -p /opt/b/data/bench && cd /opt/b
aws s3 sync \$S3/code/ . --quiet
T=\$(date +%s); aws s3 sync \$S3/data/L/ data/bench/L/ --quiet
echo "{\"step\": \"download_L_data\", \"seconds\": \$((\$(date +%s) - T))}" >> \$RES
uv sync --frozen --python 3.13 --no-default-groups --group bench --quiet
lscpu | head -12; free -g; df -h /opt/b
PY=/opt/b/.venv/bin/python; OUT=/opt/b/lt; REP=/opt/b/replica
echo "=== build \$(date -u +%T)"
\$PY bench/ltest.py build \$OUT 2>>/var/log/ltest.err | tee -a \$RES
echo "=== upload \$(date -u +%T)"; T=\$(date +%s)
aws s3 sync \$OUT/lance/vec_hnsw.lance \$S3/ltest/lance/vec_hnsw.lance --quiet
aws s3 cp \$OUT/graph.duckdb \$S3/ltest/graph.duckdb --quiet
echo "{\"step\": \"upload_s3\", \"seconds\": \$((\$(date +%s) - T))}" >> \$RES
echo "=== replica pull \$(date -u +%T)"
sync; echo 3 > /proc/sys/vm/drop_caches; T=\$(date +%s.%N)
aws s3 sync \$S3/ltest/ \$REP/ --quiet
echo "{\"step\": \"replica_pull\", \"seconds\": \$(awk "BEGIN {printf \\"%.1f\\", \$(date +%s.%N) - \$T}"), \"GB\": \$(du -sb \$REP | awk '{printf "%.2f", \$1/2^30}')}" >> \$RES
q() {  # mode mem_GB cache_GB label [nodrop]
  [ "\${5:-}" = nodrop ] || { sync; echo 3 > /proc/sys/vm/drop_caches; }
  echo "=== \$1 mem \$2G cache \$3G \$4 \$(date -u +%T)"
  LTEST_CACHE_GB=\$3 LTEST_LABEL=\$4 systemd-run --scope -q -p MemoryMax=\$2G -p MemorySwapMax=0 -p AllowedCPUs=0-1 \
    taskset -c 0,1 \$PY bench/ltest.py query \$1 \$REP \$OUT > /root/q.out 2>>/var/log/ltest.err; RC=\$?
  OUTL=\$(grep '^{' /root/q.out | tail -1)
  if [ -n "\$OUTL" ]; then echo "\$OUTL" | \$PY -c "import json,sys; d=json.loads(sys.stdin.read()); d['mem_GB']=\$2; print(json.dumps(d))" | tee -a \$RES
  else echo "{\"mode\": \"\$1\", \"mem_GB\": \$2, \"cache_GB\": \$3, \"label\": \"\$4\", \"failed_rc\": \$RC}" | tee -a \$RES; fi
}
# the first run per memory size reads from the fresh replica copy with a cold page cache
q hnsw 16 12 cold;  q hnsw 16 12 restart nodrop
q hybrid 16 12 cold; q duck 16 2 cold
q hnsw 8 5 cold;    q hybrid 8 5 cold
q hnsw 4 2 cold;    q hybrid 4 2 cold;  q duck 4 2 cold
q hnsw 4 6 default-cache   # LanceDB's default 6 GB index cache in a 4 GB container
tail -30 /var/log/ltest.err
echo "=== pq build \$(date -u +%T)"
\$PY bench/ltest.py build_pq \$OUT 2>>/var/log/ltest.err | tee -a \$RES
cp -r \$OUT/lance/vec_pq.lance \$REP/lance/
q pq 4 2 cold; q pq 8 5 cold
tail -30 /var/log/ltest.err
echo "=== done \$(date -u +%T)"
aws s3 cp \$RES \$S3/results/ltest-\$RUN.jsonl --quiet; aws s3 cp \$LOG \$S3/logs/ltest-\$RUN.log --quiet
shutdown -h now
USERDATA
ID=$(aws ec2 run-instances \
  --image-id resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --instance-type "$INSTANCE_TYPE" --iam-instance-profile Name="$ROLE" \
  --instance-initiated-shutdown-behavior terminate --metadata-options HttpTokens=required \
  --block-device-mappings "DeviceName=/dev/xvda,Ebs={VolumeSize=30,VolumeType=gp3,DeleteOnTermination=true}" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=db-bench-ltest},{Key=project,Value=db-bench}]" \
                       'ResourceType=volume,Tags=[{Key=project,Value=db-bench}]' \
  --user-data "file://$UD" --query 'Instances[0].InstanceId' --output text)
rm -f "$UD"; echo "$ID ltest" > .last-instance
echo "launched $ID ($INSTANCE_TYPE); log: aws s3 cp s3://$BUCKET/$PREFIX/bench/logs/ - (ltest-*.log)"
