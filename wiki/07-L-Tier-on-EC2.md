# 07 · The L tier on EC2: 6.8M vectors, 26M papers, 176M citations

This page covers the full-scale run of the benchmark. Seven setups ran on AWS EC2, one machine per setup, against
the **L tier**: 6,814,752 paper vectors (1024-d), a citation graph of 25,941,724 paper nodes and 175,988,034
`cites` edges. The work started on 2026-12-16 with the L export and ran on EC2 from 17:01 UTC on 2026-12-17 to
04:58 UTC on 2026-12-18. Times on this page are UTC unless marked otherwise.

It explains how we built and shipped the data, the machine we chose and why, each engine's outcome, the bugs and
crashes we hit and how we fixed them, what it cost, and how we answered the question we asked at the end: *"so
far, what are the viable solutions?"*

**Summary**

- On a 64 GiB, 8-vCPU machine (r8g.2xlarge), with each database container capped at 52 GiB and no swap,
  **Qdrant alone** was the clear winner. It was ready in 42 min, peaked at 25.1 GiB, ran kNN at 7.1 ms
  (recall@10 0.999) and the vector + citation hybrid query at 5.4 ms. That hybrid query reads the citation
  neighbours from plain arrays in the application.
- **Qdrant + FalkorDB** worked. The graph side was fast and every answer was correct, but the hybrid query took
  1.1 s. Nearly all of that time was on the Qdrant side, which points to memory contention between two servers on
  one host.
- **Postgres (pgvector + Apache AGE)** finished, but it took 2.7 h to build its vector index, kNN took 41 ms, and
  recall on a 1% filter fell to 0.21. Shortest path drove it out of memory. In **Qdrant + Postgres**, the
  Postgres side used so much memory that Qdrant's half of the hybrid query slowed to 3.5 s.
- **FalkorDB alone** ran out of memory building its vector index. **ArcadeDB** did not finish its index within
  our 2 h limit. **SurrealDB** was still building its index, near its memory cap, when the 6 h limit stopped it.
- Getting there took five launch waves (16 instance launches). The fixes along the way: a missing Docker build
  plugin; an Apache AGE bug that silently returned wrong graph answers after a cancelled query; a first fix for
  that bug that stalled the run; and a Postgres out-of-memory crash that aborted the whole run.
- Compute and disk cost **about $20**, inside the ~$23 cap the user approved.

---

## 1. Where this phase started

By the end of the S and M tiers ([05 · Results S and M](05-Results-S-and-M.md)) the harness, the engine adapters
and the two-server ("combo") setups all worked locally in Docker. The original EC2 plan used r8g.4xlarge
(16 vCPU, 128 GiB, $0.943/h), one instance per setup, with a worst case of 7 × 7 h × $0.943 ≈ $46. The user
challenged that:

> "let's make sure we are not over provisioning. the total data is 26Gb and we will need 128Gb of memory? do we
> have reason to believe that? I would rather make the test on a constrained machine i would realistically use for
> this use case, but maybe i am missing something here, is it a best practice to use big vms?"

The full sizing discussion is in [06 · Sizing L on constrained machines](06-Sizing-L-Constrained-Machines.md). In
short, 128 GB was a safe default, not a measured need, and we switched to the box we would actually deploy on.
Extrapolating from the M peaks gave these predictions, written down before launch:

| Engine | Predicted L memory (from M peaks) | Expected outcome on 64 GiB |
|---|---|---|
| Qdrant | ~35 GB | fits |
| FalkorDB | ~75 GB (everything in RAM: vectors at ~2.2× raw plus a ~15 GB graph) | out of memory |
| SurrealDB | ~170 GB | out of memory |
| Postgres, ArcadeDB | disk-backed, sized by their own config | fit, speed unknown |

The user approved the launch with *"sounds good, let's start, go ahead"*. That approval covered uploading 26 GB to
S3 and launching seven r8g.2xlarge instances, with total spend capped at about $23. Every rerun below stayed
inside that envelope. Launching more would have needed a new approval.

## 2. Building the L tier (`bench/export_l.py`)

L is built from our OpenAlex mirror rather than from claims. The vectors are **papers** (title + abstract
embeddings), and the graph is the paper-to-paper citation graph. See
[02 · Data inventory and tiers](02-Data-Inventory-and-Tiers.md) for how L relates to S and M.

### What the exporter does

`bench/export_l.py` writes `data/bench/L/` in the same layout as the S/M exporter, with papers in place of claims:

1. **Ids and metadata.** It reads the paper ids from the 1,376 vector parquet files in file order and gives each
   a dense id (0 … 6,814,751). The year and primary topic come from the newest row in the mirror. These become the
   `kind` and `year` payloads used by the filters.
2. **Filters.** `recent` = year ≥ 2025. `topic` = the most common primary topic (T10068). `topic_recent` = both.
   Their selectivities, from the manifest, are 0.1444, 0.0098 and 0.0018 (14.4%, 0.98% and 0.18% of papers).
3. **Queries.** 1,000 query papers sampled with seed 42. Their vectors are fetched in one streaming pass.
4. **Streaming exact search.** Vectors are streamed file by file (never all 28 GB at once), normalised to unit
   length and written to `vectors.parquet` (zstd). Each chunk is searched exactly on the laptop GPU (PyTorch MPS)
   with a running top-k. This one pass produces the exact top-200 per query (top-100 for kNN ground truth, 200
   kept for the hybrid answer), exact filtered top-10s, and range counts at similarity 0.65, 0.70 and 0.80, with
   ids at 0.80.
5. **Citation graph.** Papers with vectors keep their vector id as graph id. Every other cited or citing work gets
   a new id after them. That gives 25,941,724 nodes and 175,988,034 directed `cites` edges (self-loops removed),
   written as `nodes/paper.parquet` and `edges/cites.parquet` (src, dst ids only).
6. **Graph ground truth** (`gt_graph.json`), computed with scipy/numpy:
   - `khop2`: 200 seeds that have outgoing citations; count of distinct papers within 2 outgoing hops. The mean
     is 790 papers.
   - `path`: 200 seed pairs; unweighted shortest path over the undirected graph, at most 6 hops. 198 of the 200
     pairs are connected within 6 hops.
   - `pagerank`: top-100 after 20 iterations with damping 0.85.
   - `wcc`: weakly connected components. There are 5,561,207 components; the largest holds 20,353,265 papers and
     5,546,222 are singletons.
7. **Hybrid ground truth** (`gt_hybrid.parquet`): for 200 query papers, the nearest papers with similarity ≥ 0.65
   that neither cite nor are cited by the query paper, up to 10 each (mean 9.08). This is the "missing
   citation" question our research tool actually asks.

The L tier has no claims, so the claim-only graph workloads from S/M (`expand`, `answered`, `independent`) do not
exist at L (see [03 · Benchmark methodology](03-Benchmark-Methodology.md)).

### The L tier in numbers

| Item | Value |
|---|---|
| Vectors | 6,814,752 × 1024 float32, cosine on unit vectors (Qwen3-Embedding-0.6B) |
| Raw vector size | ~28 GB as float32 |
| Paper nodes / cites edges | 25,941,724 / 175,988,034 |
| Queries | 1,000 (kNN, filters, range); 200 (graph seeds, path pairs, hybrid) |
| Mean range hits per query | 398.6 at ≥ 0.65, 106.3 at ≥ 0.70, 4.65 at ≥ 0.80 |
| Files on disk | `vectors.parquet` 26.7 GB / 24.9 GiB (26,686,727,223 bytes), `edges/cites.parquet` 983 MB, `nodes/paper.parquet` 256 MB; 26 GB in total |
| Export time | 1,884 s (31 min) on the laptop |
| Export peak RSS | 31.9 GB (31,890,243,584 bytes). Probably mostly GPU search buffers, and more than we expected. |

The first export attempt crashed after 57 s on its first vector file with `ValueError: output array is
read-only`. The in-place normalisation `arr /= norm` tried to write into an Arrow-backed numpy view. The fix was
`arr = arr / norm` (the failed run is in `data/bench/logs/export_L.log`). The second attempt finished in 1,884 s.

### Lmini: testing the L code paths before paying for them

L changes several things at once: vectors belong to papers, graphs have 176M edges, and there are no claim
workloads. So before launching we built **Lmini** with the same exporter (`BENCH_TIER=Lmini BENCH_FILES=10`). It
holds the first 10 vector files: 50k vectors, 251,838 papers and 265,090 edges, built in 18 s. All seven setups
passed on Lmini locally: graph answers correct, hybrid recall 1.0. Lmini later paid for itself again: every fix in
section 5 was reproduced and verified on it in minutes, before we relaunched anything on EC2.

Making the adapters fit L also meant memory work in the harness:
- The runner memory-maps vectors from a cached `vectors.f32.npy` instead of loading 28 GB.
- Graph adapters load nodes and edges in slices.
- Qdrant's client-side citation adjacency is a pair of int32 CSR arrays (~1.5 GB) instead of a Python dict.
- Postgres loads its relational `pcites` table in 1M-row CSV chunks.

## 3. Shipping it to EC2

Everything lives in `bench/aws/`. The pattern was borrowed from an earlier mirror job in the same repository:
self-terminating instances, an S3 bucket as the only shared state, and nothing to clean up by hand.

### The machine

| Setting | Value | Why |
|---|---|---|
| Instance | r8g.2xlarge: 8 vCPU (arm64), 64 GiB, $0.4713/h on demand (price checked 2026-12-16) | The box we would actually run 7M × 1024-d vectors on; same 8-CPU cap as the local S/M runs |
| AMI | Amazon Linux 2023, arm64 (resolved from the public SSM parameter) | |
| Disk | gp3, 300 GB, 6,000 IOPS, 500 MB/s, deleted on termination | L data 26 GB + its 28 GB vector map + one engine's store |
| Container memory cap | `MEM=52g`, with `memswap_limit` equal to it (no swap) | Leaves ~12 GB for the OS and the runner (~8 GB on L). An engine that does not fit is recorded as out of memory |
| Container CPUs | 8 | |
| Engine memory settings | `PG_SHARED_BUFFERS=12GB PG_MWM=30GB PG_SHM=32g ARCADE_HEAP=24g` | Postgres: 12 GB buffers plus 30 GB `maintenance_work_mem` for the HNSW build. Shared memory counts against the container cap |
| Per-setup wall clock | `ENGINE_CAP=6h` (`timeout` around `run.py`) | |
| Instance hard stop | `MAX_MINUTES=420` (`shutdown -h +420`, shutdown behaviour = terminate) | Bounds the cost even if everything else fails |
| Purchase | on demand (`SPOT=0`) | |

Harness limits that also shaped the results: 30 s per graph query, 600 s for global graph queries, and a 2 h
client timeout on ArcadeDB's index build (`timeout=7200` in `engines/arcadedb.py`).

**Two-server setups share one host.** In Qdrant + FalkorDB and Qdrant + Postgres, each container gets its own
52 GiB cap (the recorded `limit_bytes` is 2 × 52 GiB), but both run on the same 64 GiB machine. So together they
can ask for more than the host has. That matters for the hybrid results below.

### The scripts

| Script | What it does |
|---|---|
| `config.sh` | Region, bucket and prefix (an existing S3 bucket, `<bucket>`), IAM role, tier, instance type, caps, engine list, engine memory settings |
| `upload.sh` | `aws s3 sync` of `bench/` code, `pyproject.toml` and `uv.lock`, and `data/bench/<tier>`. Excludes AGE CSVs, dotfiles (the export's temporary `.meta.parquet`) and the 28 GB `vectors.f32.npy` cache, which each instance rebuilds |
| `launch.sh` | One `run-instances` call per setup, in parallel. Fills the placeholders in `userdata.sh`, sets `instance-initiated-shutdown-behavior terminate`, IMDSv2 only, tags `Name=db-bench-<tier>-<setup>` and `project=db-bench`, and records the ids in `.last-instance` (git-ignored) |
| `userdata.sh` | Runs as root at boot: arms `shutdown -h +MAX_MINUTES`; starts a loop that copies the log and `results.jsonl` to S3 every 60 s; installs Docker, the compose plugin and (after the first failure) buildx, plus uv; syncs code and data from S3; runs `uv sync --frozen`; runs `timeout $CAP uv run ... bench/run.py <setup> L --mem 52g --cpus 8`; uploads the final results and log; `shutdown -h now` |
| `watch.sh` | Instance states plus the last `=== ` and `"step"` lines of each run's S3 log |
| `pull.sh` | Syncs `results/*.jsonl` from S3 and appends them to `data/bench/results.jsonl`, de-duplicated by line |

Results are named `L-<UTC start>-<setup>.jsonl` and logs `bench-L-<UTC start>-<setup>.log`. Because every run
copies its partial results every minute, a run that dies or is terminated still leaves everything it measured up
to that minute.

The upload took about 7 minutes: 26.0 GiB in 11 files at 70–85 MiB/s. Instance boot was fast. Each log shows
the engine starting about 1.5–2 minutes after launch, and that includes installing Docker and uv and pulling
26 GB from S3. For example, an instance launched at 17:01:46 logged `=== postgres L 17:03:29`. The account had a
640-vCPU on-demand quota and no other instances running.

To watch live instances we used **AWS Systems Manager Run Command**: the instance role already had
`AmazonSSMManagedInstanceCore`. We ran `docker stats`, `free` and `pg_stat_activity` on the instances without
SSH. Two of the diagnoses below depended on it.

## 4. Timeline of the runs

| Wave | Launched (UTC) | Setups | Why | What happened |
|---|---|---|---|---|
| 1 | 2026-12-17 17:01 | all 7 | First L run | Postgres and Qdrant + Postgres failed within seconds (no buildx). The other five started |
| 2 | 17:10 | postgres, qdrant+postgres | buildx fix | Qdrant + Postgres finished, but its graph answers were wrong (AGE bug). Postgres alone was terminated at 18:50, while still building its index, because it carried the same bug |
| 3 | 18:56 | postgres, qdrant+postgres, qdrant+falkordb | AGE warm-up fix; split timing for the hybrid | Qdrant + FalkorDB finished (the reported run). Qdrant + Postgres stalled in the path step (5.3). Both Postgres setups were terminated at 22:14; Postgres alone had finished its vector steps, but would have hit the same stall |
| 4 | 22:14 | postgres, qdrant+postgres | corrected AGE fix | Qdrant + Postgres: Postgres ran out of memory on shortest path at 23:49 and the run aborted before the hybrid test. Postgres alone was terminated at 00:16 so it could pick up crash handling |
| 5 | 2026-12-18 00:16 | postgres, qdrant+postgres | crash handling | Both finished (the reported runs). Last instance terminated 04:58 |

Wave-1 survivors finished on their own: Qdrant alone at 17:53, Qdrant + FalkorDB at 18:44 (superseded by wave 3),
FalkorDB alone out of memory at 19:59, ArcadeDB at its index time limit at 20:37, and SurrealDB at the 6 h cap at
23:03.

## 5. Problems we hit, and the fixes

### 5.1 The Postgres image would not build on Amazon Linux

The Postgres setups use a custom image (Postgres 18 + pgvector 1.0.0 + AGE 1.8.0) that compose builds on the
instance. Both failed in about 3 s:

```
compose build requires buildx 0.17.0 or later
```

Amazon Linux 2023's Docker package has no buildx. `userdata.sh` now downloads the latest buildx release
(v0.39.1 at the time; we checked that the URL resolved) into the Docker CLI plugins directory. Only the two
affected setups were relaunched. The failed instances shut themselves down at once, so the failure cost a few cents.

### 5.2 Apache AGE silently returned wrong graph answers

The first Qdrant + Postgres run "finished", but its graph scores were impossible:

| Step | Correct | p50 | Note |
|---|---|---|---|
| khop2 | **0.0** | 1.8 ms | 1 timeout |
| path | **0.015** | 1.9 ms | p95 9.5 s |

FalkorDB scored 1.0 on the same queries, and answers that are fast and wrong usually mean the engine is not doing
the work. We formed a hypothesis and tested it on Lmini with a small script:

- AGE builds an in-memory copy of the whole graph in each connection, the first time that connection runs a
  variable-length match (`[:cites*1..2]`) or `age_shortest_path`. On L that took longer than our 30 s statement
  timeout.
- **If that first query is cancelled, the half-built copy stays**, and every later query on the same connection
  quietly answers from it.
- Reproduction on Lmini: a fresh connection scored 1.0; after one cancelled first query, the same connection
  scored **0.0**. A cancelled shortest-path query broke it too: khop 0.0 and path 0.265 afterwards.

**Fix 1** (`bench/engines/postgres.py`, `bench/run.py`): `warm_graph()` builds the copy once, untimed, before
the timed graph queries, and the time is recorded as step `graph_warm`. An `after_timeout()` hook reconnected and
rewarmed after any timeout. On Lmini, warm-up took 0.13 s and khop and path went back to 1.0.

On L the warm-up takes **202–252 s**: 220.8, 238.9 and 252.1 s in the three Qdrant + Postgres reruns, and 202.4 s
for Postgres alone. That is the cost of building AGE's in-memory graph of 26M nodes and 176M edges.

### 5.3 The first fix stalled the run

Two hours into wave 3, Qdrant + Postgres was still on the path step. Through SSM, `pg_stat_activity` showed the
warm-up query running again on a connection 1 min 42 s old. Postgres sat at 32.6 GiB and 100% of one core, and
Qdrant was idle. Every 30 s timeout on a hard shortest-path pair triggered a reconnect and another ~220 s rebuild.

We tested whether a cancel *after* the copy is built damages it. On Lmini we cancelled three slow variable-length
and shortest-path queries after warm-up, on the same connection, with no reconnect. Afterwards khop scored 1.0 and
path 1.0, so the copy survives.

**Fix 2:** `after_timeout()` now reconnects only if the copy was never built. Lmini regression: warm 0.17 s;
khop2, path and hybrid all 1.0. Both Postgres instances were terminated and relaunched (wave 4). The rule we
recorded: L Postgres and Qdrant + Postgres runs launched before 22:15 UTC on 2026-12-17 have invalid or incomplete
graph results.

### 5.4 Postgres ran out of memory on shortest path, and took the run down with it

In wave 4, Qdrant + Postgres got every 2-hop answer right (warm 238.9 s; khop2 1.0 correct, p50 75.7 ms). Then,
during the shortest-path step, the Postgres container reached its cap (51.9 GiB peak) and a backend was killed:

```
psycopg.OperationalError: consuming input failed: server closed the connection unexpectedly
```

The exception was not a `Timeout`, so it propagated and ended the run **before the hybrid test**. Postgres alone
would have died at the same point, and its hybrid result is the single-server side of the one-vs-two comparison
the user asked for, so losing it was not acceptable.

**Fix 3:** `run.py`'s per-item graph steps now catch an engine-declared crash (`is_crash`, which is a
`psycopg.OperationalError` for Postgres). They record the step as `crashed` with the first line of the error,
call `recover_crash()` (wait up to 30 min for Postgres to finish crash recovery, then mark the AGE copy as not
built) and carry on. `combo.py` delegates these hooks to the graph engine. We tested it on Lmini by
`kill -9`-ing the Postgres backend in the middle of the path step, as the OOM killer would. Path was recorded as
`crashed`, and the hybrid test still ran (recall 1.0, p50 3.7 ms). The test rows were removed from
`results.jsonl` afterwards.

With this fix, both Postgres setups in wave 5 record `path: crashed (server out of memory)` and still produce
hybrid, storage and peak-memory rows.

### 5.5 The report mixed runs

`report.py` kept the last row per (engine, tier, step, k, ef, filter) in file order, and `pull.sh` appends S3
files in name order. So rows from an invalid early run could survive next to rows from a later one. Two changes:

- `latest()` now groups rows per (engine, tier), sorts them by timestamp and **resets at every `vector_load`**,
  so only each setup's most recent run counts.
- A `status` column says where a run stopped and why. A run that reached `hybrid` is "finished" (with any crashed
  steps noted). Otherwise it is "out of memory after <last step>" if any container's peak reached 97% of its
  cap, and "time limit after <last step>" if not. Missing steps now show "–" instead of "unsupported".

### 5.6 Measurement caveats we kept

- **Qdrant ef=40 is a warm-up row.** It is the first query batch after the index build, before the index pages
  are in memory: p50 117–121 ms, p99 ~1.1 s. The ef=100 and ef=200 rows that follow show steady-state speed. We
  kept the row, but read it as cold-start cost, not as an ef=40 result.
- **Postgres's 8-thread throughput (1,221–1,244 QPS) is not trusted.** It contradicts its single-client rate of
  ~24 QPS (p50 41 ms). The likely cause is an order effect: the concurrent step runs after the kNN steps have
  warmed the cache, and nothing warms the cache before the single-client steps. This is a conjecture we did not
  test.
- **Qdrant alone's peak memory excludes its citation arrays.** The ~1.5 GB CSR adjacency used by its hybrid
  lives in the benchmark client process, not in the Qdrant container.
- **SurrealDB has no peak-memory row.** `timeout` killed `run.py` before it could record one. The 50.15 GiB is
  a `docker stats` reading taken through SSM.

## 6. Results

Every row below is the **latest valid run** of each setup, from `data/bench/results.jsonl`, rendered by
`uv run python bench/report.py L`. All runs: r8g.2xlarge (8 vCPU, 64 GiB), container cap 52 GiB, 8 CPUs, no swap.
Versions: Qdrant 1.20.4 (client 1.20.1), FalkorDB 6.4 (module 60400), Postgres 18.7 + pgvector 1.0.0 +
AGE 1.8.0, ArcadeDB 26.12.1, SurrealDB 4.1.0. HNSW built with M=16 and ef_construction=128 everywhere.

Terms used below:
- **Recall@10**: the fraction of the exact top-10 the engine returned.
- **p50/p95/p99**: the 50th, 95th and 99th percentile latency for one client.
- **QPS**: queries per second.
- **ef**: the HNSW search-beam width.
- **Hybrid**: "similar papers (similarity ≥ 0.65) that neither cite nor are cited by this paper", top 10, over
  200 queries. Recall is against `gt_hybrid`.

### 6.1 Outcome per setup

| Setup | Licence | Status | Ready (load + index; graph too for pairs) | Peak memory | Storage |
|---|---|---|---|---|---|
| Qdrant alone | Apache-2.0 | finished | 2,529 s (42 min) | 25.14 GiB | 29.51 GiB |
| Qdrant + FalkorDB | Apache-2.0 + SSPL/AGPL | finished | 4,734 s (79 min) | 35.27 GiB (Qdrant 25.30, FalkorDB 16.67) | 37.59 GiB (both) |
| Qdrant + Postgres | Apache-2.0 + PostgreSQL/Apache-2.0 | finished, path crashed (out of memory) | 3,705 s (62 min) | 56.11 GiB (Qdrant 23.18, Postgres 51.99) | 79.71 GiB (both) |
| Postgres alone | PostgreSQL (pgvector), Apache-2.0 (AGE) | finished, path crashed (out of memory) | 11,527 s (3.2 h) | 52.00 GiB (at the cap) | 87.34 GiB after vectors, 137.5 GiB with the graph |
| FalkorDB alone | SSPL/AGPL | out of memory during the vector index build | vector load 6,876 s (1.9 h); index never built | 51.96 GiB (at the cap) | – |
| ArcadeDB | Apache-2.0 | index not built within the 2 h client limit | vector load 5,518 s (1.5 h) | 41.04 GiB | – |
| SurrealDB | BSL 1.1 | 6 h cap hit during the vector index build | vector load 2,737 s (46 min) | not recorded (50.15 GiB of 52 in `docker stats` at 19:42) | – |

Live `docker stats` readings through SSM at 19:42, about 2 h 40 min after launch:

| Container | Memory | CPU |
|---|---|---|
| FalkorDB alone | 46.73 GiB / 52 | 100% (one core) |
| ArcadeDB | 38.78 GiB / 52 | 313% |
| SurrealDB | 50.15 GiB / 52 | 523% |

FalkorDB's vector load had ended at 18:59:44. It hit the cap at 19:59:39 inside the index step, and the client
saw `redis.exceptions.ConnectionError: Connection closed by server`.

### 6.2 kNN, k = 10

| Setup | ef | Recall@10 | p50 ms | p99 ms | QPS (1 client) | Load s | Index s |
|---|---|---|---|---|---|---|---|
| Qdrant | 40* | 0.9947 | 116.8 | 1,099 | 4.3 | 248.9 | 2,280 |
| Qdrant | 100 | 0.9989 | 7.10 | 37.1 | 101.7 | | |
| Qdrant | 200 | 0.9993 | 8.00 | 13.0 | 120.7 | | |
| Qdrant + FalkorDB | 100 | 0.9985 | 6.86 | 34.4 | 102.3 | 206.0 | 2,161 |
| Qdrant + FalkorDB | 200 | 0.9990 | 7.90 | 12.9 | 123.0 | | |
| Qdrant + Postgres | 100 | 0.9983 | 7.29 | 36.2 | 99.3 | 198.0 | 2,167 |
| Qdrant + Postgres | 200 | 0.9995 | 8.38 | 13.7 | 115.4 | | |
| Postgres (pgvector) | 40 | 0.9929 | 52.5 | 77.5 | 19.5 | 497.5 | 9,843 |
| Postgres (pgvector) | 100 | 0.9961 | 40.8 | 106.2 | 24.4 | | |
| Postgres (pgvector) | 200 | 0.9971 | 64.1 | 95.9 | 16.3 | | |

\* The Qdrant ef=40 rows (alone and in both pairs) are cold-start warm-up; see 5.6. The pairs' ef=40 rows are
0.9942 / 120.1 ms and 0.9941 / 118.7 ms.

On a warm index, Qdrant answers in 7–8 ms at recall 0.998–0.9995 whether or not another server shares the
machine. The plain kNN steps run before the graph is loaded, so they are not affected by the contention seen
later in the hybrid step. Postgres is about 6× slower at ef=100 (40.8 vs 7.1 ms).

### 6.3 Filters, range, k = 100 and concurrency

| Setup | Recall@100 (ef 200) | QPS, 8 threads | Filter `recent` (14.4%) | Filter `topic` (0.98%) | Filter `topic_recent` (0.18%) | Range ≥ 0.80 (cap 2048) |
|---|---|---|---|---|---|---|
| Qdrant | 0.9992 / 8.5 ms | 289.6 | 0.9928 / 3.5 ms | 0.9449 / 4.2 ms | 0.9571 / 2.7 ms | 1.0 / 32.5 ms |
| Qdrant + FalkorDB | 0.9990 / 8.4 ms | 307.1 | 0.9433 / 2.9 ms | 0.9440 / 4.0 ms | 0.9612 / 2.5 ms | 1.0 / 30.9 ms |
| Qdrant + Postgres | 0.9991 / 9.0 ms | 278.0 | 0.9901 / 3.5 ms | 0.9449 / 4.4 ms | 0.9713 / 3.4 ms | 1.0 / 32.6 ms |
| Postgres (pgvector) | 0.9873 / 120.6 ms | 1,244 (not trusted, 5.6) | 0.9429 / 7.7 ms (p99 375 ms) | **0.2141 / 843.8 ms** | 1.0 / 51.8 ms | 0.9996 / 2,544 ms |

Values are recall / p50, at ef=100 for the filters.

- **Qdrant's filtered recall is 0.94–0.97 on the narrow topic filters.** That is good but not perfect, and it
  stayed the same in every Qdrant variant we ran later, quantized or not. See
  [12 · Qdrant quantization and Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).
- **The Qdrant + FalkorDB rerun scored 0.9433 on `recent`**, while the first run of the same setup scored 0.9912
  and Qdrant alone 0.9928. We did not investigate this run-to-run difference.
- **Postgres breaks on the 1% topic filter: recall 0.21 at 844 ms.** Our reading, not verified with `EXPLAIN`:
  the HNSW scan returns about `ef_search` candidates and the `WHERE` clause discards most of them, so fewer than
  10 rows survive. Our research notes (`bench/RESEARCH.md`) say pgvector 1.0 turns iterative scans on by default,
  but we did not check that setting at runtime. A published baseline in the same notes shows pgvector at 0.10
  recall on a 1% filter without iterative scan. On the even narrower `topic_recent` filter (0.18%, about 12k
  papers), recall is 1.0 at 52 ms, which looks like the planner switched to the `(kind, year)` btree and an exact
  scan. That is also unverified.
- **Range search in Postgres takes 2.5 s.** pgvector has no native range search, so the adapter fetches the
  2,048 nearest in a `MATERIALIZED` CTE and cuts by distance afterwards.

### 6.4 Graph workloads

| Setup | Graph load s | Graph index s | AGE warm-up s | 2-hop (correct / p50 / p99) | Shortest path ≤ 6 hops | PageRank (top-100 overlap) | WCC (5,561,207 components) |
|---|---|---|---|---|---|---|---|
| Qdrant + FalkorDB | 2,367 | 0 | – | 1.0 / 0.36 ms / 3.7 ms | 1.0 / 2.66 ms (p99 48 ms) | 9.1 s (1.0) | 40.6 s, correct |
| Qdrant + Postgres (AGE) | 1,034 | 305 | 252.1 | 1.0 / 91.2 ms / 2,154 ms | crashed (server out of memory) | unsupported | unsupported |
| Postgres alone (AGE) | 881 | 305 | 202.4 | 1.0 / 31.0 ms / 1,235 ms | crashed (server out of memory) | unsupported | unsupported |
| FalkorDB alone, ArcadeDB, SurrealDB | never reached (vector stage did not finish) | | | | | | |
| Qdrant alone | no graph model; the hybrid uses client-side CSR arrays | | | | | | |

In FalkorDB the graph side is fast and exact: the first wave-1 run gave the same picture (2-hop 0.43 ms, path
2.9 ms, PageRank 10.1 s, WCC 48.1 s, all correct). Apache AGE 1.8 has no built-in PageRank or WCC, and its
variable-length matching first needs the 200–250 s per-connection in-memory copy of the graph described in 5.2.

### 6.5 Hybrid and "one server vs two"

The question behind the pairs was the user's: *"i want to measure how much resources, fast and easy would be to
run two servers compared to just using a single one"*.

| Setup | Servers | Round trips per query | Hybrid recall | p50 | p99 | p50 split: graph / Qdrant |
|---|---|---|---|---|---|---|
| Qdrant alone (CSR adjacency in the client) | 1 | 1 | 0.9994 | **5.4 ms** | 8.7 ms | – |
| Postgres alone (pgvector + `pcites` table) | 1 | 1 | 0.9994 | 286.8 ms | 1,022 ms | – |
| Qdrant + FalkorDB | 2 | 2 | 0.9994 | 1,111 ms | 4,170 ms | 0.49 ms / 1,110 ms |
| Qdrant + Postgres | 2 | 2 | 1.0 | 3,510 ms | 13,254 ms | 1.74 ms / 3,509 ms |

**Why the pairs are slow.** On M the pairs ran their hybrid at 3.8–4.1 ms. On L the graph lookup itself is
sub-millisecond (FalkorDB) or about 2 ms (Postgres's relational `pcites` table), but the Qdrant query that follows
takes 1.1–3.5 s. The same Qdrant, in the same run and before the graph was loaded, answered kNN in 7 ms. Our
explanation is memory contention. Qdrant's files are about 29.5 GiB and its peak about 25 GiB. Once a 17 GiB
FalkorDB or a 52 GiB Postgres is loaded next to it on a 64 GiB host, Qdrant's index pages no longer stay in the
page cache, and its searches go to disk. The evidence we have:

- The split timing places all the time on the Qdrant side.
- The heavier neighbour (Postgres, at its cap) gives the slower hybrid. Earlier Qdrant + Postgres runs show the
  same pattern: 4.5 s when Postgres peaked at 32.4 GiB in wave 2, and 3.5 s in wave 5.
- The follow-up run with int8-quantized Qdrant next to FalkorDB brought the hybrid down to 58 ms (see
  [08](08-Quantization-Licences-and-Embedded-Engines.md)).

We did not measure page faults or disk reads directly, so contention is an explanation, not a measurement.

**Why Qdrant alone wins.** The hybrid query needs only each paper's direct citation neighbours. Held as int32 CSR
arrays in the application, that is about 1.5 GB for 176M edges, read in microseconds. One Qdrant query by point
id with `must_not paper ∈ {own, cited, citing}` then does the rest. No graph database is involved.

### 6.6 Run-to-run consistency

Qdrant's vector numbers were measured seven times across the waves (alone once, in Qdrant + FalkorDB twice, in
Qdrant + Postgres four times), on identical machines:

| Metric | Range across the 7 Qdrant measurements |
|---|---|
| Vector load | 197.98 – 248.93 s |
| HNSW index build | 2,126 – 2,509 s |
| kNN ef=100 recall / p50 | 0.9982 – 0.9989 / 6.68 – 7.71 ms |
| QPS, 8 threads | 278.0 – 318.1 |
| Range ≥ 0.80 p50 | 30.9 – 33.8 ms |

Postgres alone built its HNSW index twice: 10,238 s in wave 3 and 9,843 s in wave 5. kNN at ef=100 gave recall
0.9937 / 42.2 ms and 0.9961 / 40.8 ms. Its vector load took 494.5, 495.8, 503.9 and 497.5 s across the four
waves that got that far.

## 7. What the results meant

**Predictions against measurements:**

| Engine | Predicted | Measured |
|---|---|---|
| Qdrant | ~35 GB | 25.14 GiB (27.0 GB) peak. Fits with room to spare |
| FalkorDB | ~75 GB, out of memory | Out of memory at 52 GiB during the vector index build, after a 1.9 h vector load on about one core |
| SurrealDB | ~170 GB, out of memory | Sat at ~50 of 52 GiB for 5+ h building its index, then hit the 6 h cap. Not viable |
| Postgres | disk-backed | Used the whole 52 GiB cap and ran out of memory in AGE's shortest path. Probably its 12 GB shared buffers plus AGE's per-connection in-memory graph and the path search itself; we did not break the memory down |
| ArcadeDB | disk-backed | 41 GiB peak, under the cap, but its index (LSM_VECTOR) was not built in 2 h on 8 vCPU. It might finish with more time |

Measuring on a constrained box answered two questions at once: which engines can serve L on hardware we would
actually pay for, and how much headroom the winners have. Published benchmarks run on generous fixed machines and
could not have told us either. Here an out-of-memory result is itself a result.

**Specific lessons from this phase:**

- **Index build time is a first-class cost.** Qdrant built its index in 35–42 min on 8 vCPU. pgvector took 2.7 h,
  ArcadeDB did not finish in 2 h, SurrealDB not in 5+ h, and FalkorDB died. For a corpus that grows and gets
  re-embedded, that difference decides how fast we can rebuild after a model change.
- **Two servers on one box is not free.** The pairs were the best design on M (less total memory, faster to load).
  On L, sharing one 64 GiB host turned a 5 ms query into 1–3.5 s. Either the servers get separate machines, or the
  vector side has to shrink.
- **"Graph database" was more than the workload needed.** The query our research tool actually runs, the hybrid
  "missing citations" question, needs only one-hop neighbours. That fits in a 1.5 GB array. Real graph analytics
  (multi-hop, shortest path, PageRank, WCC) worked well only in FalkorDB, and those are batch questions, not
  per-request ones.
- **Correctness checks caught a silent bug.** Without ground truth for every graph query, the AGE cache bug would
  have shown up as "Postgres graph queries take 2 ms", which is wrong and flattering.

## 8. Cost

The instance price was $0.4713/h on demand. The figures below were tracked during the session. AWS stops
listing terminated instances after a while, so the final figure is an estimate from instance-hours.

- At 22:13 UTC, about 26 instance-hours had been used, roughly **$14** (compute plus ~$0.075/h per instance for
  the gp3 volume, as estimated in the session).
- Final: **about $20** for all five waves, under the ~$23 cap.
- S3: the 26 GB of L data costs about $0.60 a month while kept.

Our reconstruction of instance-hours from the launch and exit times in the session log is accurate to a few
minutes per instance:

| Setup | Wave(s) | Instance-hours (approx.) | Outcome |
|---|---|---|---|
| Qdrant alone | 1 | 0.9 | reported |
| Qdrant + FalkorDB | 1, 3 | 1.7 + 1.6 | wave 3 reported |
| FalkorDB alone | 1 | 3.0 | out of memory |
| ArcadeDB | 1 | 3.6 | index time limit |
| SurrealDB | 1 | 6.0 | 6 h cap |
| Postgres alone | 1, 2, 3, 4, 5 | <0.1 + 1.7 + 3.3 + 2.0 + 4.7 | wave 5 reported |
| Qdrant + Postgres | 1, 2, 3, 4, 5 | <0.1 + 1.6 + 3.3 + 1.6 + 1.8 | wave 5 reported |
| **Total** | 16 launches | **≈ 37** | ≈ $17 compute at $0.4713/h, plus disk ≈ $20 |

About 15 of those ~37 instance-hours went to runs that were later superseded: the Postgres reruns forced by the
AGE bug and the out-of-memory crash, and the first Qdrant + FalkorDB run. Each relaunch was a deliberate trade:
a few dollars for a result we could trust.

## 9. "So far, what are the viable solutions?"

The user asked this at 00:44 UTC on 2026-12-18, while the two Postgres reruns were still going. The answer at
that point:

| Setup | Verdict then |
|---|---|
| **Qdrant alone** | **Viable, the best so far.** 27 GB peak, ready in 42 min, about 7 ms kNN at recall 0.999, filters work, hybrid 5.4 ms |
| **Qdrant + FalkorDB** | **Viable, with a caveat.** Graph excellent (all correct, 2-hop 0.4 ms, path 2.7 ms, PageRank 9 s), but hybrid 1.1 s from memory contention |
| Postgres (alone or + Qdrant) | **Doubtful.** 2.8 h index build, 42 ms kNN, AGE ran out of memory on shortest path |
| FalkorDB alone | **Not viable at 64 GB.** Everything in RAM; it would need about 75 GB |
| SurrealDB | **Not viable.** Still building its index after 5 h, at its memory cap |
| ArcadeDB | **Not viable as tested.** Index not built in 2 h; under the memory cap, so it might finish with more time |

Two points from that answer carried forward:
- **Qdrant alone does not need a graph database** for the queries our tool runs. Qdrant plus a citation list in
  the application (or in DuckDB) is the simplest and cheapest option, and it fits a 64 GB machine with room to
  spare.
- **FalkorDB is worth adding for real graph analytics**, but either on its own machine (its graph used about
  18 GB) or next to a smaller Qdrant. We estimated int8 quantization would take Qdrant's vectors from about 28 GB
  to about 7 GB. That was an estimate, not yet tested.

The answer also noted that on M, where every engine finished, FalkorDB alone was the best single server. It is a
fair choice while the data stays around a tenth of L.

When Postgres alone finished at 04:58 UTC, the ranking became final:

| Setup | Final verdict for this phase |
|---|---|
| **Qdrant alone** | **Best.** kNN 7 ms, hybrid 5.4 ms, 25 GiB peak, ready in 42 min. Citation lookups come from arrays in the application |
| Qdrant + FalkorDB | **Viable if we need real graph analytics.** Hybrid 1.1 s until the memory contention is solved |
| Postgres alone | **Works but weak.** kNN 41 ms, 1% filter recall 0.21, range 2.5 s, shortest path crashes, about 3 h to set up. Hybrid 287 ms is decent for one server. Only worth it if Postgres is already there |
| Qdrant + Postgres | **The weakest pair.** Postgres takes so much memory that Qdrant's half of the hybrid slows to 3.5 s |
| FalkorDB alone, ArcadeDB, SurrealDB | **Not viable at this size** on this machine |

## 10. What we decided next

The session closed the EC2 task in our tracker with *"L tier done on r8g.2xlarge (64 GiB, 52g cap), 7 setups,
~$20, all instances terminated"*. It saved the L results and the AGE finding as persistent notes. Three
follow-ups were offered, none to be launched without approval: Qdrant with int8 quantization (estimated $1–2),
more engines (LanceDB, DuckDB, LadybugDB and others), and deleting the L data from S3.

The user picked the first: *"add a qdrant int8 quantization run with falkordb"*. That run, which removed the
contention (hybrid 1.1 s → 58 ms, Qdrant peak 25 → 14.6 GiB), is covered in
[08 · Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md). Later spikes
revisited L with file-based engines ([10](10-Spike-LanceDB-DuckDB-Files-at-L.md)) and with smaller Qdrant
quantizations plus plain Postgres tables ([12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)). The final
stack is in [13 · Final architecture and decision log](13-Final-Architecture-and-Decision-Log.md).

## 11. Reproducing the L runs

You need the L tier files (see the README for data availability: the OpenAlex-derived vectors may not be
redistributable), an AWS account, an S3 bucket and an EC2 instance role that can read and write a prefix in it.
Add `AmazonSSMManagedInstanceCore` to the role if you want to inspect live instances.

```bash
# 1. Build the tier locally (GPU optional: falls back to CPU). Lmini first, to test the code paths.
BENCH_TIER=Lmini BENCH_FILES=10 uv run --group bench --group gt python bench/export_l.py
bench/queue.sh Lmini 12g postgres falkordb arcadedb surrealdb qdrant qdrant+falkordb qdrant+postgres
uv run --group bench --group gt python bench/export_l.py          # writes data/bench/L (26 GB)

# 2. Edit bench/aws/config.sh: region, BUCKET=<bucket>, PREFIX, ROLE, INSTANCE_TYPE, MEM, ENGINES.
cd bench/aws
./upload.sh                                  # code + data/bench/L to s3://<bucket>/<prefix>/bench/
./launch.sh                                  # one self-terminating instance per setup
ENGINES="postgres qdrant+postgres" ./launch.sh   # relaunch a subset
./watch.sh                                   # instance states + log tails
./pull.sh                                    # merge S3 results into data/bench/results.jsonl
cd ../.. && uv run python bench/report.py L  # tables (latest run per setup)
```

Check `.last-instance` and the EC2 console for any instance still running when you are done. `MAX_MINUTES`
bounds the cost of each instance, but not the number of times you relaunch.

---

## Sources

- Code: `bench/export_l.py`, `bench/run.py`, `bench/report.py`, `bench/common.py`, `bench/engines/postgres.py`,
  `bench/engines/combo.py`, `bench/engines/qdrant.py`, `bench/engines/arcadedb.py`, `bench/docker/compose.yml`,
  `bench/aws/{config,upload,launch,userdata,watch,pull}.sh`, `bench/RESEARCH.md` (versions, licences, pgvector
  filtered-recall baseline).
- Data and results: `data/bench/results.jsonl` (rows with `tier == "L"`), `data/bench/L/manifest.json`,
  `data/bench/L/gt_graph.json`, `data/bench/logs/export_L.log` (the failed first export).
- Session transcript extracts: phase 3 (main source: launch, waves 1–5, AGE bug, crash handling, the
  viable-solutions answer), phase 2 (L export run, Lmini, original EC2 plan),
  phase 4 (final Postgres results, final ranking, cost, the int8 request).
- Saved notes: `memories.md` entries `db-bench-sizing`, `db-bench-l-results`, `db-bench-age-vle-cache`.
