#!/bin/bash
# One self-terminating instance: build the M Lance tables + graph.duckdb in-region, copy them to S3, then time each
# query mode (bench/s3test.py) in a fresh process capped at 2 CPUs / 4 GB, reading from S3 and from the local gp3
# disk, page cache dropped before every cold run. Run ./upload.sh with TIER=M first.
# Results: s3://$BUCKET/$PREFIX/bench/results/s3test-*.jsonl; log under logs/.
set -euo pipefail
cd "$(dirname "$0")"; source config.sh
INSTANCE_TYPE=${S3T_INSTANCE:-m7g.2xlarge}   # 8 vCPU / 32 GiB for the build; queries run capped to 2 CPU / 4 GB
MAX_MINUTES=${S3T_MAX_MINUTES:-60}
UD=$(mktemp)
cat > "$UD" <<USERDATA
#!/bin/bash
set -uxo pipefail
shutdown -h +$MAX_MINUTES
S3=s3://$BUCKET/$PREFIX/bench; RUN=\$(date -u +%Y%m%dT%H%M%SZ)
LOG=/var/log/s3test.log; exec > >(tee -a \$LOG) 2>&1
( while sleep 60; do aws s3 cp \$LOG \$S3/logs/s3test-\$RUN.log --quiet; done ) &
export HOME=/root; curl -LsSf https://astral.sh/uv/0.13.6/install.sh | sh; export PATH=\$HOME/.local/bin:\$PATH
mkdir -p /opt/b/data/bench && cd /opt/b
aws s3 sync \$S3/code/ . --quiet
aws s3 sync \$S3/data/M/ data/bench/M/ --quiet
uv sync --frozen --python 3.13 --no-default-groups --group bench --quiet
lscpu | head -12; free -g; df -h /
PY=/opt/b/.venv/bin/python; OUT=/opt/b/s3t; RES=/opt/b/s3test.jsonl
\$PY -c "import duckdb; duckdb.sql('INSTALL httpfs')"
echo "=== build \$(date -u +%T)"
\$PY bench/s3test.py build \$OUT | tee -a \$RES
cp data/bench/M/edges/cites.parquet \$OUT/
echo "=== upload \$(date -u +%T)"; T=\$(date +%s)
aws s3 sync \$OUT/ \$S3/s3test/ --exclude "qset.npz" --exclude "hybrid_gt.json" --quiet
echo "{\"step\": \"upload_s3\", \"seconds\": \$((\$(date +%s) - T))}" >> \$RES
q() {  # mode root label
  sync; echo 3 > /proc/sys/vm/drop_caches
  S3TEST_LABEL=\$3 systemd-run --scope -q -p MemoryMax=4G -p AllowedCPUs=0-1 taskset -c 0,1 \$PY bench/s3test.py query \$1 \$2 \$OUT 2>>/var/log/s3test.err | tail -1 | tee -a \$RES
}
for ROOT in \$S3/s3test \$OUT; do
  for M in lance_hnsw lance_pq lance_fanout duck_parquet duck_file hybrid; do echo "=== \$M \$ROOT \$(date -u +%T)"; q \$M \$ROOT cold; done
done
# a second process right after the first, no cache drop: what survives a restart (nothing, on S3)
S3TEST_LABEL=restart systemd-run --scope -q -p MemoryMax=4G -p AllowedCPUs=0-1 taskset -c 0,1 \$PY bench/s3test.py query lance_hnsw \$S3/s3test \$OUT 2>>/var/log/s3test.err | tail -1 | tee -a \$RES
S3TEST_LABEL=restart systemd-run --scope -q -p MemoryMax=4G -p AllowedCPUs=0-1 taskset -c 0,1 \$PY bench/s3test.py query lance_hnsw \$OUT \$OUT 2>>/var/log/s3test.err | tail -1 | tee -a \$RES
tail -20 /var/log/s3test.err
echo "=== done \$(date -u +%T)"
aws s3 cp \$RES \$S3/results/s3test-\$RUN.jsonl --quiet; aws s3 cp \$LOG \$S3/logs/s3test-\$RUN.log --quiet
shutdown -h now
USERDATA
ID=$(aws ec2 run-instances \
  --image-id resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --instance-type "$INSTANCE_TYPE" --iam-instance-profile Name="$ROLE" \
  --instance-initiated-shutdown-behavior terminate --metadata-options HttpTokens=required \
  --block-device-mappings "DeviceName=/dev/xvda,Ebs={VolumeSize=60,VolumeType=gp3,DeleteOnTermination=true}" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=db-bench-s3test},{Key=project,Value=db-bench}]" \
                       'ResourceType=volume,Tags=[{Key=project,Value=db-bench}]' \
  --user-data "file://$UD" --query 'Instances[0].InstanceId' --output text)
rm -f "$UD"; echo "$ID s3test" > .last-instance
echo "launched $ID ($INSTANCE_TYPE); log: aws s3 cp s3://$BUCKET/$PREFIX/bench/logs/ - (s3test-*.log)"
