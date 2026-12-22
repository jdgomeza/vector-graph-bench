# 10. Spike: LanceDB + DuckDB files at L ("option A")

> Date: 2026-12-21. Previous page: [Serverless files architecture and the S3 spike](09-Serverless-Files-Architecture-and-S3-Spike.md).
> Next: [Write path and ingest](11-Write-Path-and-Ingest.md).

The S3 spike had shown how a files-on-S3 design behaves at tier M (0.68M claim vectors). The next question was
whether that design still works at tier L (6.8M paper vectors, 176M citation edges) inside a container small
enough to be cheap. This page covers the options we laid out after the S3 spike, the spike we ran to test the
leading option at L, and what it measured.

Terms used here:
- **kNN**: k-nearest-neighbour search. We ask for the 10 nearest vectors by cosine similarity.
- **recall@10**: the share of the exact top 10 (computed offline by brute force) that the engine returned.
- **p50 / p95**: median and 95th-percentile latency over the timed queries.
- **IVF**: an index that clusters the vectors into *partitions* and searches only the `nprobes` partitions
  nearest the query.
- **IVF_HNSW_SQ**: LanceDB index type. IVF partitions, each with an HNSW graph (a navigable small-world graph
  index) over vectors compressed to 8-bit scalars (SQ, scalar quantization).
- **IVF_PQ**: LanceDB index type. IVF partitions over vectors compressed with product quantization (PQ): each
  vector is split into sub-vectors and each sub-vector is replaced by a 1-byte code. Much smaller, less precise.
- **refine factor**: LanceDB re-ranks `limit × refine_factor` candidates using the full float32 vectors read from
  the table. It recovers precision lost to compression at the cost of extra reads.
- **OOM**: out of memory. Here it means the kernel killed the process for exceeding its memory cap (exit code 137).
- **Hybrid query**: the benchmark's combined vector + graph question: "the 10 nearest papers (similarity at
  least 0.65) that neither cite nor are cited by the query paper". It needs a graph lookup (the query paper's
  citation neighbours) and a filtered vector search.
- **2-hop**: count the distinct papers reachable in one or two outgoing citation hops from a seed paper.

Unless noted, "GB" in the result tables is what the scripts compute, bytes / 2^30 (GiB). Memory caps are the
`systemd-run MemoryMax` values, also in GiB.

## 1. The question: "what are our viable solutions and the trade-offs?"

After the S3 results, we asked: *"good, given these results, what are our viable solutions and the tradeoffs"*.

Before answering, Claude Code pulled the saved findings from earlier phases and checked licences on GitHub
(`gh api repos/<org>/<repo>/license`). That check changed one option: FalkorDB's `LICENSE` file says it is
dual-licensed under **SSPL-1.0 or AGPL-3.0-only**. That is stricter than the Neo4j GPLv3 we had already decided
to avoid. Qdrant and LanceDB both reported Apache-2.0.

The answer laid out three options:

| | **A. DuckDB + LanceDB files, served from containers** | **B. Same files, Lambda reading S3 directly** | **C. Qdrant server (+ a graph engine)** |
|---|---|---|---|
| How it runs | Data lives on S3. Each container downloads the files at start-up and queries them in-process. | Each request opens the files on S3. Nothing runs between requests. | A long-running database process with its data on its own disk. |
| Speed at M (measured) | Hybrid 20 ms on 2 CPU / 4 GB (S3 spike, local gp3 disk); 9 ms on 8 CPUs (M embedded run). 2-hop 13 ms. | First call about 5 s, then about 200 ms (S3 spike). | Not run at M in the same setup. |
| Speed at L | **Not tested** at that point | **Not tested** | Qdrant int8: kNN 4 ms, hybrid 58 ms with FalkorDB ([L tier](07-L-Tier-on-EC2.md)). |
| Memory | Hybrid fits in 4 GB at M (index about 0.8 GB). | Same per instance. | About 15 GiB for Qdrant int8 at L, plus about 15 GiB for FalkorDB. |
| Cost when idle | One small container running all the time. | Close to $0 (S3 storage only). | One large VM running all the time. |
| Scaling | Add copies of the container. Split vectors into buckets past ~200M (as in the AWS article). | Automatic. Fan out across buckets. | Qdrant's cluster mode, which is open source. |
| Writes | Batch: rebuild the files and publish them. DuckDB allows one writer per file. | Same | Live inserts and updates |
| Graph | SQL. PageRank 0.37 s and WCC 0.9 s at M. Complex traversals are wordier than Cypher. | Same | Cypher, if FalkorDB is the graph engine. |
| Licences | MIT (DuckDB) and Apache 2.0 (LanceDB) | MIT and Apache 2.0 | Qdrant Apache 2.0. **FalkorDB SSPL or AGPL-3.0.** |

Options A and B use the same files and code, so moving between them is a deployment change, not a migration.

The same answer listed what the benchmark had already ruled out (details on earlier pages):
- **Postgres with pgvector + Apache AGE**: at L the HNSW build took 2.7 h, topic-filter recall was 0.21, and AGE
  path queries ran out of memory.
- **FalkorDB alone**: keeps everything in RAM and ran out of memory at L; also SSPL/AGPL.
- **ArcadeDB and SurrealDB**: vector index builds at L were too slow.
- **LadybugDB**: graph side fast and correct, but vector search about 70× slower than LanceDB at M (216 ms), one
  whole-graph query failed with its buffer pool full, and its graph-algorithm extension was broken on macOS and
  Linux.
- **Qdrant alone, graph in application code**: fastest at L (hybrid 5.4 ms) but the graph is only arrays in the
  application, which does not fit the "reasoned connections" we plan to add.

**Recommendation at that point: option A**, because it matched "start small, scale high": one small container
today, MIT/Apache licences only, parquet and Lance files on S3, scale by adding identical containers. Option B
stayed available for low-traffic or batch jobs where a 5 s cold start doesn't matter.

Three open questions came with it:
1. **Option A had not been run at L.** The DuckDB graph should be fine (the L graph is about 1.2 GB as parquet).
   LanceDB with 6.8M vectors and an index of roughly 8 GB was untested; if the index has to sit in memory, a
   container would need about 16 GB, or a smaller quantized index. This was the main risk.
2. **Writes were batch only** in this design. (This became the next discussion: [page 11](11-Write-Path-and-Ingest.md).)
3. **Graph queries are SQL**, verbose for multi-hop typed patterns, though DuckDB had been correct on every graph
   query; DuckPGQ could add property-graph syntax on the same tables.

The user approved the test: *"let's launch option A at L on a small ec2, keep the test data in s3"*.

## 2. Spike design

Code: `bench/ltest.py` (build and query) and `bench/aws/ltest.sh` (self-terminating EC2 launcher).

### What we wanted to learn
- How long a new replica takes to pull the L files from S3.
- Whether a 16, 8 or 4 GB container can hold the L index, and how fast queries are when it can't.
- 2-hop and hybrid latency at L.
- The IVF_PQ index from the AWS/Metagenomi article as a low-memory fallback.

### Machine and setup
- **Instance**: r7gd.2xlarge (Graviton, 8 vCPU, 64 GiB, 1 × 475 GB local NVMe SSD), $0.5443/h on demand
  (price fetched from the AWS pricing API on 2026-12-21). Amazon Linux 2023 arm64, 30 GB gp3 root.
- Chosen for the **local NVMe**: the design assumes each replica copies the files to fast local disk.
- `shutdown -h +120` and "instance-initiated shutdown = terminate", so the worst case was about $1.10.
- The NVMe is formatted (XFS) and mounted as the working directory. Code and the L tier inputs are synced from
  S3. The AWS CLI was set to 64 concurrent requests and 64 MB multipart chunks.

### Build (whole machine)
- **`vec_hnsw`**: LanceDB 0.42.1 table with all 6,814,752 paper vectors (1024-d, cosine) plus `id`, `kind`
  (topic), `year`. Index **IVF_HNSW_SQ** with `ceil(n / 250,000)` = **28 partitions**, `m=16`,
  `ef_construction=128`; a BTREE scalar index on `id`. Rows are streamed from parquet in 50k batches (memory
  bounded).
- **`graph.duckdb`**: DuckDB file with `cites` (176M rows, sorted by `src`) and `cites_u` (both directions,
  sorted), built with `memory_limit=40GB` and the temp directory on the NVMe.
- **Query set**: 51 query vectors with exact top-10 ground truth, 51 hybrid queries with their exact answers,
  51 2-hop seeds with reference counts. The first item of each set is the "first query"; the other 50 are timed.
- **`vec_pq`** (built last, "if time allows"): **IVF_PQ** with `int(sqrt(n))` = **2,610 partitions** and
  `dim / 16` = **64 sub-vectors**, the recipe in the AWS article.

### Replica pull
After the build, `vec_hnsw.lance` and `graph.duckdb` were uploaded to S3, the page cache dropped, and the files
pulled into a fresh folder with `aws s3 sync`, as a new replica would. All HNSW, hybrid and DuckDB queries read
that pulled copy. (The PQ table was built later and copied locally, not pulled from S3.)

### Query runs: "small containers" on one big machine
Each query run is a fresh Python process:
```
sync; echo 3 > /proc/sys/vm/drop_caches          # cold page cache (skipped for the "restart" run)
LTEST_CACHE_GB=<c> systemd-run --scope -p MemoryMax=<m>G -p MemorySwapMax=0 -p AllowedCPUs=0-1 \
  taskset -c 0,1 python bench/ltest.py query <mode> <replica> <qdir>
```
- **2 CPUs**, a hard memory cap (16, 8 or 4 GiB), no swap. A run that exceeds the cap is killed and recorded
  as `failed_rc: 137`.
- **LanceDB index cache** set per run with `lancedb.Session(index_cache_size_bytes=...)`. LanceDB's default is
  6 GB (from LanceDB's docs, checked through Context7), which would not fit a 4 GB container. We used 12 GB in
  the 16 GB container, 5 GB in 8 GB, 2 GB in 4 GB, and one extra run with the 6 GB default in 4 GB.
- Each process records import time, open time, first-query time, bytes read from storage
  (`/proc/self/io read_bytes`, so page-cache hits are excluded), p50/p95, recall and peak RSS (resident memory).
- Sweeps: HNSW at `nprobes` 5, 10, 20 with refine 2 (ef 100); PQ at (nprobes 50, refine 10) and (100, 50).
- Modes: `hnsw`, `pq`, `duck` (2-hop over `graph.duckdb`, DuckDB with 2 threads, file attached read-only),
  `hybrid` (DuckDB returns the query paper's neighbours from `cites_u`; LanceDB searches `vec_hnsw` with prefilter
  `id NOT IN (...)`, `distance_range` upper bound 0.35, nprobes 10, refine 2).

Run order: hnsw 16/12 cold; hnsw 16/12 restart (no cache drop); hybrid 16/12; duck 16; hnsw 8/5; hybrid 8/5;
hnsw 4/2; hybrid 4/2; duck 4; hnsw 4 with the default 6 GB cache; then build `vec_pq`; pq 4/2; pq 8/5.

### Before spending money
A local smoke test ran every code path on a 100k-row slice of M (`LTEST_TIER=M LTEST_ROWS=100000`). Recall was
low there (0.37), which was expected: the ground truth covers all of M and only a slice was indexed. The point
was that build, PQ build and all four query modes ran.

## 3. Results

Machine for all rows: r7gd.2xlarge, query processes on 2 CPUs, tier L (6,814,752 vectors × 1024-d;
175,988,034 citation edges). Source: `data/bench/ltest.jsonl`.

### Build, size and transfer

| step | time | size |
|---|---|---|
| Download L inputs from S3 | 241 s | (vectors.parquet 24.9 GiB + graph and ground truth) |
| `vec_hnsw` write (6.8M rows) | 85.4 s | |
| `vec_hnsw` IVF_HNSW_SQ index | **799.8 s** (13.3 min, 8 vCPU) | index 7.65 GB; whole table 33.71 GB |
| BTREE on `id` | 0.3 s | |
| `graph.duckdb` (cites + cites_u) | **11.5 s** | 1.71 GB |
| Upload `vec_hnsw` + graph to S3 | 188 s | |
| **Replica pull from S3** (cold cache, `aws s3 sync`) | **202.5 s** | 35.41 GB (about 175 MiB/s, computed) |
| `vec_pq` write | 85.0 s | |
| `vec_pq` IVF_PQ index | **175.5 s** (2.9 min) | index **0.49 GB**; whole table 26.55 GB |

### LanceDB IVF_HNSW_SQ by container size

| container | index cache | first query | nprobes 5 / refine 2 | **nprobes 10 / refine 2** | nprobes 20 / refine 2 | disk read per query (np10) | peak RSS |
|---|---|---|---|---|---|---|---|
| 16 GB, cold | 12 GB | 3,121 ms (2,645 MB read) | 0.982, p50 7.0 ms, p95 867 ms | **0.994, p50 8.7 ms, p95 9.8 ms** | 0.996, p50 14.2 ms | 0 MB | 9,027 MB |
| 16 GB, restart (file cache warm) | 12 GB | 1,797 ms (0 MB read) | 0.982, p50 6.2 ms, p95 370 ms | 0.994, p50 8.8 ms | 0.996, p50 13.7 ms | 0 MB | 9,444 MB |
| 8 GB, cold | 5 GB | 3,272 ms | 0.982, p50 481 ms | 0.994, **p50 1,135 ms**, p95 2,898 ms | 0.996, p50 2,669 ms | **798 MB** | 7,527 MB |
| 4 GB, cold | 2 GB | **killed, rc 137** | | | | | |
| 4 GB, cold | 6 GB (default) | **killed, rc 137** | | | | | |

Import of `lancedb` took about 1.2 s cold (0.8 s on restart); opening the table 31 ms.

What the numbers say:
- **16 GB works**: 8.7 ms at recall 0.994. Over the whole run the process read 7,272 MB from disk, about the size
  of the 7.65 GB index. The p95 of 867 ms in the first sweep (nprobes 5), with 92.5 MB read per query, and then
  0 MB per query in the later sweeps, suggests the index partitions are loaded into the cache lazily as queries
  touch them; once all are loaded, reads stop. That is our reading of the counters, not something we traced.
- **8 GB collapses rather than degrades**: with a 5 GB cache the 7.65 GB index does not fit, so partitions are
  evicted and re-read. Each nprobes-10 query read about 800 MB and took over a second; the run read 138 GB in
  total. The "8 GB thrash".
- **4 GB is killed**, with a 2 GB cache and with the 6 GB default. We did not investigate where the memory went
  beyond the cache cap; the result is simply that IVF_HNSW_SQ at L does not run in 4 GB.
- **Restart without a cache drop** still needed 1.8 s for the first query while reading nothing from disk. Our
  reading: the time goes into loading the index from the OS file cache into the process.

### LanceDB IVF_PQ (the AWS article's index)

| container | index cache | first query | nprobes 50 / refine 10 | **nprobes 100 / refine 50** | disk read per query | peak RSS |
|---|---|---|---|---|---|---|
| **4 GB, cold** | 2 GB | **106 ms** (165 MB read) | 0.978, p50 19.6 ms, p95 29.4 ms | **0.994, p50 28.3 ms, p95 38.1 ms** | 5.71 MB / 3.49 MB | **407 MB** |
| 8 GB, cold | 5 GB | 106 ms | 0.978, p50 19.0 ms | 0.994, p50 24.6 ms, p95 30.2 ms | 5.75 MB / 3.45 MB | 548 MB |

- **IVF_PQ runs L in a 4 GB container using 0.4 GB of process memory**, at recall 0.994 and 28 ms.
- The price is disk: every query re-ranks candidates against the full float32 vectors, reading 3.5 to 5.7 MB from
  the 26.5 GB table. That is fine on local NVMe. On S3 at M the same index type had cost 294 ms per query
  (see [page 09](09-Serverless-Files-Architecture-and-S3-Spike.md)), so the table has to be on local disk.
- The second sweep read less per query than the first even though it probes more partitions. The likely cause is
  that the first sweep had already cached part of what the second needs; we did not test the order the other way.
- For comparison, at M on S3 the same recipe gave recall 0.88 at (nprobes 20, refine 10) and 0.966 at
  (40, 50). At L, nprobes 100 / refine 50 reached 0.994.

### DuckDB graph and hybrid

| run | container | first query | p50 | p95 | result | disk read per query | peak RSS |
|---|---|---|---|---|---|---|---|
| DuckDB 2-hop over 176M cites | 16 GB | 36 ms | **8.9 ms** | 33.0 ms | correct 1.0 | 7.3 MB | 423 MB |
| DuckDB 2-hop | **4 GB** | 35 ms | **8.9 ms** | 35.5 ms | correct 1.0 | 7.3 MB | 427 MB |
| Hybrid (DuckDB neighbours + LanceDB HNSW_SQ) | 16 GB | 3,002 ms | **31.2 ms** | 1,064 ms | recall 0.994 | 92.8 MB | 9,203 MB |
| Hybrid | 8 GB | 2,951 ms | 1,271 ms | 3,138 ms | recall 0.994 | 807 MB | 7,270 MB |
| Hybrid | 4 GB | **killed, rc 137** | | | | | |
| Hybrid with IVF_PQ | – | **not run** | | | | | |

- **The graph is a non-issue at L**: 176M edges in a 1.7 GB file, 2-hop in 8.9 ms with 0.4 GB of memory, all
  answers correct, DuckDB import 0.16 s and attach 88 ms.
- Hybrid follows the vector index: fine at 16 GB, thrashing at 8 GB, killed at 4 GB. Hybrid with the PQ index
  was not in the run plan. We estimated 30 to 40 ms from the rows above; that is an estimate, not a measurement.

## 4. What it meant

Reported to the user right after the run:
- **The file design can serve L from a 4 GB container**, using IVF_PQ plus re-ranking against the full vectors on
  local NVMe. That is well below Qdrant int8's measured peak of 14.6 GiB at L.
- **IVF_HNSW_SQ needs a container that holds the whole 7.7 GB index.** Below that, latency jumps from 9 ms to
  over a second; there is no gentle slope.
- **Replicas are not instant**: 35 GB took 3.4 minutes to pull with the AWS CLI. A faster downloader would cut
  that, but a new replica is minutes away, not seconds.
- **DuckDB's graph is cheap and correct at L.**
- **The bar for Qdrant**: recall 0.994 at about 28 ms in 4 GB. Qdrant's TurboQuant 4-bit or 2-bit might reach a
  similar footprint while keeping writes simple; that became the next spike
  ([page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

While this instance was running, the conversation had already moved to the write path
([page 11](11-Write-Path-and-Ingest.md)). The write-path discussion is what eventually moved the decision away
from option A, not these numbers: the file design passed its memory test at L.

## 5. Bugs and fixes along the way

| problem | fix |
|---|---|
| `/proc/self/io` does not exist on macOS, so the local smoke test failed | `io_read()` returns 0 when the file is missing |
| Needed a quick local run without the 26 GB L data | `LTEST_TIER` and `LTEST_ROWS` env vars (smoke test only) |
| `bc` may not be installed on the AMI | timings computed with `awk` |
| `RC=$?` after a pipeline inside `$(...)` captured the wrong exit code, so OOM kills would not be recorded | query output written to a file first, then the last JSON line read from it; failures recorded as `failed_rc` |
| Launch failed with "permission denied" | `chmod +x bench/aws/ltest.sh` |

The userdata script was rendered locally and checked with `bash -n` before launch, since escaping inside the
heredoc is easy to get wrong.

## 6. Cost

- Instance ran about 45 minutes, about **$0.40** (r7gd.2xlarge at $0.5443/h; cap $1.10).
- S3: the spike left about 35 GB under a `bench/ltest/` prefix (about $0.80/month). With the S3 spike's data and
  the L inputs, the benchmark kept about 75 GB on S3 (about $1.70/month), kept at the user's request.

## Sources

- Code: `bench/ltest.py`, `bench/aws/ltest.sh`, `bench/aws/upload.sh`
- Results: `data/bench/ltest.jsonl`; L tier description `data/bench/L/manifest.json`
- Earlier results quoted: `data/bench/results.jsonl` (L int8 run), `data/bench/s3test.jsonl`
- Transcript: phase 6 (options answer, ltest design, launch, results report);
  phase 5 (S3 spike context); saved memories `db-bench-ltest`, `db-bench-s3test`,
  `db-bench-l-int8`
- Documentation consulted (not measured): LanceDB `Session(index_cache_size_bytes)` default 6 GB (LanceDB docs
  via Context7); FalkorDB licence (GitHub API)
