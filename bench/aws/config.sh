# EC2 settings for the L benchmark tier and the spikes (default AWS profile). Set BUCKET and ROLE in your
# environment: ROLE is an EC2 instance profile that can read/write s3://$BUCKET/$PREFIX/bench/*. See README "EC2".
export AWS_REGION=${AWS_REGION:-us-east-1}
BUCKET=${BUCKET:?set BUCKET to your S3 bucket name}
PREFIX=${PREFIX:-db-bench}
ROLE=${ROLE:?set ROLE to an EC2 instance profile with access to s3://BUCKET/PREFIX/bench/}
TIER=${TIER:-L}
INSTANCE_TYPE=${INSTANCE_TYPE:-r8g.2xlarge}   # 8 vCPU, 64 GiB, $0.4713/h on demand (2026-12-16): the box we would actually run
                                               # 7M x 1024-d float32 vectors on; same 8-CPU cap as the local S/M runs
MEM=${MEM:-52g}                                # per-container cap; leaves ~12 GB for the OS and the runner (~8 GB on L).
                                               # No swap: an engine that does not fit is recorded as out of memory
CPUS=8
# One instance per setup (launch.sh starts them all, in parallel); override with ENGINES="postgres" ./launch.sh
ENGINES=${ENGINES:-"postgres falkordb arcadedb surrealdb qdrant qdrant+falkordb qdrant+postgres"}
ENGINE_CAP=${ENGINE_CAP:-6h}                   # wall-clock cap for one setup's run
MAX_MINUTES=${MAX_MINUTES:-420}                # the instance powers off (and terminates) after this, whatever happens
VOLUME_GB=300                                  # L data 26 GB + its 28 GB vector map + one engine's store
SPOT=${SPOT:-0}
# Engine memory sized for the 52 GB container (passed to docker compose through the environment). Postgres:
# 12 GB buffers + 30 GB for the HNSW build (the L index is ~30 GB; shared memory counts against the container cap).
ENGINE_ENV="PG_SHARED_BUFFERS=12GB PG_MWM=30GB PG_SHM=32g ARCADE_HEAP=24g"
