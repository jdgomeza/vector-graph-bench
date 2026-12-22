# 12. Spike: Qdrant quantization and plain Postgres at L ("qptest")

> Date: 2026-12-21. Previous page: [Write path and ingest](11-Write-Path-and-Ingest.md).
> Next: [Final architecture and decision log](13-Final-Architecture-and-Decision-Log.md).

The write-path discussion pointed to Qdrant for vectors and Postgres plain tables for the graph. Two things stood
in the way: Qdrant int8 at L had peaked at 14.6 GiB in the earlier run, while the LanceDB IVF_PQ spike had just
served L from a 4 GB container; and Postgres had done badly in the main benchmark (because of pgvector's index
build and Apache AGE). This spike measured both in small containers at L.

Terms:
- **Quantization**: storing a compressed copy of each vector (8, 4, 2 or fewer bits per dimension instead of 32)
  so the copy fits in RAM; the search runs on the compressed copy.
- **Rescore / oversampling**: Qdrant fetches `limit × oversampling` candidates using the compressed vectors, then
  re-ranks them with the full float32 vectors read from disk.
- **hnsw_ef**: the size of the candidate list HNSW keeps while searching; larger is slower and more accurate.
- **TurboQuant (TQ)**: Qdrant's newer quantization method, available at 8, 4, 2, 1.5 and 1 bits.
- **Binary quantization (BQ) with asymmetric query**: stored vectors at 1, 1.5 or 2 bits, while the query is
  encoded at higher precision (here 8-bit scalar), which Qdrant calls `query_encoding`.
- **Memory tiers** in Qdrant: `pinned` (kept in RAM), `cached` (page cache), `cold` (on disk, read on demand).
- **anon vs file memory**: from the container's cgroup. *anon* is memory the process allocated itself; *file* is
  OS page cache charged to the container, which the kernel can reclaim before killing anything. *peak* is the
  cgroup's maximum of the two together.
- recall@10, p50/p95, OOM, hybrid and 2-hop are defined on [page 10](10-Spike-LanceDB-DuckDB-Files-at-L.md).

"GB" in tables is bytes / 2^30 (GiB), as the scripts compute it; Docker memory caps (`--memory 4g`) are GiB too.

## 1. The questions

> *"are there any other qdrant quatizations we should test that would lower the memory usage? if we go with
> postgres, how can we control the memory usage/spike?"*

### Qdrant options below int8 (from Qdrant's docs, sizes computed, not measured)
Claude Code checked the Qdrant v1.20 documentation (Context7) and the version we benchmarked (v1.20.4; v1.21.0
was released the same day, per the GitHub API). The docs now list TurboQuant first. The answer's table, where
"in memory" is simply 6.8M (L) or 0.68M (M) × 1024 dimensions × bits / 8:

| option | bits per dimension | in memory at L | in memory at M | Qdrant's guidance |
|---|---|---|---|---|
| no compression (float32) | 32 | 28 GB | 2.8 GB | – |
| **scalar int8** (tested earlier: peak 14.6 GiB, recall 0.999) | 8 | 7.0 GB | 0.7 GB | baseline |
| TurboQuant 8-bit | 8 | 7.0 GB | 0.7 GB | matches or beats int8 at the same size |
| **TurboQuant 4-bit** (the default) | 4 | **3.5 GB** | 0.35 GB | similar recall and speed to int8 at half the memory |
| **TurboQuant 2-bit / binary 2-bit** | 2 | **1.7 GB** | 0.17 GB | TurboQuant better recall, binary faster |
| binary 1.5-bit | 1.5 | 1.3 GB | 0.13 GB | in between |
| binary 1-bit with an 8-bit-encoded query | 1 | 0.9 GB | 0.09 GB | 1-bit alone loses precision below ~1,000 dimensions; ours are 1024 |
| product quantization | up to 64× | ~0.4 GB | 0.04 GB | "if memory is the top priority and accuracy and speed are not critical" |

On top of these: the HNSW graph (estimated at about 1 GB at L, could move to the cold tier at a latency cost),
payload indexes for the year/topic filters, and about 20% headroom (Qdrant's capacity guidance). Fewer bits means
more rescoring reads from disk per query: cheap on NVMe, slower on network disks.

What was proposed to test: TQ4, TQ2, binary 2-bit with an 8-bit query, and int8 as the reference, each in a
container capped at 8 GB, and each with HNSW in RAM and on disk. The stated guess: "TurboQuant 4-bit fits L in
8 GB at about 0.99 recall, but that's what the test is for". When the test was proposed again after the LanceDB
results, a 4 GB cap was added to match IVF_PQ's 4 GB. The HNSW-on-disk variants were not run in the end.

### Controlling Postgres memory and spikes (from Postgres's docs, not measured)
First, the two spikes we hit in the main benchmark disappear in this design:
- **pgvector's HNSW build** needed `maintenance_work_mem` of 30 GB at L. Vectors move to Qdrant.
- **AGE's variable-length traversal** built an in-memory copy of the whole graph per connection. Edges become plain
  tables.

What's left is ordinary Postgres memory, which can be budgeted:
```
RAM ≈ shared_buffers                                   (fixed, ~25% of RAM)
    + active connections × (work_mem × operations per query; hash ops × hash_mem_multiplier)
    + autovacuum workers × maintenance_work_mem
    + the OS file cache                                (whatever is left; not set by you)
```

The controls, in the order given:
1. **Cap active connections with PgBouncer** (for example 10–20 active whatever the number of clients). Per-query
   memory multiplies by active queries, so this caps the total. The most effective single control.
2. **Keep `work_mem` small by default, raise it per role or transaction.** Postgres's docs warn one query can use
   `work_mem` several times (each sort or hash; hash steps × `hash_mem_multiplier`, default 2) and every session
   does the same. Example: ingest worker 16 MB, a traversal/reporting role 128 MB with few connections. Keep
   `max_parallel_workers_per_gather` at 0–2, since each parallel worker gets its own `work_mem`.
3. **Make heavy queries spill or stop instead of growing**: `statement_timeout` per role (e.g. 5 s for API
   queries), `temp_file_limit`, `idle_in_transaction_session_timeout`.
4. **Keep traversals bounded**: recursive queries with a depth limit and a row `LIMIT`, `DISTINCT` at the end (it
   can spill to disk). Whole-graph work (PageRank, components, clustering) runs on the nightly parquet export in
   DuckDB, never on the live database.
5. **Memory limits outside Postgres**: a container cap with about 20% headroom over the budget; on a VM,
   `vm.overcommit_memory=2` (Postgres's docs) so allocations fail cleanly instead of triggering the OOM killer,
   which would restart every connection. `log_temp_files` and `pg_stat_statements` show who spills.

Size estimate given before the test: plain edge rows about 40–50 bytes plus two B-tree indexes; **M about
1.5 GB; L (176M cites) about 15–20 GB on disk**, with 4–8 GB of RAM enough for the hot index pages. "This is an
estimate until measured." (Measured at L below: 7.26 GB table + 10.34 GB indexes = 17.6 GB. M was not measured.)

The user approved: *"go ahead with the qdrant and postgres test at L"*.

## 2. Spike design

Code: `bench/qptest.py` (steps `qload`, `pgload`, `qindex`, `qquery`, `pgquery`, `ingest`) and
`bench/aws/qptest.sh` (self-terminating launcher).

### Machine
- **m7gd.4xlarge** (Graviton3, 16 vCPU, 64 GiB, 1 × 950 GB local NVMe), $0.8543/h on demand (AWS pricing API,
  2026-12-21). Amazon Linux 2023 arm64. `shutdown -h +105` (cap about $1.50).
- NVMe formatted and mounted; Docker installed; images `qdrant/qdrant:v1.20.4` (the version used throughout the
  benchmark) and `postgres:18`. Both store their data on the NVMe.
- One machine plays several small containers. Builds get most of the box; every query run restarts the container
  with a memory cap and 2 CPUs **after dropping the page cache**, so each run starts cold.

### CPU pinning
| what | CPUs |
|---|---|
| Qdrant container during query runs and ingest | 0–1 (2 CPUs) |
| Postgres container during query runs | 2–3 (2 CPUs) |
| `pgquery` client | 0–1 (while Qdrant was building on 4–15) |
| `qquery` / `ingest` client | 4–15 |
| Qdrant during builds | 4–15 for TQ4 (Postgres queries ran in parallel), 0–15 with a 40 GB cap for the others |
| Postgres during load | 0–3, 20 GB cap |

### Qdrant collection
- One collection, 6,814,752 points, 1024-d cosine.
- **Original vectors `memory=cold`** (on NVMe, read only for rescoring); **quantized copy `memory=pinned`**; HNSW
  `m=16`, `ef_construct=128`, left at its default placement.
- Payload indexes on `kind` (topic, keyword) and `year` (integer), created before indexing so HNSW gets
  filter-aware links.
- Upload in 50k-point blocks (`upload_collection`, batch 512, 4 parallel) with indexing off
  (`indexing_threshold=0`); `qindex` then enables indexing.
- Variants (`variant_config`):
  - `tq4`: TurboQuant 4-bit, pinned
  - `tq2`: TurboQuant 2-bit, pinned
  - `bq2a`: binary quantization, 2-bit encoding, `query_encoding=scalar8bits`, pinned
  - `int8`: scalar int8, quantile 0.99, pinned
- Each later variant is applied with `update_collection(quantization_config=...)`. Qdrant's docs say a
  quantization change triggers a full rebuild of every segment (the "config mismatch optimizer"), so each build
  time below is a full rebuild. `qindex` waits until the collection has gone busy and then reported green three
  times with every vector indexed.

### Qdrant query run (`qquery`), per variant, at 8 GB then 4 GB
- `ready_s`: seconds from `docker start` to `/readyz` answering (page cache dropped first).
- First query, then 99 timed queries at three settings: (`hnsw_ef` 100, oversampling 2), (100, 4), (200, 8),
  always with rescoring.
- Filters at (100, 4), 100 queries each: `recent` (year ≥ 2025, 14.4% of papers), `topic` (one topic, 0.98%),
  `topic_recent` (both, 0.18%, about 12k papers).
- **Hybrid**: Postgres returns the query paper's citation neighbours
  (`SELECT dst FROM cites WHERE src=%s UNION SELECT src FROM cites WHERE dst=%s`); Qdrant searches with
  `must_not HasId(paper + neighbours)` and `score_threshold 0.65`. The latency includes the Postgres lookup.
  100 queries against the exact answers. Postgres was the 4 GB / 2 CPU container during all Qdrant runs.
- **Throughput**: 8 client threads for 10 s at (100, 2).
- Memory: `memory.peak` and `memory.stat` (anon, file) of the Qdrant container's cgroup.

### Postgres
- **Load** (`pgload`): `CREATE TABLE cites (src bigint, dst bigint)`; 4 parallel `COPY` streams from the parquet
  row groups; `CREATE INDEX (src, dst)` and `(dst, src)` with `maintenance_work_mem=4GB` and 7 parallel
  maintenance workers; `VACUUM ANALYZE`. No extensions. Load container: 20 GB, `shared_buffers=6GB`,
  `synchronous_commit=off`, `max_wal_size=32GB`.
- **Query settings** (both caps): `work_mem=32MB`, `hash_mem_multiplier=2`, `max_parallel_workers_per_gather=0`,
  `max_connections=40`, `random_page_cost=1.1`, `jit=off`, `temp_file_limit=5GB`, `statement_timeout=10s`,
  `idle_in_transaction_session_timeout=60s`. **8 GB cap**: `shared_buffers=2GB`, `effective_cache_size=5GB`.
  **4 GB cap**: `shared_buffers=1GB`, `effective_cache_size=2500MB`. No PgBouncer: the test opened at most 16
  direct connections.
- **Queries** (`pgquery`, autocommit connections):
  - 2-hop distinct count (`cites c1 JOIN cites c2`), 100 seeds, checked against the reference counts;
  - neighbour lookup (both directions), 100 seeds;
  - shortest path up to 6 hops on 20 pairs, computed in the client by **bidirectional BFS** (breadth-first search
    from both ends, one `= ANY(array)` neighbour query per hop, frontier cap 300k, 20 s timeout), checked against
    the reference lengths;
  - 2-hop throughput with 16 threads for 15 s.

### Order of steps (`qptest.sh`)
1. Start Qdrant (40 GB) and Postgres (20 GB). Qdrant upload **in parallel with** the Postgres load.
2. TQ4 index build (Qdrant on CPUs 4–15) **in parallel with** Postgres queries at 8 GB, then 4 GB.
3. For TQ4, TQ2, BQ2a, then int8 (only if fewer than 72 minutes had passed; it ran): build (except TQ4, already
   built), then query at 8 GB and 4 GB, 2 CPUs each.
4. Ingest with Qdrant at 8 GB (int8 collection) — see [page 11](11-Write-Path-and-Ingest.md#6-ingest-results-at-l).

Failures are recorded, not fatal: if a step prints no JSON, the script records `failed` plus Qdrant's container
state (`docker inspect ... OOMKilled`).

### Smoke test first
Every step ran locally against throwaway Qdrant and Postgres containers on a 50k-row slice of M before launch.
Recall there was meaningless (partial index); the point was that each step ran and the ingest checks passed.

## 3. Results: Postgres 18, plain tables, 176M cites

Source: `pg_load` and `pg_query` lines of `data/bench/qptest.jsonl`.

| load step (20 GB, 4 CPUs) | value |
|---|---|
| COPY 175,988,034 rows | **30.9 s** |
| Two B-tree indexes | **130.4 s** |
| VACUUM ANALYZE | 19.4 s |
| Table / indexes | 7.26 GB / 10.34 GB |

| query (2 CPUs, cold start) | **4 GB container** | 8 GB container |
|---|---|---|
| First 2-hop query | 34 ms | 39 ms |
| 2-hop count, p50 / p95 | **4.6 ms** / 14.7 ms | 5.3 ms / 21.9 ms |
| 2-hop correct | **1.0** | 1.0 |
| Neighbour lookup, p50 / p95 | **0.3 ms** / 0.5 ms | 0.5 ms / 0.8 ms |
| Shortest path ≤ 6 hops (client BFS), p50 / p95 | **97.4 ms / 3,069 ms** | 119.3 ms / 3,560 ms |
| Path correct / gave up | 1.0 / 0 | 1.0 / 0 |
| 2-hop, 16 concurrent clients | **3,478 queries/s**, p50 3.3 ms, p95 13.1 ms | 3,613 queries/s, p50 3.4 ms, p95 11.6 ms |
| Container memory peak | **2.09 GB** (anon 0.02, file 2.03) | 2.12 GB (anon 0.02, file 2.05) |

- **Postgres with plain tables fits L in 4 GB** and never came near the cap. Almost all charged memory is "file".
  Our reading: that is mostly page cache plus `shared_buffers`, which the kernel accounts as shared memory under
  "file"; we did not break it down further.
- No spikes with the settings above. The 8 GB run was no better, so 4 GB is enough at L.
- Compared with the main benchmark at L (pgvector + AGE): AGE path queries ran out of memory there; here shortest
  paths are correct at 97 ms median, with a long tail (3.1 s p95) when frontiers get large.
- Estimate vs measurement: 15–20 GB predicted on disk, 17.6 GB measured.

## 4. Results: Qdrant variants at L

Source: `qdrant_index` and `qdrant_query` lines (and two `failed` lines) of `data/bench/qptest.jsonl`. Every query
run: 2 CPUs, page cache dropped, container restarted.

### Build times (full segment rebuild per variant)

| step | CPUs | time |
|---|---|---|
| Upload 6,814,752 points (indexing off) | Qdrant on 0–15, shared with the Postgres load on 0–3 | **525.4 s** |
| TQ4 index | 12 (4–15) | 720.9 s |
| TQ2 rebuild | 16 | 534.4 s |
| BQ2 + 8-bit query rebuild | 16 | **291.2 s** |
| int8 rebuild | 16 | 507.5 s |

### Query results

| variant | cap | ready | first query | kNN (ef100, os2) p50 / p95 | recall@10 | (ef100, os4) | (ef200, os8) | hybrid p50 / recall | QPS, 8 clients | peak / **anon** / file |
|---|---|---|---|---|---|---|---|---|---|---|
| TQ4 | 8 GB | 6.3 s | 59 ms | 6.0 / 7.0 ms | 0.999 | 6.4 ms, 0.999 | 10.1 ms, 1.0 | 6.5 ms / 1.0 | 245.5 | 6.49 / **4.15** / 2.0 |
| TQ4 | 4 GB | **never ready, OOM-killed** | | | | | | | | |
| TQ2 | 8 GB | 5.4 s | 56 ms | 4.8 / 5.7 ms | 0.998 | 5.1 ms, 0.998 | 8.2 ms, 1.0 | 4.9 ms / 0.998 | 312.4 | 4.90 / **2.52** / 2.01 |
| **TQ2** | **4 GB** | **5.3 s** | **57 ms** | **4.9 / 5.8 ms** | **0.998** | 5.4 ms, 0.998 | 17.6 ms, 1.0 | **11.0 ms / 0.998** | **312.9** | 4.0 / **2.53** / 1.25 |
| BQ2 + 8-bit query | 8 GB | 5.3 s | 59 ms | 5.2 / 6.0 ms | 0.999 | 5.4 ms, 0.999 | 8.7 ms, 1.0 | 5.2 ms / 1.0 | 282.9 | 4.92 / **2.48** / 2.05 |
| **BQ2 + 8-bit query** | **4 GB** | 5.3 s | 58 ms | 5.2 / 5.9 ms | 0.999 | 5.8 ms, 0.999 | 13.3 ms, 1.0 | 11.1 ms / 1.0 | 282.0 | 4.0 / **2.48** / 1.33 |
| int8 | 8 GB | 8.8 s | 80 ms | **20.4 / 24.9 ms** | 0.998 | 18.3 ms, 0.998 | 32.6 ms, 0.999 | 19.5 ms / 0.999 | 93.3 | **8.0** / **7.37** / 0.52 |
| int8 | 4 GB | **never ready, OOM-killed** | | | | | | | | |

The two failures were recorded as `qd_state: "exited oom=true"` with `ready_s` of 304.9 s and 303.3 s: the
readiness wait (300 s) timed out because Qdrant had been killed while loading.

### Filtered search (ef 100, oversampling 4), recall@10 and p50

| variant | cap | recent (14.4%) | topic (0.98%) | topic + recent (0.18%) |
|---|---|---|---|---|
| TQ4 | 8 GB | 0.981, 8.1 ms | 0.938, 7.9 ms | 0.919, 5.6 ms |
| TQ2 | 8 GB | 0.978, 6.0 ms | 0.933, 6.4 ms | 0.919, 3.6 ms |
| TQ2 | 4 GB | 0.979, 7.0 ms | 0.933, 7.8 ms | 0.919, 4.1 ms |
| BQ2 + 8-bit query | 8 GB | 0.966, 7.0 ms | 0.919, 6.6 ms | 0.903, 3.7 ms |
| BQ2 + 8-bit query | 4 GB | 0.966, 7.5 ms | 0.919, 7.9 ms | 0.903, 3.8 ms |
| int8 | 8 GB | 0.974, 6.5 ms | 0.918, 9.6 ms | 0.912, 4.1 ms |

### Reading the Qdrant numbers
- **The OOMs follow "anon" memory.** TQ4 allocated 4.15 GB of its own memory at 8 GB, more than a 4 GB cap, so it
  could not start in 4 GB. int8 allocated 7.37 GB and sat at its 8 GB cap with only 0.52 GB left for page cache,
  which is the likely reason its kNN took 20 ms (rescoring reads the originals from disk with almost no cache) and
  why it could not start in 4 GB. TQ2 and BQ2 allocate about 2.5 GB and run in 4 GB with the rest as reclaimable
  cache.
- **Anon is above the bare vector size** (TQ2 vectors ≈ 1.6 GiB, measured anon 2.5 GiB; TQ4 ≈ 3.3 GiB vs 4.15;
  int8 ≈ 6.5 GiB vs 7.37). The remainder is presumably HNSW links, payload indexes and Qdrant itself; we did not
  break it down.
- **TQ2 in 4 GB costs almost nothing on plain kNN** (4.9 ms vs 4.8 ms at 8 GB), but settings that rescore more
  slow down: (ef200, os8) 17.6 ms vs 8.2 ms, and hybrid 11.0 ms vs 4.9 ms. The page cache is smaller at 4 GB
  (1.25 GB vs 2.01 GB file), so more rescoring reads go to disk. That explanation fits the numbers but was not
  traced.
- **Recall on narrow filters is 0.90–0.94 for every variant, int8 included.** Since int8 is no better, the loss is
  not from quantization: it comes from how filtered HNSW search reaches the few matching points. The `recent`
  filter (14%) keeps 0.97–0.98. Suggested fixes, **untested**: a larger `hnsw_ef` on filtered queries, or exact
  search over the matches when the filter is very selective (the topic + recent filter matches about 12k papers).
  For reference, pgvector's topic-filter recall at L in the main benchmark was 0.21.
- **Cold start is a few seconds**: TQ2 and BQ2 were ready 5.3 s after `docker start` from a dropped page cache on
  NVMe, and answered the first query correctly in 56–59 ms. int8: 8.8 s and 80 ms. Postgres's first query was
  34–39 ms. Network block storage (EBS) was not tested.
- **TQ2 vs BQ2 + 8-bit query**: same memory and similar speed; TQ2 had slightly higher filtered recall
  (0.933 vs 0.919 on topic) and throughput (313 vs 282 QPS), BQ2 built faster (291 s vs 534 s) and had slightly
  higher plain recall (0.999 vs 0.998). The guess before the test ("TQ4 fits L in 8 GB at about 0.99") was right
  but conservative: TQ4 gave 0.999 at 8 GB, and TQ2 went one step further into 4 GB.

### Disk
At the end, `du` reported about 35 GB for Qdrant's storage and 32 GB for Postgres's data directory (both on NVMe).

## 5. Comparison

| for L (6.8M vectors, 176M edges) | memory | kNN p50 / recall@10 | hybrid p50 | graph 2-hop p50 | writes |
|---|---|---|---|---|---|
| **Qdrant TQ2 + Postgres plain tables** (this spike) | **4 GB + 4 GB** | **4.9 ms / 0.998** | **11.0 ms** (4 GB) | **4.6 ms** | upsert + transaction, visible immediately |
| Qdrant BQ2 + 8-bit query + Postgres (this spike) | 4 GB + 4 GB | 5.2 ms / 0.999 | 11.1 ms | 4.6 ms | same |
| LanceDB IVF_PQ + DuckDB files ([page 10](10-Spike-LanceDB-DuckDB-Files-at-L.md)) | 4 GB (0.4 GB RSS) | 28.3 ms / 0.994 | not measured | 8.9 ms | custom writer, publish step and replica sync |
| LanceDB IVF_HNSW_SQ + DuckDB files (page 10) | 16 GB (9 GB RSS) | 8.7 ms / 0.994 | 31.2 ms | 8.9 ms | same |
| Qdrant int8 (this spike, m7gd.4xlarge) | 8 GB at its cap; OOM at 4 GB | 20.4 ms / 0.998 | 19.5 ms | – | – |
| Qdrant int8 + FalkorDB (earlier L run, r8g.2xlarge, 52 GiB cap, 8 CPUs) | Qdrant peak 14.6 GiB | 4.0 ms / 0.9987 | 58 ms (with FalkorDB) | 0.4 ms (FalkorDB) | – |

The rows are not all on the same machine or CPU count (the last row had 8 CPUs and a 52 GiB cap), so compare
orders of magnitude, not single milliseconds.

What changed: the simple write path no longer costs memory or speed. Qdrant TQ2 needs about the same memory as
the file design's best low-memory option and answers about 5× faster, and Postgres plain tables answer the graph
questions correctly in 4 GB.

## 6. Decision

Reported to the user: go with **Qdrant (TurboQuant 2-bit, or binary 2-bit with an 8-bit query) + Postgres with
plain tables**, plus a nightly parquet export to S3 for DuckDB analytics and backups. At M the same Qdrant setup
would need well under 1 GB (estimate from the sizes above).

The user's reply closed the design phase:

> *"ok, qdrant + postgres and duckdb for the graph analysis sounds great. i ran this for workflows and some UI, so
> i could even get qdrant to scale to zero easily (if running in k8s, i would just save the volume)"*

The scale-to-zero discussion and the final decision record are on
[page 13](13-Final-Architecture-and-Decision-Log.md).

Open items left from this spike, none blocking: filtered recall on narrow filters (0.90–0.94); cold start on
network block storage; ingest latency on TQ2 (the ingest ran on int8); HNSW on the cold tier (proposed, not run).

## 7. Bugs fixed while building the spike

| problem | fix |
|---|---|
| Smoke test: `R="uv run ... qptest.py"` used as one word by zsh, so every step failed with "no such file" | a shell function instead of a variable |
| A bare `wait` in userdata would have blocked forever on the background loop that copies logs to S3 | wait on specific PIDs (image pulls, upload, TQ4 build) |
| JSON quoting broke inside `python -c` when adding fields to result lines | extra fields passed through an `EXTRA` environment variable |
| `docker update -q` may not exist | `-q` removed |
| Postgres needed different CPUs for load (0–3) and queries (2–3) | `pg_run` takes a CPU argument |
| `pg_isready` loops could hang forever | bounded loops |
| Postgres killed abruptly on restart | `docker stop -t 60` before `rm` |
| A cancelled statement would need a rollback before the next query | autocommit connections in `pgquery` |
| Container cgroup path differs between Docker setups | `cg()` checks both `system.slice/docker-<id>.scope` and `docker/<id>` |
| Smoke test: `qindex` waited 180 s on the small collection, which never turned "busy" | the fallback timer; does not happen at L |

## 8. Cost

- The instance ran about 61 minutes (log: start containers at 4 min, done at 61 min), reported as about
  **$0.95** (m7gd.4xlarge at $0.8543/h on demand; cap about $1.50).
- No new S3 data beyond the L inputs already uploaded.

## Sources

- Code: `bench/qptest.py`, `bench/aws/qptest.sh`
- Results: `data/bench/qptest.jsonl`; earlier comparison rows from `data/bench/ltest.jsonl` and
  `data/bench/results.jsonl` (`qdrant_int8+falkordb`, tier L); L filters and selectivities from
  `data/bench/L/manifest.json`
- Transcript: phase 6 (quantization and Postgres questions and answers, design,
  smoke test, launch, partial and final results); phase 7 (summary, cold-start fields, user
  decision); saved memories `db-bench-qptest`, `db-bench-l-int8`, `db-bench-l-results`, `db-stack-decision`
- Documentation consulted through Context7 (not measured): Qdrant quantization guide (TurboQuant, binary 1/1.5/2-bit,
  `query_encoding`, product quantization, the compression table), memory tiers and `low_memory_mode`, config
  mismatch optimizer; PostgreSQL resource configuration (`work_mem`, `hash_mem_multiplier`) and kernel resources
  (`vm.overcommit_memory=2`)
