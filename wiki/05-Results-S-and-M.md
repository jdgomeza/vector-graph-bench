# 05 · Results: S and M (and Lmini)

This page has the complete results for the server engines on the two laptop tiers, S and M, and on Lmini, the
small L-shaped tier we used to test the L code paths before paying for EC2. It also has the answer to the user's
"two servers vs one" question at these sizes.

The embedded engines (DuckDB, LanceDB, LadybugDB) were run on M two days later with a different harness mode.
Their results are in [08 · Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md).
How each engine was loaded and queried, and every quirk behind the numbers, is in
[04 · Engines and harness](04-Engines-and-Harness.md). The workloads are defined in
[03 · Benchmark methodology](03-Benchmark-Methodology.md).

## Setup for every number on this page

- **Machine:** a laptop (arm64) running Docker with a 31 GiB, 14-CPU VM. Other containers in the VM were idle; we
  checked their memory before raising any cap.
- **One setup at a time**, through `bench/queue.sh`, each in a fresh container with an empty volume.
- **Caps:** 8 CPUs for every container. Memory: 12 GiB on S, 16 GiB on M (SurrealDB rerun at 24 GiB), 12 GiB on
  Lmini. No swap. In the two-server setups each container gets its own cap.
- **Engine memory settings:** Postgres `shared_buffers` 3 GB, `maintenance_work_mem` 4 GB, `shm_size` 6g.
  ArcadeDB JVM heap 7g on S and Lmini, 10g on M. Full list in [04](04-Engines-and-Harness.md#docker-memory-and-cpu-caps).
- **Date:** S and M ran on 2026-12-16 (local time); Lmini the same evening. Some S runs were repeated that evening
  as a regression check after the L changes, and they matched. The tables show the latest run of each setup.
- **Client:** the Python runner on the host, talking to the containers through Docker's published ports.

Reading the tables:

- **recall@10**: the fraction of the true 10 nearest neighbours returned, with a 1e-4 tie tolerance (duplicate claim
  texts share a vector).
- **p50 / p99**: the median and 99th-percentile latency of 1,000 sequential queries, after 50 warm-up queries.
- **QPS 1 client**: 1,000 queries divided by their summed latency. **QPS 8 threads**: 3,000 queries over 8 threads
  with one connection each, at ef=100.
- **Graph cells** read "fraction correct / p50". 1 means every answer matched the reference.
- **Memory** is the peak of `docker stats` during the whole run. **Storage** is the data volume. For Postgres it is
  `pg_database_size`. For FalkorDB it is Redis `used_memory`, because it runs without persistence. All sizes are
  GiB (2^30 bytes). Messages written during the session said "GB" for the same numbers.

| Tier | Vectors (1024-d, cosine) | Graph | Filters (selectivity) |
|---|---|---|---|
| S | 56,334 claims | 304,756 nodes, 854,422 edges | finding 41.87%, gap 5.16%, gap ≥ 2024 1.49% |
| M | 678,938 claims | 2,613,164 nodes, 12,521,432 edges | finding 49.09%, gap 4.03%, gap ≥ 2024 1.37% |
| Lmini | 50,000 papers (first 10 L vector files) | 251,838 papers, 265,090 cites | recent 0.05%, topic 5.22%, topic + recent 0.00% |

Dataset details are in [02 · Data inventory and tiers](02-Data-Inventory-and-Tiers.md).

## S: the small tier

S is the electrochemistry claim graph. At this size the numbers mostly measure per-query overhead. We used S to
get every adapter correct, and every engine ended up answering every graph query correctly.

### kNN, k=10

| engine | ef | recall@10 | p50 ms | p99 ms | QPS 1 client |
|---|---|---|---|---|---|
| postgres | 40 | 0.9951 | 1.272 | 2.456 | 770.6 |
| postgres | 100 | 0.9982 | 2.236 | 3.351 | 442.4 |
| postgres | 200 | 0.9995 | 3.647 | 5.465 | 273.4 |
| falkordb | 100 (fixed) | 0.9955 | 1.849 | 3.771 | 486.1 |
| arcadedb | 40 | 0.9778 | 2.487 | 4.057 | 399.2 |
| arcadedb | 100 | 0.9908 | 2.612 | 4.449 | 372.6 |
| arcadedb | 200 | 0.995 | 3.148 | 4.753 | 312.6 |
| surrealdb | 40 | 0.9886 | 1.299 | 2.286 | 709.8 |
| surrealdb | 100 | 0.997 | 1.864 | 2.762 | 527.1 |
| surrealdb | 200 | 0.9988 | 2.671 | 4.017 | 369.5 |
| qdrant | 40 | 0.9943 | 1.351 | 1.805 | 725 |
| qdrant | 100 | 0.9995 | 2.29 | 3.475 | 423.7 |
| qdrant | 200 | 0.9999 | 3.58 | 4.881 | 277.6 |
| qdrant+falkordb | 40 / 100 / 200 | 0.9942 / 0.9993 / 1 | 1.449 / 2.359 / 3.59 | 2.494 / 3.684 / 5.37 | 659.7 / 413.3 / 275.8 |
| qdrant+postgres | 40 / 100 / 200 | 0.9935 / 0.9994 / 0.9999 | 1.434 / 2.267 / 3.533 | 2.668 / 3.058 / 5.244 | 657.1 / 432.4 / 280.1 |

### Vector extras (S)

| engine | load s | index s | recall@100 | QPS 8 threads | filter finding: recall / p50 ms | filter gap | filter gap ≥ 2024 | range ≥ 0.80 | vector storage GiB |
|---|---|---|---|---|---|---|---|---|---|
| postgres | 1.42 | 63.83 | 0.992 | 2,987 | 0.9897 / 2.244 | 1 / 7.375 | 1 / 1.904 | 1 / 170 | 0.732 |
| falkordb | 44.11 | 32.32 | 0.9476 | 1,689 | 0.9335 / 1.841 | 0.8694 / 4.946 | 0.9117 / 10.71 | 1 / 10.69 | 0.586 |
| arcadedb | 43.99 | 11.2 | 0.9622 | 1,418 | 0.9913 / 4.13 | 0.9981 / 18.5 | 0.9993 / 39.62 | 1 / 12.49 | 0.271 |
| surrealdb | 16.16 | 21.7 | 0.9887 | 2,481 | 0.9983 / 6.816 | 1 / 4.583 | 0.9999 / 39.27 | 1 / 31.26 | 0.928 |
| qdrant | 1.78 | 11.08 | 0.9997 | 1,383 | 0.9933 / 1.834 | 1 / 1.078 | 1 / 0.74 | 1 / 9.523 | 0.494 |
| qdrant+falkordb | 1.74 | 11.41 | 0.9996 | 1,370 | 0.9909 / 1.908 | 1 / 1.207 | 1 / 0.756 | 1 / 9.412 | 0.497 |
| qdrant+postgres | 1.76 | 11.07 | 0.9997 | 1,420 | 0.9921 / 1.83 | 1 / 1.178 | 1 / 0.729 | 1 / 9.352 | 0.502 |

### Graph and hybrid (S)

| engine | graph load s | 2-hop | shortest path | 3-hop expand | answered | independent | PageRank (top-100 overlap) | WCC | hybrid recall / p50 / p99 ms |
|---|---|---|---|---|---|---|---|---|---|
| postgres (AGE) | 2.02 | 1 / 0.353 ms | 1 / 5.429 ms | 1 / 2.6 ms | 0.289 s | 0.098 s | unsupported | unsupported | 0.9994 / 2.308 / 7.068 |
| falkordb | 6.11 | 1 / 0.276 ms | 1 / 0.27 ms | 1 / 0.287 ms | 0.082 s | 0.042 s | 0.005 s (1.0) | 0.035 s | 0.9994 / 1.89 / 2.704 |
| arcadedb | 12.44 | 1 / 1.137 ms | 1 / 1.066 ms | 1 / 1.032 ms | 0.186 s | 0.327 s | 1.173 s (0.2, whole graph) | 0.301 s | 0.9958 / 28.73 / 43.44 |
| surrealdb | 28.86 | 1 / 0.861 ms | 1 / 84 ms | 1 / 1.171 ms | 15.92 s | 0.369 s | unsupported | unsupported | 0.9988 / 7.833 / 10.89 |
| qdrant | – (no graph) | – | – | – | – | – | – | – | 0.9982 / 2.43 / 3.185 (client-side citations) |
| qdrant+falkordb | 6.5 | 1 / 0.279 ms | 1 / 0.275 ms | 1 / 0.286 ms | 0.073 s | 0.042 s | 0.006 s (1.0) | 0.034 s | 0.9988 / 2.933 / 4.621 |
| qdrant+postgres | 2.04 | 1 / 0.377 ms | 1 / 5.226 ms | 1 / 2.609 ms | 0.287 s | 0.142 s | unsupported | unsupported | 0.9994 / 3.946 / 7.25 |

Every whole-graph result (`answered` = 15,192, `independent` = 651, WCC = 3,682 components) matched the reference
for every engine that supports the query.

### What S showed

- **Getting there took work.** Before these numbers were right, AGE needed undirected patterns split in two (one
  query went from over 5 minutes to 3 ms), typed CSV loads and a path-length workaround. SurrealDB needed fixes to
  its shortest path (54% correct at first) and 3-hop expansion (13%). ArcadeDB's PageRank and WCC first returned
  0.0 overlap and 0 components. The details are in [04](04-Engines-and-Harness.md).
- **Vector search is close across engines** at this size: recall 0.991–0.9995 at ef=100, medians of 1.8–2.6 ms.
  Postgres had the highest 8-thread throughput (2,987 QPS), but only after we fixed a harness bug that opened a
  connection per query. The first, wrong value was 432.7.
- **Filtering already separated the engines.** FalkorDB has no prefilter, so its post-filtered recall was
  0.87–0.93. ArcadeDB prefilters correctly but slows as the filter narrows (4.1 → 39.6 ms).
- **Graph:** FalkorDB answered everything in about 0.28 ms. SurrealDB's shortest path (84 ms) and `answered`
  (15.9 s) were the first warning signs.
- **ArcadeDB's PageRank is not comparable.** `algo.pagerank` cannot be limited to papers and citations, so it ranks
  the whole graph. Only 20% of its top 100 papers match the reference.
- **ArcadeDB's 7.33 GiB peak is its fixed JVM heap**, not its data (0.27 GiB of vector storage).

## M: the medium tier

M is the full claim store: 679k claim vectors, papers with citations, works, entities and claim-to-claim links.
This is the tier where the engines diverged.

### kNN, k=10 (M)

| engine | ef | recall@10 | p50 ms | p99 ms | QPS 1 client |
|---|---|---|---|---|---|
| postgres | 40 | 0.9909 | 3.034 | 4.853 | 329.3 |
| postgres | 100 | 0.9947 | 4.886 | 7.7 | 206.1 |
| postgres | 200 | 0.9969 | 7.928 | 12.96 | 125.6 |
| falkordb | 100 (fixed) | 0.9897 | 1.826 | 3.738 | 504 |
| arcadedb | 40 | 0.9662 | 4.777 | 13.9 | 189.5 |
| arcadedb | 100 | 0.9827 | 5.571 | 11.15 | 167.6 |
| arcadedb | 200 | 0.99 | 6.746 | 19.74 | 139.4 |
| surrealdb (24 GiB) | 40 | 0.9821 | 1.629 | 3.458 | 573.7 |
| surrealdb (24 GiB) | 100 | 0.9916 | 2.278 | 4.144 | 421.4 |
| surrealdb (24 GiB) | 200 | 0.9955 | 3.165 | 5.638 | 310.9 |
| qdrant | 40 | 0.9879 | 1.864 | 3.225 | 510.3 |
| qdrant | 100 | 0.9966 | 3.107 | 4.301 | 313.3 |
| qdrant | 200 | 0.9982 | 5.177 | 7.176 | 192.2 |
| qdrant+falkordb | 40 / 100 / 200 | 0.9884 / 0.9963 / 0.9989 | 1.661 / 3.16 / 5.103 | 2.933 / 5.554 / 6.711 | 570.4 / 307.7 / 194.7 |
| qdrant+postgres | 40 / 100 / 200 | 0.9878 / 0.9967 / 0.9993 | 1.792 / 3.131 / 5.008 | 2.871 / 5.09 / 7.212 | 521.1 / 311 / 196.9 |

### Vector extras (M)

| engine | load s | index s | recall@100 | QPS 8 threads | filter finding (49%): recall / p50 ms | filter gap (4.0%) | filter gap ≥ 2024 (1.4%) | range ≥ 0.80 | vector storage GiB |
|---|---|---|---|---|---|---|---|---|---|
| postgres | 22.47 | 156.7 | 0.9873 | 1,249 | 0.9822 / 4.978 | 0.9551 / 21.12 | 1 / 25.73 | 0.9976 / 76.1 | 8.64 |
| falkordb | 543.7 | 477.1 | 0.9399 | 1,625 | 0.8507 / 2.108 | 0.7274 / 6.508 | 0.7429 / 13.74 | 0.9999 / 12.92 | 6.94 (in memory) |
| arcadedb | 509.8 | 190.2 | 0.9558 | 900.2 | 0.9844 / 9.227 | 0.9941 / 79.72 | 0.9955 / 190.8 | 0.9995 / 30.37 | 3.26 |
| surrealdb (24 GiB) | 195.8 | 294.6 | 0.9806 | 2,425 | 0.9938 / 24.91 | 0.9984 / 42.46 | 0.9994 / 90.29 | 0.9999 / 40.72 | 10.84 |
| qdrant | 15.7 | 172.2 | 0.9971 | 951.3 | 0.9834 / 3.124 | 0.9983 / 2.148 | 0.9727 / 1.788 | 1 / 18.58 | 3.11 |
| qdrant+falkordb | 15.07 | 171 | 0.9972 | 991.5 | 0.9797 / 3.111 | 0.998 / 2.073 | 0.9812 / 2.273 | 1 / 18.05 | 3.11 |
| qdrant+postgres | 15.12 | 172.8 | 0.9974 | 990.3 | 0.9795 / 2.944 | 0.9981 / 2.157 | 0.9786 / 2.151 | 1 / 17.82 | 3.12 |

Range search at 0.80 returns 13.5 hits per query on average at M (the largest result set is 1,223, well under the
2,048 cap). Precision was 1.0 for every engine.

### Graph and hybrid (M)

| engine | graph load s | graph index s | 2-hop | shortest path | 3-hop expand | answered | independent | PageRank (overlap) | WCC | hybrid recall / p50 / p99 ms |
|---|---|---|---|---|---|---|---|---|---|---|
| postgres (AGE) | 32.89 | 14.36 | 1 / 0.731 ms | 1 / 335.4 ms | 1 / 39.4 ms | 0.924 s | 5.897 s | unsupported | unsupported | 0.9943 / 8.48 / 30.73 |
| falkordb | 94.89 | 0 | 1 / 0.342 ms | 1 / 0.584 ms | 1 / 0.365 ms | 2.122 s | 2.672 s | 0.108 s (1.0) | 0.654 s | 0.9974 / 2.181 / 2.723 |
| arcadedb | 201.1 | 0 | 1 / 0.995 ms | 1 / 1.932 ms | 1 / 1.1 ms | 6.858 s | 44.36 s | 8.679 s (0.33, whole graph) | 1.217 s | 0.9943 / 242.3 / 303.8 |
| surrealdb (24 GiB) | 429.2 | 8.89 | 1 / 1.34 ms | 1 / 6,552 ms | 1 / 1.315 ms | 261.8 s | 111.3 s | unsupported | unsupported | 0.9964 / 11.79 / 18.18 |
| qdrant | – (no graph) | – | – | – | – | – | – | – | – | 0.9937 / 3.209 / 4.52 (client-side citations) |
| qdrant+falkordb | 98.93 | 0 | 1 / 0.282 ms | 1 / 0.54 ms | 1 / 0.31 ms | 2.016 s | 2.816 s | 0.108 s (1.0) | 0.729 s | 0.9958 / 3.849 / 6.565 |
| qdrant+postgres | 32.23 | 11.36 | 1 / 0.723 ms | 1 / 317.7 ms | 1 / 37.96 ms | 0.892 s | 5.927 s | unsupported | unsupported | 0.9948 / 4.135 / 5.706 |

Every engine got every per-item graph answer right, with no timeouts, and the whole-graph counts matched
(`answered` = 152,010, `independent` = 307,452, WCC = 10,843 components).

### Resources and wall clock (M)

| setup | load + index, all data (s) | peak memory GiB | total storage GiB | whole run, wall clock |
|---|---|---|---|---|
| postgres | 226.4 | 7.44 | 11.34 | 8 min 18 s |
| falkordb | 1,115.7 | 7.35 | 7.65 (in memory) | 19 min 34 s |
| arcadedb | 901.0 | 10.86 (10 GiB heap) | 4.30 | 23 min 33 s |
| surrealdb (24 GiB cap) | 928.5 | 16.73 | 15.03 | 57 min 42 s |
| qdrant | 187.9 | 3.39 | 3.11 | 4 min 4 s |
| qdrant+falkordb | 285.0 | 4.15 (Qdrant 4.05, FalkorDB 1.10) | 3.91 | 5 min 47 s |
| qdrant+postgres | 231.5 | 6.00 (Qdrant 3.86, Postgres 4.99) | 5.82 | 6 min 17 s |

The wall clock is from the queue log, start to exit of each setup's run (container start, load, index, every query,
teardown). For Postgres it is the successful rerun.

### Failures and reruns on M

Four runs failed on the way. Each failure and its fix is part of the result:

1. **Postgres, 30 s in.** The parallel HNSW build could not resize its shared-memory segment to 4,291,941,280
   bytes: the container's `shm_size` was 2g. We set it to 6g and reran.
2. **SurrealDB, first attempt.** The Python client gave up after its default 30 s while the server was still
   building the vector index. Loads and index builds now wait without limit.
3. **SurrealDB at 16 GiB: out of memory.** The vector suite finished (10.84 GiB of storage). The server then
   dropped the connection while loading the graph edges, with memory at 15.96 GiB of the 16 GiB cap. We kept that
   as the 16 GiB result. The log is `data/bench/logs/surrealdb-M-16g-oom.log`.
4. **SurrealDB at 24 GiB: finished** with every answer correct and a peak of 16.73 GiB. The 16 GiB cap the other
   engines had was too small for it.

The two SurrealDB runs also disagree on their vector numbers, although the vector suite ran before either one hit
memory trouble:

| SurrealDB on M | 16 GiB cap | 24 GiB cap |
|---|---|---|
| Vector load / index build | 192.6 s / 421.1 s | 195.8 s / 294.6 s |
| kNN ef=100 recall / p50 | 0.992 / 3.949 ms | 0.9916 / 2.278 ms |
| QPS 8 threads | 1,628.6 | 2,425.2 |
| Filter gap ≥ 2024 recall / p50 | 0.9994 / 195.5 ms | 0.9994 / 90.3 ms |

We did not investigate the gap. A plausible cause is memory pressure near the 16 GiB cap, but that is conjecture.
The tables above use the 24 GiB run.

### What M showed

- **FalkorDB was the fastest graph engine and the fastest hybrid**: 2-hop 0.34 ms, shortest path 0.58 ms, PageRank
  0.1 s with the exact top 100, hybrid 2.2 ms. Its weak spots were filtered search (post-filter recall 0.73–0.85),
  recall@100 0.94 (ef fixed at 100), and loading: 9 minutes of vectors plus 8 minutes of index build through the
  Python client.
- **ArcadeDB stayed accurate on filters** (0.984–0.996) but slowed sharply as they narrowed (9 → 191 ms). Its
  hybrid needs three calls and a client-side sort: 242 ms. Its PageRank still cannot be compared (overlap 0.33).
- **Postgres loaded fastest of the four multi-model servers** (22 s for the vectors, 2.6 min for the HNSW build)
  and kept filtered recall at 0.955–1.0. Its graph side slowed with size: shortest path 335 ms (FalkorDB:
  0.58 ms), 3-hop expansion 39 ms, hybrid 8.5 ms with a 31 ms p99. On disk it needed 8.6 GiB for the vectors and
  11.3 GiB in total, second only to SurrealDB.
- **SurrealDB had the highest 8-thread throughput** (2,425 QPS) but the weakest graph side: shortest path 6.6 s,
  `answered` 262 s and `independent` 111 s. That is about 120× and 40× FalkorDB's times. It also had the biggest
  memory peak (16.7 GiB) and the most storage (15.0 GiB).
- **Qdrant was the best vector engine:** recall 0.997 at 3.1 ms (ef=100), recall@100 0.997, and filtered searches
  at about 2–3 ms with recall 0.97–0.998. Postgres needed 21–26 ms for the narrow filters; FalkorDB dropped to
  0.73–0.74 recall. It also had the smallest footprint (3.4 GiB peak, 3.1 GiB on disk). One number we did not
  explain: its 8-thread throughput (951 QPS) was the second lowest. A plausible cause is the Python gRPC client in
  the harness, but we did not test that, so it is conjecture.

## One server vs two

The user's question was "how much resources, fast and easy would be to run two servers compared to just using a
single one". The setups are described in [04](04-Engines-and-Harness.md#two-servers-vs-one-how-we-measured-it).

### On M

| Setup | Servers | Ready (load + index everything) | Peak memory | Storage | Hybrid p50 / p99 | Hybrid recall | Round trips |
|---|---|---|---|---|---|---|---|
| FalkorDB alone | 1 | 1,116 s (18.6 min) | 7.35 GiB | 7.65 GiB | **2.18 / 2.72 ms** | 0.9974 | 1 |
| Qdrant + FalkorDB | 2 | **285 s (4.8 min)** | **4.15 GiB** (Qdrant 4.05 + FalkorDB 1.10) | **3.91 GiB** | 3.85 / 6.57 ms | 0.9958 | 2 |
| Postgres alone | 1 | 226 s (3.8 min) | 7.44 GiB | 11.34 GiB | 8.48 / 30.73 ms | 0.9943 | 1 |
| Qdrant + Postgres | 2 | 232 s (3.9 min) | 6.00 GiB (Qdrant 3.86 + Postgres 4.99) | 5.82 GiB | **4.14 / 5.71 ms** | 0.9948 | 2 |
| ArcadeDB alone | 1 | 901 s | 10.86 GiB | 4.30 GiB | 242.3 / 303.8 ms | 0.9943 | 1 |
| SurrealDB alone (24 GiB) | 1 | 929 s | 16.73 GiB | 15.03 GiB | 11.79 / 18.18 ms | 0.9964 | 1 |
| Qdrant alone (citations in the client) | 1 | 188 s | 3.39 GiB | 3.11 GiB | 3.21 / 4.52 ms | 0.9937 | 1 |

The peak for a pair is the peak of the two containers' summed memory, which is why it is lower than the two
per-container peaks added up.

What we read from it at the time:

- **Resources:** both pairs used less memory and less storage than the matching single server. Without vectors,
  FalkorDB's graph fitted in 1.1 GiB, against 7.4 GiB with them.
- **Speed, FalkorDB:** FalkorDB alone answered the hybrid query fastest. The second round trip cost the pair about
  1.7 ms at the median and about 3.8 ms at p99. But the pair was ready about 4× sooner, because FalkorDB's own
  vector load and index build take about 17 minutes on M (1,021 s), and Qdrant's take about 3 (188 s).
- **Speed, Postgres:** here two servers won on the hybrid query as well: 4.1 ms against 8.5 ms at the median, and
  5.7 ms against 30.7 ms at p99.
- **Graph answers are unchanged:** the graph side of each pair gave the same correct answers, at the same speed,
  as the engine alone.
- **Ease (judgement, not measured):** about 50 lines of glue code plus a 6-line citation lookup per graph engine.
  Two calls per hybrid query. Every claim id written to two systems and kept in sync. Two services to run, back up
  and tune instead of one.

### On S and Lmini

The pattern is the same, but the gaps are small:

| Tier | Single servers: ready / peak / hybrid p50 | Pairs: ready / peak / hybrid p50 |
|---|---|---|
| S | 67–83 s / 0.84–7.33 GiB / 1.89–28.7 ms (Postgres 2.31, FalkorDB 1.89) | 15.8–19.6 s / 1.09–1.20 GiB / 2.93–3.95 ms |
| Lmini (12 GiB) | 43.5–60.6 s / 0.89–7.30 GiB / 1.37–6.41 ms (Postgres 3.68, FalkorDB 1.37) | 11.3–12.1 s / 0.97–1.05 GiB / 2.29–2.38 ms |

On the Lmini reruns of 2026-12-17 (8 GiB cap), the runner timed each round trip separately. The median graph lookup
took 0.438 ms (FalkorDB) and 0.369 ms (Postgres). The Qdrant search took 2.183 ms and 2.072 ms. Almost all of the
pair's hybrid time is the vector search.

## Lmini: testing the L code paths

L puts the vectors on papers rather than claims, has no claim-level workloads, and is about 10× larger than M. That
needed adapter changes: vectors on the paper label, memory-mapped vectors, sliced graph loads, compact CSR
adjacency for Qdrant alone, and CSV chunks for Postgres. Before spending money on EC2 we built **Lmini** with the
same exporter, from the first 10 L vector files, and ran all seven setups on it, then reran four adapters on S to
check for regressions.

| engine | kNN ef=100 recall / p50 | QPS 8 threads | filter recent (0.05%) | filter topic (5.2%) | 2-hop | shortest path | PageRank (overlap) | WCC | hybrid recall / p50 | peak GiB |
|---|---|---|---|---|---|---|---|---|---|---|
| postgres | 0.9995 / 1.458 ms | 4,271 | 1 / 0.471 ms | 1 / 5.145 ms | 1 / 0.504 ms | 1 / 15.13 ms | unsupported | unsupported | 1 / 3.678 ms | 1.66 |
| falkordb | 0.999 / 1.53 ms | 1,745 | 0.2051 / 13.4 ms | 0.2823 / 3.733 ms | 1 / 0.296 ms | 1 / 0.444 ms | 0.026 s (1.0) | 0.067 s | 1 / 1.365 ms | 0.89 |
| arcadedb | 0.9987 / 2.261 ms | 1,458 | 1 / 116.8 ms | 0.9813 / 24.06 ms | 1 / 0.827 ms | 1 / 1.246 ms | 0.766 s (1.0) | 0.197 s | 1 / 3.874 ms | 7.30 |
| surrealdb | 0.9995 / 1.57 ms | 2,488 | 1 / 471 ms | 1 / 3.878 ms | 1 / 0.967 ms | 1 / 1,353 ms | unsupported | unsupported | 1 / 6.407 ms | 2.01 |
| qdrant | 0.9993 / 1.819 ms | 2,472 | 1 / 0.571 ms | 1 / 0.961 ms | – | – | – | – | 1 / 1.872 ms | 0.88 |
| qdrant+falkordb | 0.9996 / 1.796 ms | 2,592 | 1 / 0.585 ms | 1 / 0.97 ms | 1 / 0.307 ms | 1 / 0.43 ms | 0.028 s (1.0) | 0.069 s | 1 / 2.383 ms | 0.97 |
| qdrant+postgres | 0.9999 / 1.824 ms | 2,578 | 1 / 0.574 ms | 1 / 1.001 ms | 1 / 0.516 ms | 1 / 15.82 ms | unsupported | unsupported | 1 / 2.293 ms | 1.05 |

These are the 12 GiB runs of 2026-12-16 (ArcadeDB: its rerun after the schema fix). Notes:

- **The third filter, topic + recent, matches no vector in Lmini** (selectivity 0.00%), so every engine shows
  recall 0 for it. That is an artefact of the small subset, not an engine failure, and it is left out of the table.
  On full L the filter matches 0.18% of the vectors.
- **ArcadeDB's first Lmini run failed** on the schema step (`similar_to` does not exist in L). This was the bug the
  Lmini run was meant to catch before EC2.
- **ArcadeDB's PageRank overlap is 1.0 here**, because the graph is only papers and cites. Its whole-graph
  PageRank is the right one on L-shaped data.
- **FalkorDB's post-filter collapsed** on the rare filters (recall 0.21 and 0.28).
- **SurrealDB's shortest path already took 1.35 s** at the median on 265k edges. We expected it to hit the 30 s
  per-query timeout on L's 176M edges.
- The 2026-12-17 reruns at 8 GiB (Postgres and both pairs, to check the AGE cache fix described in
  [04](04-Engines-and-Harness.md)) gave the same answers. Postgres's shortest path took 19.06 ms there, with a
  0.17 s `graph_warm` step. Those reruns are what `bench/report.py Lmini` prints today, because it keeps only the
  latest run.

## Against published numbers

`bench/RESEARCH.md` collected the closest published baselines before we started. None covers our engines at our
sizes with our embedding model. No published vector numbers existed for FalkorDB, ArcadeDB or SurrealDB, and
nobody published combined vector + graph numbers. The nearest comparable is Percona's pgvector 0.8.6 run on 990k
OpenAI vectors (1536-d) in a 64-CPU, 120 GB container: 462 QPS from one client at ≥ 0.95 recall@10, and recall
0.10 under a 1% filter without iterative scan. On M, pgvector 1.0 on 8 CPUs gave 206 QPS from one client at
recall 0.995 (ef=100), and recall 1.0 on a 1.37% filter. The setups differ in pgvector version, dimensions,
hardware and ef, so this only shows why we measured our own: the published number would have told us neither
our filtered recall nor our graph cost.

## What we concluded at the time

- At M, every setup finished on the laptop (SurrealDB only with 24 GiB), and every graph answer was correct.
- **FalkorDB alone was the best single server** for this workload at M, with the caveat of its post-filtered
  search.
- **Qdrant was the best vector engine**, and pairing it with a graph engine cost about 2 ms on the hybrid query
  while saving memory, storage and load time. Against Postgres, the pair was faster outright.
- **Postgres's graph and SurrealDB's graph slowed most with size.** SurrealDB also needed the most memory. Both
  were flagged as risks for L.
- The plan for L at this point was 7 setups on 7 EC2 machines with 128 GiB each. Before launching, the user
  questioned that sizing, which led to [06 · Sizing L on constrained machines](06-Sizing-L-Constrained-Machines.md).
  What happened at L (FalkorDB out of memory, AGE's cache bug, Qdrant's hybrid under contention) is in
  [07 · L tier on EC2](07-L-Tier-on-EC2.md).

## Sources

- Results: `data/bench/results.jsonl` (rows for tiers S, M and Lmini; tables generated from it with a script
  equivalent to `bench/report.py`, selecting the 24 GiB SurrealDB M run and the 12 GiB Lmini runs explicitly),
  `data/bench/logs/*-S.log`, `*-M.log`, `*-Lmini.log`, `surrealdb-M-16g-oom.log`.
- Manifests: `data/bench/{S,M,Lmini}/manifest.json`, `data/bench/{S,M,Lmini}/gt_graph.json`.
- Code: `bench/report.py`, `bench/run.py`, `bench/engines/combo.py`, `bench/docker/compose.yml`, `bench/RESEARCH.md`.
- Transcript: phase 1 (S results, harness bugs, first queue), phase 2 (M runs,
  failures, Qdrant, two-server results, Lmini), phase 3 / phase 4 (Lmini 8 GiB
  reruns, report changes).
- Saved findings: `memories.md` (db-bench, db-bench-m-embedded).
