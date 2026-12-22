# 03 — Benchmark methodology

This page covers how we measured: why we built our own benchmark, which workloads we ran, how reference answers
and scores work, and the rules every engine ran under. Results are on the following pages. Engine adapters and
their per-engine settings are on [Engines and harness](04-Engines-and-Harness.md).

Previous: [Data inventory and tiers](02-Data-Inventory-and-Tiers.md) · Next: [Engines and harness](04-Engines-and-Harness.md)

---

## Terms used on this page

| Term | Meaning |
|---|---|
| **kNN** | k-nearest-neighbour search: the k vectors most similar to a query vector. |
| **HNSW** | Hierarchical Navigable Small World, the most common approximate kNN index: a layered graph of vectors searched greedily. `m` is how many links each vector keeps; `ef_construction` is how wide the search is while building. |
| **ef** (`ef_search`, `hnsw_ef`, `efSearch`) | How many candidates the HNSW search keeps at query time. Higher ef means better recall and slower queries. |
| **recall@k** | The share of the exact top-k results that the engine returned. 1.0 means it found all of them. |
| **Filtered kNN** | kNN restricted to vectors matching a condition (e.g. claim kind = gap and year ≥ 2024). *Selectivity* is the fraction of vectors that match. |
| **Range search** | Every vector with cosine similarity at or above a threshold, however many there are. |
| **Hybrid query** | A query that needs the vector index and the graph together: here, nearest claims whose papers are *not* linked by a citation. |
| **p50 / p95 / p99** | Latency percentiles: half / 95% / 99% of queries finished within this time. |
| **QPS** | Queries per second. |
| **OOM** | Out of memory: the process tried to use more memory than its container is allowed, and the kernel killed it. |
| **Quantization** | Storing vectors in fewer bits per number (int8, 4-bit, 2-bit, binary) to cut memory, usually followed by a *rescore* of the best candidates against the full vectors. |
| **Warm / cold** | Warm: the engine has already loaded its data and run queries, so data is in memory or the OS page cache. Cold: a freshly started process, with the page cache dropped before the first query. |
| **Ground truth (GT)** | The exact answer, computed once outside every engine, that results are scored against. |

---

## 1. Why we built our own benchmark

### 1.1 What we asked for

On 2026-12-16 we asked the agent to "use some subagents to fetch latest versions and some initial benchmarks so
we have a baseline (how many vectors and how big the instance was, etc)". The agent started three research
subagents in parallel: vector engines, graph engines, and multi-model engines. They checked GitHub releases,
Docker Hub tags, PyPI, vendor documentation and published benchmark reports. The result is `bench/RESEARCH.md`,
with a source URL for every number.

### 1.2 What the published numbers looked like

Vector baselines (from `bench/RESEARCH.md`, checked 2026-12-16):

| Dataset | Vectors | Machine | Engine | Recall | QPS | Source |
|---|---|---|---|---|---|---|
| msmarco-qwen-1024 | 8.84M × 1024 | Xeon 6230, 1 core | hnswlib M16 ef80 (build 8.6 h) | 0.955@100 | 1,364 | VIBE (academic) |
| same | same | same | FAISS IVFPQfs (build 9 min) | 0.952@100 | 281 | VIBE |
| Cohere | 1M × 768 | 16 vCPU / 64 GB | Milvus HNSW_SQ8 | 0.961@100 | 4,006 | Zilliz (vendor) |
| Cohere | 1M × 768 | Qdrant Cloud 16c/64g | Qdrant m16 | 0.955@100 | 1,111 | Zilliz (competitor) |
| Cohere | 10M × 768 | 16c/64g | Milvus / Qdrant | 0.951@100 | 1,833 / 323 | Zilliz |
| dbpedia-openai | 990k × 1536 | 64 CPU / 120 GB container | pgvector 0.8.6 HNSW m16 | ≥ 0.95@10 | 462 (1 client), 4,798 (32 clients) | Percona (neutral) |
| same, 1% filter | | | pgvector 0.8.6, no iterative scan | 0.10 | | Percona |
| dbpedia-openai | 1M × 1536 | 8 vCPU / 32 GB, Docker 25 GB | Qdrant m16 ef128 | 0.967 | 1,261 (100 clients) | Qdrant (vendor, 2024) |
| Cohere | 50M × 768 | r6id.4xlarge 16 vCPU / 128 GB | pgvectorscale 0.7 / Qdrant 1.13 | 0.99 | 472 / 42 | Tiger Data (vendor) |

Graph baselines found: an ArcadeDB-run Graphalytics comparison on a laptop with a 32 GB Docker limit (633K nodes /
34.2M edges and 2.4M / 64.2M), a third-party comparison including FalkorDB (381K / 804K, 8 vCPU / 32 GB), and an
arXiv paper comparing Neo4j, Memgraph, LadybugDB and DuckPGQ at 1M nodes.

### 1.3 Why those numbers could not decide for us

The research made the gaps plain:

1. **Missing engines.** `RESEARCH.md`: "No published recall/QPS for FalkorDB, ArcadeDB, SurrealDB, LanceDB at 1M+,
   or DuckDB VSS. pgvector 1.0 has no numbers yet." Four of the engines we wanted to compare had nothing to compare.
2. **Missing scale and workload.** "Nothing published near L (176M edges) or XL (1.8B) for these engines, and no one
   publishes hybrid graph+vector numbers." Our core question (vectors and a graph in one query) had no published
   answer at all.
3. **Different data and machines.** Published runs use 768- or 1536-dimension vectors from other models, other
   recall definitions (@10 vs @100), from 1 core to 64 CPUs, and vendor-tuned settings. Most rows are published by
   a vendor about its own engine or a competitor.
4. **Filters behave very differently from plain kNN.** Percona measured pgvector recall of 0.10 under a 1% filter,
   while unfiltered recall was ≥ 0.95. Our filters run from 0.18% to 49% selectivity (see
   [Data inventory](02-Data-Inventory-and-Tiers.md)), so only our own filters could tell us what to expect.
5. **They answer a different question.** When we asked whether L really needed a 128 GB machine, the agent put it
   this way (2026-12-16): "Published benchmarks such as VectorDBBench and ann-benchmarks do use generous fixed
   machines. They answer 'how fast can this engine go when nothing constrains it', which is a different question
   from yours … a constrained box gives the more useful result, and out-of-memory failures are findings."
6. **Correctness is not in benchmark tables.** Our own reference answers caught engine and adapter errors that no
   speed table would show (§4.4).

So published numbers were used as a *sanity check* (are our latencies in the same range as others' on similar
sizes?) and as a source of versions and settings, never as the basis for a decision.

---

## 2. Principles

1. **Our data, our questions.** Every workload is something the pipeline already does or will do
   ([Use case](01-Use-Case-and-Requirements.md)).
2. **Exact reference answers, computed once.** Every engine is scored against the same files, computed with plain
   SQL, numpy or PyTorch on the GPU, never by an engine under test.
3. **Same index settings everywhere,** where the engine exposes them.
4. **A fixed memory cap with no swap.** Running out of memory is a result, not a reason to resize the machine.
5. **One engine at a time, from an empty volume.** No engine sees another's caches or leftovers.
6. **Record everything, including failures.** Every step appends one JSON line to `data/bench/results.jsonl`:
   timings, scores, `unsupported`, `crashed`, `timeout_s`, `failed`. The file had 1,111 lines at the end of the study.
7. **Warm by default, cold where it matters.** The main harness measures warm steady state. Cold start was
   measured separately in the spikes, once scale-to-zero became a requirement (§6).

---

## 3. Workloads

The harness (`bench/run.py`) runs three suites per engine: vector, graph and hybrid. Each tier's queries come from
its own export (see [Data inventory §4](02-Data-Inventory-and-Tiers.md#4-how-the-exports-work)).

### 3.1 Vector suite

| Step | What runs | Queries | Scored by |
|---|---|---|---|
| `vector_load` | Bulk-load all vectors with `kind`, `year` and paper id | – | seconds |
| `vector_index` | Build the index with `m=16, ef_construction=128` | – | seconds |
| `knn` k=10 | One sweep per ef in **40, 100, 200** | 1,000 | tie-tolerant recall@10, p50/p95/p99/mean, single-client QPS |
| `knn` k=100 | At the largest ef (200) | 1,000 | recall@100, latency |
| `knn_concurrent` | k=10, ef=100, **8 client threads**, one connection per thread | 3,000 (the 1,000 three times) | QPS |
| `knn_filter` | k=10, ef=100, under each of the tier's three filters | 1,000 per filter | recall@10, latency |
| `range` | Every vector with cosine ≥ **0.80**, at most **2,048** results | 1,000 | precision and recall against the exact id set, latency |
| `vector_storage` | Size of the engine's data volume | – | bytes |

Filters per tier:

| Tier | Filters (selectivity) |
|---|---|
| S | `finding` 0.4187 · `gap` 0.0516 · `gap_2024` 0.0149 |
| M | `finding` 0.4909 · `gap` 0.0403 · `gap_2024` 0.0137 |
| Lmini | `recent` 0.0005 · `topic` 0.0522 · `topic_recent` 0.0 (empty, see [Data inventory](02-Data-Inventory-and-Tiers.md#25-tier-lmini-ls-shape-at-50k)) |
| L | `recent` (year ≥ 2025) 0.1444 · `topic` 0.0098 · `topic_recent` 0.0018 |

The filters are stored as definitions (`{"kind": "gap", "year_min": 2024}`). Each adapter builds the matching
predicate in its own language: a SQL `WHERE`, a Qdrant payload filter, a Cypher `WHERE`, and so on. Engines without
a native filtered index post-filter an oversampled candidate list; [Engines and harness](04-Engines-and-Harness.md)
lists which engines do what.

**Why range search at 0.80 only.** The exact answers at lower thresholds are too large to be useful as a query: at
M, cosine ≥ 0.65 returns 1,549 hits on average and up to 34,982. At 0.80 the largest exact answer is 1,223 (M) or
346 (L), below the 2,048 cap, so a correct engine is never cut off. Engines without a native range search run a
kNN with k = 2,048 and cut at the threshold; the result records the mode used.

### 3.2 Graph suite

Graph queries run after the graph is loaded and its indexes are built. Per-item queries have a **30 s** timeout
each; whole-graph queries have **600 s**.

| Step | Question | Items | Tiers | Scored by |
|---|---|---|---|---|
| `khop2` | Distinct papers 1 or 2 outgoing `cites` hops from a seed paper, seed excluded | 200 seeds | all | exact count match, per item |
| `path` | Shortest `cites` path between two papers, ignoring direction, up to **6** hops (or "no path") | 200 pairs | all | exact length match, per item |
| `expand` | 3-hop mixed traversal: claim → `similar_to` (either direction) → claim ← `has_claim` ← paper → `cites` → paper; count distinct cited papers | 200 claims | S, M | exact count match, per item |
| `answered` | Pairs joined by `similar_to` where one claim asks (future, limitation, gap, question, problem), the other answers (finding, method, model, dataset), and the answer's paper is later; counted in both directions | 1 global | S, M | exact count |
| `independent` | Pairs of findings with similarity ≥ 0.8 in different papers that neither cite each other nor share a reference | 1 global | S, M | exact count |
| `pagerank` | PageRank on `cites` between papers, damping 0.85, 20 iterations | 1 global | all | overlap of the top 100 with the exact top 100 |
| `wcc` | Weakly connected components: on `similar_to` between claims (S, M), on `cites` between papers (L) | 1 global | all | exact component count |
| `graph_storage` | Size of the data volume after the graph is loaded | – | all | bytes |

Per-item steps report `correct` (the fraction of items whose answer exactly matches), timeouts, and latency
percentiles. Whole-graph steps report seconds and a pass/fail (or, for PageRank, the overlap).

The shape of each query at each tier (how many papers a 2-hop reaches, how long paths are) is tabulated in
[Data inventory §3](02-Data-Inventory-and-Tiers.md#3-what-each-tiers-graph-looks-like). The work per query grows
quickly: the mean 2-hop result is 15 papers on S, 169 on M and 790 on L.

**PageRank is scored by overlap, not exact scores.** Engines differ in how they handle dangling nodes,
normalisation and convergence, so exact scores do not match across engines. The top 100 is what a user would act
on, so we score set overlap and report the number rather than a pass/fail.

### 3.3 Hybrid suite

One query, 200 items (the first 200 query vectors), k=10, ef=100:

> The 10 nearest claims with cosine ≥ 0.65 whose paper is neither the query's own paper nor cites nor is cited by it.

On S and M this finds similar claims that their authors probably did not know about. On L, where vectors belong to
papers, it finds similar papers that do not cite each other: candidates for a missing citation.

Each engine answers it the way it would in production:

- **Single-server engines** (Postgres, FalkorDB, ArcadeDB, SurrealDB) run one query that combines the vector search
  and a graph exclusion.
- **Two-server setups** (`qdrant+falkordb`, `qdrant+postgres`) first ask the graph server for the query paper's
  citation neighbours, then ask Qdrant for nearest vectors with a `must_not` filter on those papers. The harness
  records the median time of each round trip separately.
- **Qdrant alone** keeps the citation lists in the client process.
- **Embedded engines** use their own SQL or an in-process adjacency list.

The score is set recall against the exact answer, which has 1,655 (S), 1,918 (M) and 1,816 (L) results across the
200 queries. Some queries have fewer than 10 valid answers, so the denominator is the true answer count, not 2,000.

---

## 4. Ground truth and scoring

### 4.1 How the reference answers were computed

| Workload | Computed by | Method |
|---|---|---|
| kNN, filtered kNN, range | `export.py` / `export_l.py` | Exact cosine over all vectors on the laptop GPU (PyTorch MPS), in blocks of 250 queries. L streams one vector file at a time and keeps a running top-200. |
| `similar_to` edges (S, M) | `export.py` | Exact top-10 in other papers with cosine ≥ 0.65, 2,048 claims per GPU block. The S output reproduced the prototype graph's 354,706 edges exactly. |
| `khop2`, `path`, `expand`, `answered`, `independent`, PageRank, WCC (S, M) | `workloads.py` | DuckDB SQL for counts and joins; Python BFS for paths; numpy for PageRank; union-find for WCC. |
| `khop2`, `path`, PageRank, WCC (L, Lmini) | `export_l.py` | scipy sparse matrices: CSR products for 2-hop, unweighted Dijkstra with a 6-hop limit, `connected_components`; numpy `bincount` power iteration for PageRank. |
| Hybrid | `workloads.py` (S, M), `export_l.py` (L) | Exact ranking, then exclusion of own, citing and cited papers, then the first 10 at cosine ≥ 0.65. L works inside the exact top-200 pool. |

Computing the S graph answers took 3.5 s; M took 166 s (6.9 GB RSS).

### 4.2 Queries

1,000 query vectors per tier, drawn with seed 42 from the indexed vectors. The product's lookup is "claims like this
one", so queries are claims that are already in the index, and each query is its own nearest neighbour. Every engine
gets the same advantage.

### 4.3 Tie-tolerant recall

The claim store has 678,938 claims but only 663,708 distinct claim vectors, because identical claim texts share one
vector. If two claims have the same vector, an engine that returns either one is right, but a strict id match would
count one of them as a miss.

`common.recall_at_k` therefore counts a returned id as a hit when its true cosine to the query is at least the k-th
exact cosine minus `TIE_EPS = 1e-4`. A result counts as correct if it is as close to the query as the exact
answer's k-th result. Range search is scored by precision and recall against the exact id set at 0.80.

### 4.4 Correctness checks that mattered

Scoring every graph answer, not just timing it, found problems that a speed-only benchmark would have reported as
fast results. Some were adapter bugs, some engine behaviour:

| What we saw | Cause | Fix or outcome |
|---|---|---|
| Postgres/AGE 2-hop scored **0.0 correct** on S; paths right only for "no path" pairs | AGE's CSV loader had stored every property as a string, so id comparisons failed | Load with `load_as_agtype=true` and JSON-quoted strings; 1.0 correct |
| AGE `expand` ran over 5 minutes, `answered` over 10 | Undirected patterns compiled into OR joins, a 3.6-billion-row nested loop | Split each pattern into two directed ones: expand 3–8 ms, answered 0.31 s, both correct |
| AGE on Lmini went from **100% to 0% correct** after one cancelled query | AGE 1.8 builds an in-memory copy of the graph on a connection's first variable-length match (220 s on L). If that query is cancelled by the timeout, the copy stays half built and later answers are wrong but fast | An untimed `graph_warm` step builds the copy first; after a timeout, the adapter reconnects if the copy was never completed. **L Postgres and `qdrant+postgres` runs launched before 2026-12-17 22:15 UTC have invalid graph results** and are superseded |
| SurrealDB `path` **0.54 correct** on S | `+shortest` returned every explored path, not only the shortest | Adapter fixed; 1.0 correct |
| ArcadeDB PageRank top-100 overlap **0.0** and WCC result 0 on the first S run | The adapter filtered the algorithm's output wrongly | Filtering fixed: WCC correct; PageRank overlap 0.2 on S and 0.33 on M, because ArcadeDB's procedure ranks the whole graph (all node types), not only papers over `cites`. Reported as measured |
| Postgres 8-thread QPS 432.7 on S looked low | The concurrency worker opened a new connection per query | One connection per thread; S rerun |

---

## 5. Harness rules

### 5.1 One engine at a time, from empty

For each engine and tier, `run.py`:

1. Runs `docker compose down -v` for the engine's profile and removes its named volume, so nothing is left over
   from a previous run.
2. Starts the container(s) with the memory and CPU cap (`up -d`).
3. Runs the vector, graph and hybrid suites, writing one JSON line per step.
4. Records the container's peak memory, then tears it down again.

`bench/queue.sh` runs engines one after another with a wall-clock limit per engine (3 h by default, 4 h on M). A
failed engine's containers are removed before the next starts. Nothing else from the benchmark runs at the same
time.

### 5.2 Memory and CPU caps

Every container gets the same cap from `bench/docker/compose.yml`:

```yaml
mem_limit: ${MEM:-12g}
memswap_limit: ${MEM:-12g}   # no swap: hitting the cap is an OOM, not a slowdown
cpus: ${CPUS:-8}
```

`memswap_limit` equal to `mem_limit` means no swap: an engine that does not fit is killed and recorded as OOM.

| Tier | Machine | Cap per setup | CPUs |
|---|---|---|---|
| S | Laptop (Apple Silicon, arm64); Docker VM with 14 CPUs and 31 GB RAM | 12 GB | 8 |
| M | same | 16 GB (SurrealDB also rerun at 24 GB after an OOM at 16 GB) | 8 |
| Lmini | same | 12 GB; 8 GB for some reruns | 8 |
| L | EC2 r8g.2xlarge (Graviton4, 8 vCPU, 64 GiB, $0.4713/h on demand), one instance per setup | 52 GB (about 12 GB left for the OS and the runner) | 8 |

**How the L machine was chosen.** The first plan used a 128 GiB instance. We asked: "the total data is 26Gb and we
will need 128Gb of memory? do we have reason to believe that? I would rather make the test on a constrained machine
i would realistically use for this use case". The agent answered: "I picked 128 GB as a safe default, not from any
measurement". It then sized L from the M peaks instead (see [Sizing L](06-Sizing-L-Constrained-Machines.md)) and
chose the 64 GiB machine with a 52 GB cap.

**Two-server setups share one cap per container.** `qdrant+falkordb` and `qdrant+postgres` start both containers with
the same per-container cap; the reported peak is the peak of their summed memory, sampled at the same moment, plus
each container's own peak.

**Engine settings sized to the cap.** Engines with their own memory settings got values that fit inside the cap:

| Setting | S, M, Lmini (laptop) | L (52 GB cap) |
|---|---|---|
| Postgres `shared_buffers` | 3 GB | 12 GB |
| Postgres `maintenance_work_mem` (HNSW build) | 4 GB | 30 GB |
| Postgres `shm_size` | 6 GB (Docker's default is too small for a parallel HNSW build) | 32 GB |
| ArcadeDB Java heap | 7 GB | 24 GB |

Postgres also runs with `jit=off`, `synchronous_commit=off` and up to 7 parallel maintenance workers. FalkorDB runs
with `THREAD_COUNT 8`, no persistence, and no eviction.

### 5.3 Measuring memory and storage

- **Peak memory:** a background thread samples `docker stats` every second; we keep the highest value. Docker's
  number includes page cache the container has touched, so file-backed engines look larger than their own
  allocations.
- **Own memory (embedded engines):** embedded engines (DuckDB, LanceDB, LadybugDB) run inside the benchmark process,
  so the whole runner runs in a capped container (`bench-embedded`) and its peak includes the runner. That container
  also samples cgroup `anon` memory every 0.5 s: the engine's and runner's own allocations without page cache.
- **Storage:** the size of the engine's named volume, measured with `du` from a throwaway container, after the vector
  load and again after the graph load.

### 5.4 Timing rules

- **Warm-up:** each query set first runs its first 50 queries untimed; then all 1,000 are timed one at a time.
- **Single-client latency:** p50, p95, p99 and mean over the 1,000 queries; single-client QPS is 1,000 divided by the
  sum of latencies.
- **Concurrency:** 8 client threads, each with its own connection opened once, over 3,000 queries; QPS is wall-clock.
- **Timeouts:** 30 s per graph item, 600 s per whole-graph query. A timeout is recorded and the run goes on.
- **Crashes:** if a server dies mid-step (for example Postgres/AGE running out of memory on an L path query), the
  step is recorded as `crashed`, the adapter reconnects, and the remaining steps continue.
- **The client:** a Python 3.13 runner using each engine's official Python client. On the laptop it runs on the host,
  talking to the containers over Docker's port mapping; on EC2 it runs on the same instance. Latency therefore
  includes the client and its serialisation. This is how our own services would call the database.

### 5.5 Index settings

| Setting | Value |
|---|---|
| Index type | HNSW where available |
| `m` | 16 |
| `ef_construction` | 128 |
| Query ef | swept 40, 100, 200; 100 for filtered, concurrent and hybrid queries |
| Distance | cosine (vectors are unit length) |

Exceptions, explained in [Engines and harness](04-Engines-and-Harness.md):

- **FalkorDB** fixes its runtime ef when the index is built (`efRuntime` 100), so it has one row per tier, not a sweep.
- **LanceDB** uses IVF_HNSW_SQ: partitions of `ceil(n / 250,000)`, all probed, with 2× refine.
- **DuckDB** runs an exact scan with no index, so recall is 1.0 by construction. `duckdb_int8` scans int8 copies with
  4× oversampling and rescores against float32.
- **Quantized Qdrant** (`qdrant_int8` and the later variants) keeps quantized vectors in RAM and full vectors on disk,
  with oversampling 2.0 and rescoring.

### 5.6 Versions

All images and packages were pinned on 2026-12-16 from the research above (later additions on 2026-12-18 and
2026-12-21):

| Engine | Version | Licence |
|---|---|---|
| PostgreSQL + pgvector + Apache AGE | PG 18, pgvector 1.0.0, AGE 1.8.0 (one custom image) | PostgreSQL, Apache 2.0 |
| FalkorDB | 6.4.0 | SSPL-1.0 or AGPL-3.0 |
| ArcadeDB | 26.12.1 | Apache 2.0 |
| SurrealDB | 4.1.0 (SurrealKV storage) | BSL 1.1 |
| Qdrant | 1.20.4 | Apache 2.0 |
| LanceDB | 0.42.1 | Apache 2.0 |
| LadybugDB | 0.23.1 | MIT |
| DuckDB | 2.0.0 (the lock file; 2.0.1 was the latest release when we checked) | MIT |

### 5.7 Cost and safety rules for EC2

- Every launch was approved by us beforehand, with instance type, hourly price and worst-case cost stated.
- Each instance powers off and terminates itself after a hard limit (420 minutes for the L runs), whatever happens.
- Each setup has a wall-clock cap (6 h at L) inside that limit.
- Results and logs are copied to the S3 bucket every minute and once more before shutdown, and pulled back to the
  laptop by a watch script.
- Launch scripts support spot instances (`SPOT=1`); the default is on-demand.

---

## 6. Warm and cold

The main harness measures **warm** steady state: an engine has just loaded its data and built its index, then answers
50 warm-up queries before timing starts. That is the right measure for a long-running server.

Three architecture spikes later needed **cold** numbers, because the questions had changed to "how much memory does
this really need" and "how fast does it come back after scaling to zero". Each spike has its own script and results
file:

| Spike | Script and results | Machine | Cold method |
|---|---|---|---|
| Files on S3 (M) | `bench/s3test.py`, `data/bench/s3test.jsonl` | m7g.2xlarge | Page cache dropped; a fresh query process limited with `systemd-run` to 2 CPUs and 4 GB; first query timed separately, then 50 queries |
| LanceDB + DuckDB files (L) | `bench/ltest.py`, `data/bench/ltest.jsonl` | r7gd.2xlarge (local NVMe) | Page cache dropped; query process limited to 2 CPUs and 16, 8 or 4 GB (`MemoryMax`); 50 queries; bytes read from disk recorded |
| Qdrant quantization + plain Postgres (L) | `bench/qptest.py`, `data/bench/qptest.jsonl` | m7gd.4xlarge (local NVMe) | Page cache dropped; containers restarted with an 8 or 4 GB cap and 2 CPUs; time until ready and first query recorded, then 100 queries |

The spikes used **2 CPUs** and **4–16 GB** on purpose: that is the size of a small container we would actually run,
and it shows whether a design survives when its data does not fit in memory. Details and results are on
[pages 09](09-Serverless-Files-Architecture-and-S3-Spike.md), [10](10-Spike-LanceDB-DuckDB-Files-at-L.md) and
[12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).

---

## 7. Limits of this methodology

- **One run per engine and tier.** No repeated trials or confidence intervals. Where a result looked wrong, it was
  investigated and rerun; superseded rows stay in `results.jsonl` and the results pages say which row counts.
- **Laptop runs share a machine.** The Docker VM on the laptop also ran other containers. Caps were enforced, but CPU
  contention from outside the benchmark is possible on S and M.
- **The client is Python.** Latency includes the Python client. Absolute numbers would be lower from a compiled
  client; relative comparisons are fair because every engine pays the same cost.
- **L has no claims.** Claim-specific graph patterns (`expand`, `answered`, `independent`) run only on S and M.
- **Writes were not part of the main harness.** Bulk load and index build are timed, but incremental writes were
  measured only in the final spike ([Write path](11-Write-Path-and-Ingest.md)).
- **Cold start was measured on local NVMe,** not on network block storage.

---

## Sources

- Repository: `bench/run.py` (suites, constants, peak memory, embedded runner), `bench/common.py` (tie-tolerant recall, range scores, latency, concurrency, `ContainerStats`), `bench/queue.sh`, `bench/docker/compose.yml`, `bench/aws/config.sh`, `bench/export.py`, `bench/export_l.py`, `bench/workloads.py`, `bench/RESEARCH.md`, `README.md`, `bench/s3test.py`, `bench/ltest.py`, `bench/qptest.py`.
- Data: `data/bench/results.jsonl` (1,111 rows: correctness rows quoted in §4.4), `data/bench/{S,M,Lmini,L}/manifest.json`, `gt_graph.json`, `gt_range.parquet`, `gt_hybrid.parquet`, `data/bench/s3test.jsonl`, `data/bench/ltest.jsonl`, `data/bench/qptest.jsonl`.
- Saved findings: `memories.md` (`db-bench`, `db-bench-age-vle-cache`, `db-bench-sizing`, `db-bench-m-embedded`).
- Transcript phases: phase 1 (research agents, export, harness, first S runs, AGE fixes), phase 2 (two-server harness, M runs, correctness fixes, 128 GB question and the answer quoted in §1.3), phase 3 (EC2 rules, AGE cache bug), phase 4 (embedded runner, own-memory measure), phase 5 (S3 cold method), phase 6 (L cold methods).
