# 13. Final architecture and decision log

This page ties the study together. The first half describes the architecture we chose on 2026-12-21, why it fits
our use case and its expected growth, how big it has to be, and how to run it. The second half is a chronological
log of every significant decision and change of direction, with the evidence behind each one and what we would
revisit.

Every number here comes from our own runs (`data/bench/*.jsonl`) or from the session transcript. Estimates are
labelled as estimates. Dates are local calendar dates (UTC−8); the transcript itself records UTC.

## The use case in one paragraph

Our research tool extracts claims from scientific papers (arXiv and OpenAlex), embeds each claim and paper as a
1024-dimension vector (Qwen3-Embedding-0.6B, cosine similarity), and links similar claims and citations into a graph.
LLM-driven workflows and a UI query it. The queries that matter are: nearest neighbours (kNN), kNN with a filter
(year, claim kind, topic), "everything above a similarity threshold", short graph traversals (2 hops, shortest path),
whole-graph analytics (PageRank, connected components) and one hybrid query: "papers similar to this one that it
neither cites nor is cited by". Claims arrive during the day, as users parse papers, and the service searches for
similar claims straight after embedding a new one. Graph queries sit behind an LLM, so a couple of seconds is
acceptable there; vector search feeds interactive steps and should be fast. Today the claim store holds about 679k
claims (our tier M); the study used a 6.8M-vector, 176M-edge OpenAlex set (tier L) as the growth target. See
[Use case and requirements](01-Use-Case-and-Requirements.md) and [Data inventory and tiers](02-Data-Inventory-and-Tiers.md).

## The architecture

```
  parsing workflows / UI
          │ parsed documents
          ▼
   ┌──────────────┐      ┌───────────────────────────────────────────────┐
   │ queue        │ ───► │ ingest worker(s)                              │
   │ (+ dead-     │      │ per claim: embed → search Qdrant → decide     │
   │  letter q.)  │      │ links → upsert Qdrant (wait=true) → one       │
   └──────────────┘      │ Postgres transaction (claim + edges)          │
                         └───────────┬─────────────────────┬─────────────┘
                                     │                     │
                         ┌───────────▼───────────┐ ┌───────▼────────────────────┐
   LLM workflows, UI ──► │ Qdrant (vectors)      │ │ Postgres (system of record)│ ◄── LLM workflows, UI
   kNN, filters,         │ 2-bit quantized copy  │ │ plain tables: claims,      │     2-hop, neighbours,
   threshold, hybrid     │ in RAM, originals on  │ │ papers, edges; two B-tree  │     bounded paths,
                         │ local disk, ~4-5 GiB  │ │ indexes per edge table     │     hybrid exclusions
                         └───────────┬───────────┘ └───────┬────────────────────┘
                                     │ snapshots           │ nightly parquet export
                                     ▼                     ▼
                         ┌──────────────────────────────────────────────┐
                         │ S3: Qdrant snapshots + parquet (claims,      │
                         │ edges, vectors) = backup and rebuild source  │
                         └───────────────────────┬──────────────────────┘
                                                 ▼
                              DuckDB batch jobs: PageRank, components,
                              clusters, whole-graph patterns
```

| Component | Role | Licence | What we measured for it |
|---|---|---|---|
| **Qdrant** (tested 1.20.4) | All claim and paper vectors; kNN, filtered kNN, threshold search, the vector half of the hybrid query | Apache 2.0 | L: TurboQuant 2-bit in a 4 GiB / 2 CPU container, kNN p50 4.9 ms at recall@10 0.998 ([page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)) |
| **Postgres** (tested 18, plain tables, no extensions) | System of record for claims, papers and edges; live writes in transactions; 1–2 hop lookups; bounded traversals | PostgreSQL licence | L: 176M cites, 2-hop p50 4.6 ms, all correct, peak 2.09 GiB in a 4 GiB / 2 CPU container |
| **Nightly parquet export to S3** | Backup, rebuild source, and input for analytics | – | Not built or measured yet (follow-up) |
| **DuckDB** (tested 2.0) | Whole-graph analytics on the parquet export: PageRank, connected components, clustering, pattern counts | MIT | M: PageRank 0.37 s, WCC 0.88 s, all graph answers correct; L: 176M cites in a 1.71 GB file, 2-hop p50 8.9 ms using about 0.4 GB |
| **Queue + ingest worker** | Ordered, retryable writes; search-then-write in one place | (queue service chosen separately) | L: 2,000 claims, read-your-writes 1.0, near-duplicate found 1.0, upsert 1.6 ms, Postgres transaction 0.8 ms |
| **Kubernetes** | Qdrant as a StatefulSet scaling between 0 and 1, keeping its volume; Postgres small and always on (or managed) | – | Cold start at L on local NVMe after a cache drop: ready 5.3 s, first query 57 ms |

### The Qdrant collection, as tested

- Original float32 vectors with memory tier `COLD` (on disk, read only to re-rank).
- Quantized copy `PINNED` in RAM. Two acceptable choices:
  - **TurboQuant 2-bit** (`TurboQuantization`, `bits=BITS2`);
  - **binary 2-bit with an 8-bit query** (`BinaryQuantization`, encoding `TWO_BITS`, `query_encoding=SCALAR8BITS`).
- HNSW m=16, ef_construct=128, in Qdrant's default (cached) tier. The on-disk HNSW variant we had proposed was not run.
- Payload indexes on `kind` (keyword) and `year` (integer).
- Search with `hnsw_ef=100` and rescoring with oversampling 2 (`ef100os2` in the results).

### The Postgres settings, as tested at L

`work_mem` 32MB, `hash_mem_multiplier` 2, `max_parallel_workers_per_gather` 0, `max_connections` 40,
`random_page_cost` 1.1, `jit` off, `temp_file_limit` 5GB, `statement_timeout` 10s,
`idle_in_transaction_session_timeout` 60s, `shared_buffers` 1GB in the 4 GiB container (2GB in the 8 GiB one).
The edge table is `cites(src bigint, dst bigint)` with B-tree indexes on `(src, dst)` and `(dst, src)`.

## Why this fits the use case

| Requirement | Evidence | Where |
|---|---|---|
| Fast kNN and hybrid at the growth size (L, 6.8M vectors) | TurboQuant 2-bit at 4 GiB: kNN p50 4.9 ms, recall 0.998; hybrid p50 11.0 ms, recall 0.998; 313 queries/s with 8 clients on 2 CPUs | `data/bench/qptest.jsonl` |
| Small, cheap footprint (the user's "start small" goal) | Qdrant's own memory 2.53 GiB, Postgres peak 2.09 GiB (anon 0.02 GiB, the rest file cache). The first L benchmark used 25 GiB for Qdrant alone and the 52 GiB cap for Postgres with pgvector + AGE | `qptest.jsonl`, `results.jsonl` |
| A claim must be searchable straight after it is written | `upsert(wait=True)` then search: visible right after write 1.0, near-duplicate pair found by the next search 1.0 (2,000 claims, 4 workers) | `qptest.jsonl` step `ingest` |
| Writes all day, from several workers, without our own commit protocol | Qdrant and Postgres both accept concurrent writes; the queue gives retries and a dead-letter queue. The file-based design needed a single writer, a two-step publish to S3 and a nightly compaction we would own | [Write path](11-Write-Path-and-Ingest.md) |
| Graph traversal correct at 176M edges | Plain tables: 2-hop correct 1.0 (p50 4.6 ms); shortest path ≤6 hops by bidirectional BFS in the client, correct 1.0, p50 97 ms, p95 3.1 s. Apache AGE ran out of memory on the same path queries | `qptest.jsonl`, `results.jsonl` |
| Whole-graph analytics; a richer "reasoned" graph later | DuckDB answered every graph workload correctly at M, including PageRank (top-100 overlap 1.0) and WCC; batch jobs on parquet do not touch the live store | `results.jsonl` (M, `duckdb`) |
| Permissive licences | Qdrant Apache 2.0, Postgres licence, DuckDB MIT. We avoided Neo4j Community (GPLv3), FalkorDB (SSPLv1 / AGPLv3), Memgraph and SurrealDB (BSL 1.1) | [Licences](08-Quantization-Licences-and-Embedded-Engines.md) |
| Can scale to zero for workflow and UI traffic | Qdrant keeps everything on its volume; restart from an empty page cache was ready in 5.3 s with a 57 ms first query | `qptest.jsonl` (`ready_s`, `first_query_ms`) |
| Boring to operate | Two well-known servers, no extensions, no custom file-publishing protocol | – |

## Sizing at M and L

L is the growth target: 6,814,752 paper vectors, 25.9M paper nodes, 175,988,034 citation edges. M is today's claim
store: 678,938 claims, about 2.6M nodes and 12.5M edges. Memory figures in `qptest.jsonl` are bytes / 2^30, so they
are GiB, and the container caps (`docker --memory 4g`) are GiB too.

### L, measured (m7gd.4xlarge, local NVMe, each query container capped at 2 CPUs, page cache dropped before each start)

| | Qdrant TurboQuant 2-bit | Qdrant binary 2-bit + 8-bit query | Postgres 18 plain tables |
|---|---|---|---|
| Container cap | 4 GiB | 4 GiB | 4 GiB |
| Own memory (anon) / peak incl. file cache | 2.53 / 4.0 GiB | 2.48 / 4.0 GiB | 0.02 / 2.09 GiB |
| Disk | 35 GB (originals + index) | 35 GB | 32 GB (table 7.26 GB + indexes 10.34 GB, plus WAL and other files) |
| Ready after start | 5.3 s | 5.3 s | – |
| First query | 57 ms | 58 ms | 34 ms |
| kNN p50 / p95, recall@10 | 4.9 / 5.8 ms, 0.998 | 5.2 / 5.9 ms, 0.999 | – |
| Filtered recall: recent (14.4%) / topic (1%) / topic+recent (0.18%) | 0.979 / 0.933 / 0.919 | 0.966 / 0.919 / 0.903 | – |
| Hybrid p50, recall (Postgres exclusions, then Qdrant) | 11.0 ms, 0.998 | 11.1 ms, 1.0 | neighbour lookup 0.3 ms |
| Throughput | 313 queries/s, 8 clients | 282 queries/s, 8 clients | 3,478 2-hop queries/s, 16 clients |
| Graph | – | – | 2-hop 4.6 ms (p95 14.7), path 97 ms (p95 3.1 s), all correct |
| Build | upload 525 s + index 534 s | upload 525 s + index 291 s | COPY 31 s + indexes 130 s + VACUUM 19 s |

The same run showed what does not fit: TurboQuant 4-bit (anon 4.15 GiB) and int8 (anon 7.37 GiB) were killed for
running out of memory at 4 GiB. int8 at 8 GiB sat at its cap and slowed to 20.4 ms. Details on
[page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).

The DuckDB side was measured in the option-A spike (r7gd.2xlarge, NVMe, 2 CPUs): the L citation graph is a 1.71 GB
file built in 11.5 s; 2-hop p50 8.9 ms, p95 33–35 ms, correct 1.0, about 0.4 GB resident, in 4 GB and in 16 GB
caps. PageRank and WCC in DuckDB were **not** run at L (see follow-ups).

### M, mostly estimated

We did not rerun the final configuration at M. What we know:

- Measured at M (laptop Docker, 16 GB cap, 8 CPUs, 2026-12-16): Qdrant with float32 vectors and no quantization
  peaked at 3.39 GB, kNN recall 0.997 at 3.1 ms (ef=100). Qdrant + Postgres (with AGE) peaked at 6.0 GB together.
- Estimated from bits per dimension: the 2-bit copy of 679k × 1024 vectors is about 0.17 GB (1.7 GB at L), so Qdrant
  at M needs well under 1 GB of its own memory. This is arithmetic, not a measurement.
- Estimated: plain edge tables at about 40–50 bytes per row plus two B-tree indexes put M's 12.5M edges at about
  1.5 GB. Also not measured.

Recommended limits, from the measurements above: **Qdrant 4–5 GiB** (2.5 GiB own memory at L; the rest of a 4 GiB
cap filled with reclaimable file cache; 5 GiB leaves headroom), **Postgres 4 GiB** (2.09 GiB peak at L, nearly all
file cache). The same limits serve M with a large margin, so growing from M to L needs no resize.

### Growth beyond L (not measured)

- Qdrant's cluster mode, including sharding, is open source; only automatic resharding is Cloud-only. High
  availability needs at least 3 nodes (Raft majority). We did not run a cluster.
- The reasoned connections the user plans to add come from LLM passes, so their number is bounded by what those
  passes cost. Our estimate was "a few million edges" against 176M citations already in L: the graph gets richer
  (more node and edge types, properties) more than bigger.
- The parquet copy on S3 keeps a file-based option open at billion-vector scale, the case in the AWS LanceDB article
  we read (3.5B vectors in 200M-vector buckets). Our own S3 and option-A spikes measured what that design costs
  ([page 9](09-Serverless-Files-Architecture-and-S3-Spike.md), [page 10](10-Spike-LanceDB-DuckDB-Files-at-L.md)).

## Operational notes

These come from the last design discussion (2026-12-21). Items marked "untested" were not measured.

- **Cold start.** From a stopped container with an empty page cache on local NVMe, Qdrant TurboQuant 2-bit at L was
  ready in 5.3 s and answered its first query in 57 ms (correct). Postgres answered its first query in 34–39 ms. A cold
  request from the UI or a workflow would wait about 6 s at L, less at M.
- **Storage speed sets the cold start.** On start-up Qdrant reads the compressed vectors into memory: about 1.7 GB
  at L for 2-bit. Each query also reads about 20 full vectors from disk to re-rank. On network block storage the
  start-up is bounded by throughput: our estimate is about 15 s at 125 MB/s and about half that at 250 MB/s.
  **Untested.** The S3 spike showed the same effect for LanceDB: a cold first query took 5.1 s on gp3 at 125 MB/s
  against 3.0 s from S3 and 0.7 s with a warm cache.
- **One pod per volume.** A block volume attaches to one pod at a time, so run Qdrant as a StatefulSet that scales
  between 0 and 1. On AWS the volume lives in one availability zone, so the pod must be scheduled there.
- **Waking up.** Writes can wait in the queue while Qdrant is scaled to zero; the ingest worker wakes it when the
  queue has work. A UI request has to trigger the scale-up and wait about 6 s.
- **Readiness.** Use Qdrant's `/readyz` endpoint as the readiness probe. Our test harness waited on the same
  endpoint before every measured start.
- **Shutdown is safe.** An upsert with `wait=true` returns only after Qdrant has applied the write (through its
  write-ahead log), so stopping the pod loses nothing that was acknowledged. Give the pod a termination grace period
  anyway.
- **Memory limit: 4–5 GiB, not exactly 4.** TurboQuant 2-bit used 2.5 GiB itself and file cache filled the rest.
  The kernel reclaims file cache before it kills the process, so a full cap is not a failure by itself. TurboQuant
  4-bit and int8 were killed at 4 GiB.
- **Postgres.** It can scale to zero too, but a managed Postgres that pauses on its own is usually less work than
  doing it yourself; small and always on is also cheap (2.09 GiB peak at L). Keep the memory controls we tested:
  a connection pooler (PgBouncer) to cap active queries, small default `work_mem` raised per role, no parallel
  workers per query, `statement_timeout`, `temp_file_limit`, bounded recursive traversals, and whole-graph work only
  on the parquet export. On a VM, Postgres's docs recommend `vm.overcommit_memory=2`.
- **Backups.** Qdrant snapshots to S3 next to the nightly parquet export. The parquet export is the rebuild source
  anyway: Postgres holds the claims, and Qdrant can be reloaded from them (an L upload took 525 s, the 2-bit index
  534 s, on 12–16 vCPUs).
- **Ingest worker.** Make every write idempotent, keyed by claim id; use a dead-letter queue for poison messages; let
  the queue redeliver after a crash. The design discussion proposed writing Postgres first, then Qdrant, with a
  nightly check that both hold the same claims; our ingest test wrote Qdrant first, then Postgres. Either order works
  with idempotent retries; pick one and reconcile.

## What we ruled out, and why (L unless stated)

| Option | Why not | Page |
|---|---|---|
| Postgres alone (pgvector + Apache AGE) | HNSW build 2.7 h; kNN 41 ms; topic-filter recall 0.21; AGE shortest path ran out of memory; used the full 52 GiB cap | [7](07-L-Tier-on-EC2.md) |
| FalkorDB alone | Out of memory at the 52 GiB cap (keeps vectors and graph in RAM); SSPLv1 / AGPLv3 | [7](07-L-Tier-on-EC2.md), [8](08-Quantization-Licences-and-Embedded-Engines.md) |
| ArcadeDB, SurrealDB | Vector index not built within the time limits (2 h client timeout; 6 h run cap) | [7](07-L-Tier-on-EC2.md) |
| Qdrant + FalkorDB (float32) | Hybrid 1.1 s from memory contention on one 64 GiB box; fixed by int8 (58 ms) but still two servers and an SSPL/AGPL graph engine | [7](07-L-Tier-on-EC2.md), [8](08-Quantization-Licences-and-Embedded-Engines.md) |
| Qdrant alone with the citation graph as arrays in the application | Fastest at L (hybrid 5.4 ms) but no place for live edges or reasoned connections | [7](07-L-Tier-on-EC2.md) |
| Neo4j | Not tested, by choice: GPLv3 and no expected gain over the Qdrant design | [8](08-Quantization-Licences-and-Embedded-Engines.md) |
| LadybugDB | Graph fast and correct at M, but disk HNSW slow (216 ms kNN), one global query failed with a full buffer pool, algorithm extension broken | [8](08-Quantization-Licences-and-Embedded-Engines.md) |
| Lambda over S3 (option B) | About 5 s cold start and 165–206 ms warm queries at M | [9](09-Serverless-Files-Architecture-and-S3-Spike.md) |
| LanceDB + DuckDB files in containers (option A) | Works at L in 4 GB with IVF-PQ (28 ms, recall 0.994), but writes need a single writer, a publish protocol and nightly compaction we would own | [10](10-Spike-LanceDB-DuckDB-Files-at-L.md), [11](11-Write-Path-and-Ingest.md) |

## Open follow-ups

None of these blocks the decision; each would cost money or time and needs its own go-ahead.

1. **Cold start on network block storage** (EBS gp3 or a Kubernetes persistent volume). Measured only on local NVMe.
2. **Recall on narrow filters.** Every Qdrant variant, int8 included, reached only 0.90–0.94 on the topic filters, so
   the cause is filtered HNSW traversal, not quantization. Candidate fixes: a larger `hnsw_ef` on filtered queries,
   or exact search when the filter matches few points (topic+recent matches about 12k papers). Untested.
3. **Ingest latency on the chosen variant.** The ingest test ran on the int8 collection while it sat at its 8 GiB cap,
   so its search times (p50 36.7 ms before, 28.1 ms after the write; 47.6 items/s) are pessimistic. Rerun on
   TurboQuant 2-bit.
4. **Concurrent near-duplicates.** The ingest test sent each near-duplicate pair to the same worker, in order. Two
   near-duplicates handled by different workers at the same moment can miss each other. Options: route by topic to
   one consumer, or a periodic clean-up pass. Untested.
5. **DuckDB whole-graph analytics at L.** PageRank and WCC were measured in DuckDB only at M (0.37 s and 0.88 s). At L
   we have FalkorDB's numbers (9.1 s and 40.6 s) but not DuckDB's.
6. **The nightly export and the snapshot restore** are designed, not built. Their run times are unknown.
7. **A synthetic "reasoned layer"** (cluster nodes plus typed, scored edges on M) was proposed to check whether SQL
   and DuckDB stay comfortable as the graph gets richer. Not run.
8. **Qdrant version.** We tested 1.20.4; 1.21.0 was released on 2026-12-21, the day of the decision.
9. **High availability.** A 3-node Qdrant cluster was discussed, not tested.
10. **S3 test data.** About 75 GB (about $1.70/month) is kept until we decide to delete it ([costs](15-Costs-Timeline-and-Lessons.md)).

## Decision log

Each entry gives the date, what prompted it, the evidence, the decision, and what we would revisit. Quotes are the
user's words, lightly edited for typos.

### D1. Benchmark on our own data — 2026-12-16
- **Trigger:** "I want to test vector databases and graph databases and I think we can create a good mini benchmark
  with all the vectors and nodes-edges we have."
- **Evidence:** a data inventory: 663,708 claim vectors, 6,814,752 OpenAlex paper vectors (27.9 GB), a 176M-edge
  citation set, a 1.82B-edge OpenAlex mirror, all 1024-d float32. The project's DuckDB file was written by DuckDB 2.0,
  while the graph extension DuckPGQ was pinned to DuckDB 1.5.6, which was already a reason to look at other engines.
- **Decision:** build a database-agnostic export with exact ground truth, then one thin adapter per engine.
- **Revisit:** never needed to; every later spike reused the same tiers and ground truth.

### D2. Tiers and where they run — 2026-12-16
- **Trigger:** "let's try using docker for S and M, then AWS EC2 for the large."
- **Evidence:** S (56k claims, 305k nodes, 854k edges) and M (679k claims, 2.6M nodes, 12.5M edges) fit a laptop
  Docker VM with 31 GB and 14 CPUs; L (6.8M vectors, 176M edges) does not.
- **Decision:** S and M locally in memory-capped containers; L on EC2; XL (143M works, 1.82B edges) as an optional
  stress test.
- **Revisit:** XL was never built or run. It would have needed a 512 GiB machine ($3.77/h) and the decision did not
  depend on it.

### D3. Research subagents for versions and published baselines — 2026-12-16
- **Trigger:** "please use some subagents to fetch latest versions and some initial benchmarks so we have a baseline."
- **Evidence:** three parallel research agents (vector engines, graph engines, multi-model engines) produced
  [RESEARCH.md](../bench/RESEARCH.md). The closest published vector baseline was VIBE's msmarco-qwen-1024 (8.84M × 1024,
  one core, hnswlib recall@100 0.955 at 1,364 QPS). There were no published vector numbers for FalkorDB, ArcadeDB,
  SurrealDB or DuckDB VSS, nothing near 176M edges for these graph engines, and no hybrid graph + vector numbers.
- **Decision:** use published numbers only as a sanity check; measure everything that matters ourselves.
- **Revisit:** re-check versions before any rerun (several were released during the study).

### D4. Workloads, ground truth and fixed parameters — 2026-12-16
- **Trigger:** the benchmark had to answer our questions, not generic ones.
- **Evidence:** the pipeline's real operations: claim-to-claim kNN (the similar_to build), threshold search
  (sim ≥ 0.65 topic cutoffs), filtered kNN, the existing graph patterns, and one hybrid query.
- **Decision:** exact kNN ground truth computed on the GPU; recall scored with a 1e-4 tie tolerance (duplicate claim
  texts share a vector); HNSW m=16, ef_construction=128 for every engine; ef swept over 40/100/200; 8 client threads
  for throughput; per-query graph timeout 30 s, global graph queries 600 s. See
  [Methodology](03-Benchmark-Methodology.md).
- **Revisit:** filtered recall deserves its own sweep (follow-up 2).

### D5. Docker memory caps with no swap — 2026-12-16
- **Trigger:** "I like the docker memory limit" (and an earlier RAM and swap blow-up on this machine).
- **Evidence:** with `mem_limit` equal to `memswap_limit`, an engine that does not fit is killed instead of
  thrashing, so out-of-memory becomes a clean, recordable result.
- **Decision:** every container capped (S 12 GB, M 16 GB, 8 CPUs). SurrealDB was rerun at 24 GB after it ran out of
  memory at 16 GB on M (it peaked at 16.73 GiB). Postgres needed a 6 GB `shm_size` for its parallel HNSW build.
- **Revisit:** for embedded engines we later added a second memory measure, the process's own (anonymous) memory,
  because Docker's number includes page cache ([page 8](08-Quantization-Licences-and-Embedded-Engines.md)).

### D6. Working around Apache AGE — 2026-12-16 and 2026-12-17
- **Trigger:** AGE gave wrong or extremely slow answers.
- **Evidence:** undirected Cypher patterns became OR joins (one query ran over 5 minutes, another over 10); splitting
  each into two directed patterns brought them to 3–8 ms and 0.31 s. Properties loaded as strings until we used
  `load_as_agtype`. On L, the first variable-length query in a connection builds an in-memory copy of the whole graph
  (220–239 s); if a timeout cancels that build, later queries on the connection return wrong answers fast (reproduced
  on a small subset: 100% correct to 0%).
- **Decision:** split patterns; build AGE's graph copy once, untimed; reconnect after a timeout only if the copy was
  never built; record a server crash and continue.
- **Revisit:** AGE still ran out of memory on shortest path at L, which is why the final design uses plain tables.

### D7. Add Qdrant — 2026-12-16
- **Trigger:** "before that, please add qdrant to the test" (before the first EC2 launch).
- **Evidence:** at M, Qdrant reached recall 0.997 at 3.1 ms with a 3.39 GB peak, the smallest footprint of the
  server engines.
- **Decision:** a Qdrant adapter with the same suites, and a client-side citation adjacency (int32 CSR arrays) for
  its hybrid query.
- **Revisit:** none; it became the vector store.

### D8. Measure two servers against one — 2026-12-16
- **Trigger:** "use qdrant and falkor/postgres - I want to measure how much resources, fast and easy would be to run
  two servers compared to just using a single one."
- **Evidence:** at M, Qdrant + FalkorDB was ready in 285 s with a 4.15 GB peak, against 1,116 s and 7.35 GB for
  FalkorDB alone; the extra round trip cost about 1.7 ms per hybrid query.
- **Decision:** keep the two-server combos in every tier.
- **Revisit:** at L the combos suffered memory contention on one box (D12), which pushed us towards quantization.

### D9. A small L-shaped test tier before paying — 2026-12-16
- **Trigger:** L changes the data shape (vectors on papers, no claims), so the adapters had new code paths.
- **Evidence:** Lmini (50k vectors, 251,838 papers, 265,090 edges) caught an ArcadeDB schema bug before EC2, and
  later served as the regression test for every AGE fix.
- **Decision:** every L code change passes on Lmini, and S is rerun to check nothing broke on claim data.
- **Revisit:** none; it saved at least one failed paid run.

### D10. A constrained machine instead of a big one — 2026-12-16
- **Trigger:** "the total data is 26Gb and we will need 128Gb of memory? do we have reason to believe that? I would
  rather make the test on a constrained machine I would realistically use."
- **Evidence:** the 128 GiB choice was a default, not a measurement. Scaling M peaks by 10 predicted Qdrant about
  35 GB, FalkorDB about 75 GB, SurrealDB about 170 GB.
- **Decision:** r8g.2xlarge (8 vCPU, 64 GiB, $0.4713/h), container cap 52 GB, 8 CPUs like the local runs; an engine
  that does not fit is a finding. Cost cap about $23 instead of up to about $46.
- **Revisit:** this was the turning point of the study; it led to quantization and, at the end, to 4 GiB containers.

### D11. Fix, verify on Lmini, relaunch — 2026-12-17
- **Trigger:** failures on EC2: the custom Postgres image failed to build (compose needed buildx 0.17 or later);
  AGE's half-built graph copy (D6); the first fix rebuilt that copy after every timeout (220 s each), stalling a run
  for about 2 hours; Postgres then crashed the run when AGE ran out of memory on shortest path.
- **Evidence:** each cause was reproduced on Lmini, including killing the Postgres backend mid-query to imitate the
  out-of-memory kill.
- **Decision:** install buildx in the instance setup; warm-up and crash handling in the harness; relaunch only the
  affected setups. 16 L instances were launched in total for 7 setups, and the run stayed under the cap (about $20).
- **Revisit:** results from runs launched before the fixes are excluded from the report.

### D12. L verdict: Qdrant alone is fastest, graph engines do not fit — 2026-12-17
- **Trigger:** "so far, what are the viable solutions?"
- **Evidence:** Qdrant alone: kNN 7.1 ms at recall 0.9989, hybrid 5.4 ms, 25 GiB peak. Qdrant + FalkorDB: graph
  correct (2-hop 0.36 ms, PageRank 9.1 s) but hybrid 1,111 ms from contention. Postgres alone: 2.7 h index build,
  41 ms kNN, topic-filter recall 0.21, AGE out of memory. FalkorDB alone out of memory; ArcadeDB and SurrealDB did not
  build their vector indexes in time.
- **Decision:** Qdrant is the vector engine; the graph question stays open.
- **Revisit:** see D13–D15.

### D13. Quantize Qdrant (int8) next to FalkorDB — 2026-12-18
- **Trigger:** "add a qdrant int8 quantization run with falkordb."
- **Evidence:** int8 copy in RAM, originals on disk, rescoring ×2: index 994 s (against 2,280 s), kNN 4.0 ms at recall
  0.9987, 656 QPS, hybrid 58 ms at recall 1.0, Qdrant peak 14.6 GiB. We had predicted about 7 GB; the measured peak
  was twice that (it includes page cache we did not separate then). Wide queries got slower: top-100 282 ms,
  threshold search 460 ms, because rescoring reads originals from disk.
- **Decision:** quantization fixes contention; keep it in mind for memory.
- **Revisit:** D23–D24 measured lower-bit variants with own memory separated from page cache.

### D14. Not testing Neo4j; licences become a filter — 2026-12-18
- **Trigger:** "I am wondering if neo4j would serve the use case better than qdrant int8 + falkordb ... can we
  quantize them before loading them?" then "I am hesitant to test neo4j due to the strict license."
- **Evidence:** Neo4j's vector index already quantizes internally with rescoring (the same design as the Qdrant int8
  run), so pre-quantizing would only lose the rescoring copy. FalkorDB cannot quantize at all (float32 only), and its
  licence is SSPLv1 with an AGPLv3 option, stricter than Neo4j Community's GPLv3. Each Neo4j L run would have cost up
  to about $3 and pushed spend past the approved cap.
- **Decision:** do not test Neo4j; prefer MIT and Apache 2.0 engines.
- **Revisit:** only if a single-server Cypher engine becomes a hard requirement.

### D15. A graph database is not required yet — 2026-12-18
- **Trigger:** "once I find clusters of similar claims, I can create special connections between them ... do you
  think we could handle that without a graph db?" and "given that these queries will be behind an LLM, if a graph
  query takes a couple of seconds, it won't make any difference."
- **Evidence:** the reasoned edges come from LLM passes, so they add millions of edges at most (estimate) to a 176M-edge
  graph. Clusters can be nodes linked to members. 1–2 hop traversals are SQL joins; algorithms run as batch jobs.
- **Decision:** model edges as tables (type, properties, provenance); keep any graph engine, if ever added, as a
  rebuildable read-only copy.
- **Revisit:** if open-ended multi-hop questions across edge types become routine or interactive (follow-up 7).

### D16. Add embedded engines (DuckDB, LanceDB, LadybugDB) on M — 2026-12-18
- **Trigger:** "yes, add duckdb, lancedb and ladybugdb and run on M."
- **Evidence:** at M (16 GB cap, 8 CPUs): DuckDB exact search recall 1.0 at 175 ms and every graph answer correct
  (PageRank 0.37 s, WCC 0.88 s); LanceDB IVF_HNSW_SQ recall 0.993 at 3.2 ms, hybrid 8.9 ms; LadybugDB graph fast and
  correct but kNN 216 ms, one global query failed (buffer pool full) and its algorithm extension would not load on
  macOS or Linux. LadybugDB first ran out of memory at 16 GB until we loaded vectors in 100k-row slices.
- **Decision:** DuckDB is the graph-analytics engine candidate; LanceDB the file-based vector candidate.
- **Revisit:** LadybugDB when it matures.

### D17. Understand the file-based architecture before spending — 2026-12-21
- **Trigger:** "what kind of architecture would I have if I go with duckdb - lancedb? ... how much time does it take
  to run the first query?" and "what is it that uses memory?"
- **Evidence (free, local):** a fresh process answered its first LanceDB kNN in about 200 ms cold; DuckDB exact search
  over parquet took 2.4 s every time; LanceDB exact scan 0.3–0.4 s; the first indexed LanceDB query loaded the 773 MB
  index into process memory.
- **Decision:** test the file design properly, on S3.
- **Revisit:** –

### D18. The S3 spike — 2026-12-21
- **Trigger:** "I saw the AWS 1B vectors on LanceDB and S3, go ahead with the S3 test ... I want to be able to start
  small, but with high scalability."
- **Evidence (M, 2 CPU / 4 GB processes):** LanceDB HNSW_SQ straight from S3: first query 3.0 s (downloads the 729 MB
  index), then p50 165 ms with recall 0.992; from local gp3: 6.6 ms. DuckDB graph file on S3: p50 13.5 ms, the same as
  local. Hybrid 206 ms on S3 against 20 ms on gp3. S3 keeps no cache across restarts.
- **Decision:** S3 as the source of truth, not the live query path; long-lived small containers that pull the files.
- **Revisit:** a Lambda test was offered and not run.

### D19. Three options; recommend option A — 2026-12-21
- **Trigger:** "given these results, what are our viable solutions and the tradeoffs?"
- **Evidence:** A = DuckDB + LanceDB files pulled into containers; B = Lambda over S3; C = a Qdrant server plus a graph
  engine. A was MIT/Apache only, cheap when idle, and scaled by replicas; FalkorDB's licence (re-checked that day:
  SSPLv1 / AGPLv3) weighed against C as it stood.
- **Decision:** recommend A, and test it at L first.
- **Revisit:** reversed in D22 once the write path was on the table.

### D20. Option A at L — 2026-12-21
- **Trigger:** "let's launch option A at L on a small EC2, keep the test data in S3."
- **Evidence (r7gd.2xlarge, NVMe, 2 CPUs):** LanceDB IVF_HNSW_SQ (7.65 GB index) needs a 16 GB container (8.7 ms,
  recall 0.994); at 8 GB it thrashes (1,135 ms) and at 4 GB it is killed. IVF-PQ (0.49 GB index) runs in 4 GB:
  28 ms at recall 0.994 with 3.5 MB of disk reads per query. A replica pulled 35.4 GB from S3 in 202 s.
- **Decision:** the file design can serve L in 4 GB; this became "the bar to beat".
- **Revisit:** –

### D21. Writes arrive all day, and must be searchable at once — 2026-12-21
- **Trigger:** "the updates would come from a user driven parsing of papers ... not necessarily batch only" and "after
  the service embeds a claim, it would most likely search for similar ones, so controlling when it becomes queryable
  seems tricky."
- **Evidence:** three write designs: W1 one writer plus a "today" layer, W2 DuckLake, W3 a server database. With
  files, read-your-writes needs the search and the write in the same process, and near-duplicates written at the same
  moment by different writers miss each other.
- **Decision (interim):** a single serial ingest worker: embed → search (base + fresh + this batch) → decide links →
  one commit.
- **Revisit:** immediately, in D22.

### D22. Back to a Qdrant server, with Postgres plain tables — 2026-12-21
- **Trigger:** "do you think the extra complexity pays back vs running small qdrant nodes? the writer path would be
  very simple if we use qdrant. I am worried about what could go wrong with the queue and the ingest worker."
- **Evidence:** a failure-mode table. Idempotent upserts, redelivery, dead letters and concurrent near-duplicates
  come with any queue. Only the file design adds a two-step S3 publish, replica sync, nightly compaction and
  slow-down as unindexed rows pile up. Qdrant's `wait=true` upsert is visible to the next search and accepts several
  writers. Plain SQL edge tables had not been measured (AGE had).
- **Decision:** Qdrant for vectors, Postgres plain tables as the system of record for claims and edges, nightly
  parquet export for DuckDB. Measure it at L before committing.
- **Revisit:** if traffic becomes rare and spiky enough that scale-to-zero on S3 matters more than write simplicity.

### D23. Which quantization, and how to contain Postgres — 2026-12-21
- **Trigger:** "are there any other qdrant quantizations we should test that would lower the memory usage? if we go
  with postgres, how can we control the memory usage/spike?"
- **Evidence (docs, via Context7):** Qdrant 1.20 offers TurboQuant 8/4/2/1.5/1-bit, binary 1/1.5/2-bit with an 8- or
  4-bit query encoding, int8 and product quantization; at L the in-RAM copy would be 7.0 GB (8-bit), 3.5 GB (4-bit),
  1.7 GB (2-bit). Postgres memory is shared_buffers plus per-operation `work_mem` per active query, which a pooler and
  timeouts can bound.
- **Decision:** test TurboQuant 4-bit and 2-bit, binary 2-bit with an 8-bit query, and int8, each in 8 GiB and 4 GiB
  caps with 2 CPUs and a cold cache, on Qdrant 1.20.4 (the version benchmarked so far, for comparability); plain
  Postgres with the memory settings above; plus an ingest loop.
- **Revisit:** the on-disk HNSW variant was proposed but not run.

### D24. The quantization choice — 2026-12-21
- **Trigger:** the qptest results.
- **Evidence:** TurboQuant 2-bit at 4 GiB: 4.9 ms, recall 0.998, 2.53 GiB own memory, 313 QPS. Binary 2-bit + 8-bit
  query at 4 GiB: 5.2 ms, recall 0.999, 2.48 GiB, 282 QPS, slightly lower filtered recall. TurboQuant 4-bit and int8:
  killed at 4 GiB. Postgres plain tables: 4.6 ms 2-hop, 2.09 GiB peak.
- **Decision:** TurboQuant 2-bit (or binary 2-bit with an 8-bit query) in about 4 GiB; Postgres in about 4 GiB.
- **Revisit:** filtered recall (0.90–0.94 on narrow filters for every variant) and the ingest rerun on 2-bit.

### D25. Final stack, run on Kubernetes with scale-to-zero — 2026-12-21
- **Trigger:** "qdrant + postgres and duckdb for the graph analysis sounds great. I run this for workflows and some
  UI, so I could even get qdrant to scale to zero easily (if running in k8s, I would just save the volume)."
- **Evidence:** measured cold start at L (ready 5.3 s, first query 57 ms; Postgres first query 34 ms).
- **Decision:** the architecture at the top of this page; saved with `bd remember` as `db-stack-decision`.
- **Revisit:** cold start on network storage (follow-up 1).

### D26. Keep the evidence, then publish — 2026-12-21
- **Trigger:** "I think we have enough. I want to publish this benchmark ... first commit what we have."
- **Evidence:** about 75 GB of test data on S3 (about $1.70/month) and the code, results and logs locally.
- **Decision:** commit the benchmark (code, results, logs; bulk data stays local), keep the S3 data for now, and write
  this wiki.
- **Revisit:** delete the S3 data once reproduction instructions no longer depend on it.

## Sources

- Results: `data/bench/qptest.jsonl`, `data/bench/ltest.jsonl`, `data/bench/s3test.jsonl`, `data/bench/results.jsonl`,
  `data/bench/{S,M,Lmini,L}/manifest.json`.
- Code: `bench/qptest.py`, `bench/aws/qptest.sh`, `bench/ltest.py`, `bench/aws/ltest.sh`, `bench/s3test.py`,
  `bench/engines/*.py`, `bench/aws/config.sh`, `bench/RESEARCH.md`.
- Transcript extracts: p1-data-plan-research, p2-harness-S-M-sizing, p3-L-on-ec2, p4-int8-graphdb-columnar-M,
  p5-columnar-architecture-s3test, p6-options-ltest-writepath-qptest, p7-decision-publish; saved findings
  (`bd remember` keys `db-bench*` and `db-stack-decision`).
