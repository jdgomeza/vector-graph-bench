#!/bin/bash
# Qdrant quantization variants + plain-SQL Postgres graph at L, on one self-terminating instance (bench/qptest.py).
# Qdrant and Postgres run in Docker with their data on the local NVMe. Builds get the whole box; each query run
# restarts the container with a memory cap (8 or 4 GB) and 2 CPUs after the page cache is dropped.
# Order: upload ∥ Postgres load; tq4 build ∥ Postgres queries; queries per variant (tq4, tq2, bq2a, then int8 if
# time allows); simulated ingest last. Run TIER=L ./upload.sh first. Results: s3://$BUCKET/$PREFIX/bench/results/qptest-*.jsonl
set -euo pipefail
cd "$(dirname "$0")"; source config.sh
INSTANCE_TYPE=${QP_INSTANCE:-m7gd.4xlarge}   # 16 vCPU, 64 GiB, 950 GB NVMe, $0.8543/h on demand (2026-12-21)
MAX_MINUTES=${QP_MAX_MINUTES:-105}
UD=$(mktemp)
cat > "$UD" <<USERDATA
#!/bin/bash
set -uxo pipefail
shutdown -h +$MAX_MINUTES
START=\$(date +%s); el() { echo \$(( (\$(date +%s) - START) / 60 )); }
S3=s3://$BUCKET/$PREFIX/bench; RUN=\$(date -u +%Y%m%dT%H%M%SZ)
LOG=/var/log/qptest.log; exec > >(tee -a \$LOG) 2>&1
RES=/root/qptest.jsonl; touch \$RES
( while sleep 60; do aws s3 cp \$LOG \$S3/logs/qptest-\$RUN.log --quiet; aws s3 cp \$RES \$S3/results/qptest-\$RUN.jsonl --quiet; done ) &
DEV=\$(lsblk -dpno NAME,MODEL | awk '/Instance Storage/ {print \$1; exit}')
mkfs.xfs -q \$DEV && mkdir -p /opt/b && mount \$DEV /opt/b
dnf install -y -q docker && systemctl start docker
docker pull -q qdrant/qdrant:v1.20.4 & P1=\$!; docker pull -q postgres:18 & P2=\$!
export HOME=/root; curl -LsSf https://astral.sh/uv/0.13.6/install.sh | sh; export PATH=\$HOME/.local/bin:\$PATH
aws configure set default.s3.max_concurrent_requests 64; aws configure set default.s3.multipart_chunksize 64MB
mkdir -p /opt/b/data/bench /opt/b/qdrant /opt/b/pg && cd /opt/b
aws s3 sync \$S3/code/ . --quiet
aws s3 sync \$S3/data/L/ data/bench/L/ --quiet
uv sync --frozen --python 3.13 --no-default-groups --group bench --quiet
wait \$P1 \$P2; lscpu | head -12; free -g; df -h /opt/b
PY="taskset -c 4-15 /opt/b/.venv/bin/python bench/qptest.py"; OUT=/opt/b/qp
cg() { local id=\$(docker inspect -f '{{.Id}}' \$1); for d in /sys/fs/cgroup/system.slice/docker-\$id.scope /sys/fs/cgroup/docker/\$id; do [ -d \$d ] && { echo \$d; return; }; done; }
drop() { sync; echo 3 > /proc/sys/vm/drop_caches; }
ready_qd() { for i in \$(seq 1 600); do curl -sf localhost:6333/readyz >/dev/null && return 0; sleep 0.5; done; return 1; }
qd_run() {  # mem_GB cpus  (re)start Qdrant with these limits; prints seconds to ready
  docker stop -t 30 qd >/dev/null 2>&1; drop
  docker update --memory \$1g --memory-swap \$1g --cpuset-cpus \$2 qd >/dev/null
  T=\$(date +%s.%N); docker start qd >/dev/null; ready_qd
  awk "BEGIN {printf \\"%.1f\\", \$(date +%s.%N) - \$T}"
}
pg_run() {  # mem_GB shared_buffers effective_cache_size cpus [extra -c flags]
  docker stop -t 60 pg >/dev/null 2>&1; docker rm -f pg >/dev/null 2>&1; drop
  docker run -d -q --name pg --memory \$1g --memory-swap \$1g --cpuset-cpus \$4 --shm-size 256m -p 127.0.0.1:5432:5432 \
    -v /opt/b/pg:/var/lib/postgresql -e POSTGRES_HOST_AUTH_METHOD=trust postgres:18 \
    -c shared_buffers=\$2 -c effective_cache_size=\$3 -c work_mem=32MB -c hash_mem_multiplier=2 \
    -c max_parallel_workers_per_gather=0 -c max_connections=40 -c random_page_cost=1.1 -c jit=off \
    -c temp_file_limit=5GB -c statement_timeout=10s -c idle_in_transaction_session_timeout=60s \${5:-} >/dev/null
  for i in \$(seq 1 180); do docker exec pg pg_isready -q -U postgres && break; sleep 1; done; sleep 3
  for i in \$(seq 1 60); do docker exec pg pg_isready -q -U postgres && break; sleep 1; done
}
tagged() {  # extra-json-fields cmd...: run, keep the JSON line, add fields; record a failure line if none came
  local extra=\$1; shift
  OUTL=\$("\$@" 2>>/var/log/qptest.err | grep '^{' | tail -1)
  if [ -z "\$OUTL" ]; then OUTL="{\"failed\": \"\$*\", \"qd_state\": \"\$(docker inspect -f '{{.State.Status}} oom={{.State.OOMKilled}}' qd 2>&1)\"}"; fi
  echo "\$OUTL" | EXTRA="\$extra" /opt/b/.venv/bin/python -c 'import json,os,sys; d=json.loads(sys.stdin.read()); d.update(json.loads(os.environ["EXTRA"])); print(json.dumps(d))' | tee -a \$RES
}
echo "=== start containers \$(el) min"
docker run -d -q --name qd --memory 40g --memory-swap 40g --cpuset-cpus 0-15 -p 127.0.0.1:6333:6333 -p 127.0.0.1:6334:6334 \
  -v /opt/b/qdrant:/qdrant/storage qdrant/qdrant:v1.20.4 >/dev/null; ready_qd
pg_run 20 6GB 14GB 0-3 "-c max_wal_size=32GB -c checkpoint_timeout=30min -c synchronous_commit=off -c statement_timeout=0"
echo "=== upload ∥ pg load \$(el) min"
tagged '{}' \$PY qload \$OUT & QL=\$!
tagged '{}' taskset -c 0-3 /opt/b/.venv/bin/python bench/qptest.py pgload
wait \$QL
echo "=== tq4 build ∥ pg queries \$(el) min"
docker update --cpuset-cpus 4-15 qd >/dev/null
tagged '{}' \$PY qindex tq4 & QI=\$!
for CAP in 8 4; do
  if [ \$CAP = 8 ]; then pg_run 8 2GB 5GB 2-3; else pg_run 4 1GB 2500MB 2-3; fi
  QP_PG_CG=\$(cg pg) QP_CAP_GB=\$CAP tagged '{}' taskset -c 0-1 /opt/b/.venv/bin/python bench/qptest.py pgquery \$OUT
done
wait \$QI
variant() {
  for CAP in 8 4; do
    S=\$(qd_run \$CAP 0-1)
    QP_QD_CG=\$(cg qd) QP_CAP_GB=\$CAP tagged "{\"ready_s\": \${S:-null}}" \$PY qquery \$1 \$OUT
  done
}
echo "=== tq4 queries \$(el) min"; variant tq4
for V in tq2 bq2a int8; do
  if [ \$V = int8 ] && [ \$(el) -gt 72 ]; then echo "skip int8 at \$(el) min"; continue; fi
  echo "=== \$V build \$(el) min"; qd_run 40 0-15 >/dev/null
  tagged '{}' \$PY qindex \$V
  echo "=== \$V queries \$(el) min"; variant \$V
done
echo "=== ingest \$(el) min"
qd_run 8 0-1 >/dev/null
QP_QD_CG=\$(cg qd) QP_CAP_GB=8 tagged '{}' \$PY ingest \$OUT
du -sh /opt/b/qdrant /opt/b/pg; tail -30 /var/log/qptest.err
echo "=== done \$(el) min"
aws s3 cp \$RES \$S3/results/qptest-\$RUN.jsonl --quiet; aws s3 cp \$LOG \$S3/logs/qptest-\$RUN.log --quiet
shutdown -h now
USERDATA
ID=$(aws ec2 run-instances \
  --image-id resolve:ssm:/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 \
  --instance-type "$INSTANCE_TYPE" --iam-instance-profile Name="$ROLE" \
  --instance-initiated-shutdown-behavior terminate --metadata-options HttpTokens=required \
  --block-device-mappings "DeviceName=/dev/xvda,Ebs={VolumeSize=30,VolumeType=gp3,DeleteOnTermination=true}" \
  --tag-specifications "ResourceType=instance,Tags=[{Key=Name,Value=db-bench-qptest},{Key=project,Value=db-bench}]" \
                       'ResourceType=volume,Tags=[{Key=project,Value=db-bench}]' \
  --user-data "file://$UD" --query 'Instances[0].InstanceId' --output text)
rm -f "$UD"; echo "$ID qptest" > .last-instance
echo "launched $ID ($INSTANCE_TYPE); log: aws s3 cp s3://$BUCKET/$PREFIX/bench/logs/ - (qptest-*.log)"
