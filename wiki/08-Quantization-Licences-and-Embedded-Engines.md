# 08 · Quantization, licences and embedded engines

This page covers about a day and a half of work (2026-12-18 to 2026-12-19). It starts right after the full-size
L run on EC2 ([L tier on EC2](07-L-Tier-on-EC2.md)). That run had left one clear winner and one near miss:

- **Qdrant alone** was best: 7 ms kNN, 5.4 ms hybrid, 25 GiB peak memory. The citation lookups lived in the
  application as plain arrays.
- **Qdrant + FalkorDB** had an excellent graph side, but its hybrid query took 1.1 s. Both servers were fighting
  over one 64 GiB machine's memory.

From there the questions moved quickly. Could quantization fix the contention? Would Neo4j do better? Did
licences rule some engines out? Did we need a graph database at all? Could a columnar, file-based engine do the
job? Each question led to a measurement or a documented answer, and the page follows them in order.

Terms used on this page:

- **Quantization** stores a compressed copy of each vector. **Scalar int8** maps each float32 coordinate to one
  signed byte, so the vectors are 4× smaller. **Binary** keeps one bit per dimension.
- **Rescoring (oversampling)**: search the compressed copies, keep N × k candidates, then re-rank those
  candidates with the full float32 vectors to recover accuracy.
- **recall@10**: the share of the true 10 nearest neighbours (from an exact scan) that the engine returns.
- **p50 / p95 / p99**: median, 95th and 99th percentile latency per query.
- **Hybrid query** (our version): "the 10 nearest claims or papers with similarity ≥ 0.65 whose paper neither
  cites nor is cited by the query's paper". It needs both the vectors and the citation graph.
- **OOM**: out of memory. Every container ran with `mem_limit = memswap_limit`, so there was no swap and hitting
  the cap killed the process.
- **Embedded engine**: a library that runs inside the application process (DuckDB, LanceDB, LadybugDB), as
  opposed to a database server.

---

## 1. Qdrant int8 + FalkorDB at L

### The question

The last L summary listed follow-ups, and the first one was to run Qdrant with int8 quantization next to FalkorDB.
We expected it to shrink Qdrant's vectors from about 28 GB to about 7 GB, which would ease the memory contention
or let Qdrant fit on a 32 GB machine. That 7 GB figure was **an estimate, not tested**. The user replied:

> "add a qdrant int8 quantization run with falkordb"

### Setup

Before writing the code we checked Qdrant's current documentation through Context7. Qdrant 1.19+ replaced the old
`on_disk` / `always_ram` flags with **memory tiers**:

- `pinned`: always in RAM.
- `cached`: kept in RAM while there is room.
- `cold`: memory-mapped from disk and read on demand.

The docs also note that `pinned` is rejected for the dense originals.

| Item | Value |
|---|---|
| Tier | L: 6,814,752 OpenAlex paper vectors (1024-d, cosine); graph 25,941,724 paper nodes and 175,988,034 `cites` edges |
| Machine | EC2 r8g.2xlarge (Graviton, 8 vCPU, 64 GiB RAM), one instance, self-terminating; same setup as the other L runs |
| Containers | Qdrant and FalkorDB in separate containers, each capped at 52g, 8 CPUs, no swap |
| Qdrant | 1.20.4, `qdrant-client` 1.20.1. Originals `memory=cold`; int8 scalar quantization, `quantile=0.99`, `memory=pinned`; HNSW M=16, ef_construction=128 |
| Search | `QuantizationSearchParams(ignore=False, rescore=True, oversampling=2.0)`: walk HNSW on the int8 copies, take 2 × k candidates, rescore with the float32 originals |
| FalkorDB | 6.4.0 (module 60400), graph only, loaded and queried exactly as in the float32 combo |
| Hybrid | Two round trips, as in every combo: FalkorDB returns the paper's own id plus its cited and citing papers, then Qdrant runs one query by point id with `must_not paper ∈ set` |

Code changes:

- A new adapter, `bench/engines/qdrant_int8.py`, subclasses the Qdrant engine.
- `bench/engines/qdrant.py` gained two overridable hooks, `_create_collection(dim)` and `_search_params()`.
  Plain Qdrant behaves exactly as before.
- Everything else is inherited: the payload indexes, filters, range search and the hybrid exclusion.

**Smoke test first.** We ran the setup locally on Lmini (50k vectors) with a 12g cap. It gave recall 0.9999 at
ef=100, every graph answer correct and hybrid recall 1.0. Those test rows were then removed from the results file,
and the L run was launched on 2026-12-18 at 15:33 UTC.

### Results

All rows are on L, r8g.2xlarge, 52g per container, 8 vCPU. The two float32 columns come from the earlier L runs on
the same machine type.

| Measure | **Qdrant int8 + FalkorDB** | Qdrant + FalkorDB (float32) | Qdrant alone (float32) |
|---|---|---|---|
| Vector load | 204.6 s | 206.0 s | 248.9 s |
| HNSW index build | **993.6 s** (16.6 min) | 2,160.8 s | 2,279.9 s |
| Graph load (FalkorDB) | 2,408.5 s | 2,366.7 s | – |
| Load + index, all data | 3,607 s (60 min) | 4,734 s (79 min) | 2,529 s (42 min) |
| kNN k=10, ef=40: recall / p50 | 0.9956 / 45.7 ms ¹ | 0.9942 / 120.1 ms ¹ | 0.9947 / 116.8 ms ¹ |
| kNN k=10, ef=100: recall / p50 / p99 | 0.9987 / **3.98 ms** / 12.3 ms | 0.9985 / 6.86 ms / 34.4 ms | 0.9989 / 7.10 ms / 37.1 ms |
| kNN k=10, ef=200: recall / p50 | 0.9993 / 4.10 ms | 0.999 / 7.90 ms | 0.9993 / 8.00 ms |
| QPS, 1 client, ef=100 | 221.5 | 102.3 | 101.7 |
| QPS, 8 client threads | **656** | 307.1 | 289.6 |
| kNN k=100, ef=200: recall / p50 | 0.9991 / **282 ms** | 0.999 / 8.4 ms | 0.9992 / 8.5 ms |
| Filter "recent" (14.4%) | 0.9924 / 4.16 ms | 0.9433 / 2.90 ms | 0.9928 / 3.50 ms |
| Filter "topic" (0.98%) | 0.9371 / 4.44 ms | 0.944 / 4.03 ms | 0.9449 / 4.25 ms |
| Filter "topic_recent" (0.18%) | 0.9561 / 2.55 ms | 0.9612 / 2.54 ms | 0.9571 / 2.67 ms |
| Range, similarity ≥ 0.80 (cap 2,048): recall / p50 / p99 | 1.0 / **460 ms** / 1,956 ms | 1.0 / 30.9 ms / 48.4 ms | 1.0 / 32.5 ms / 49.5 ms |
| 2-hop citations: correct / p50 | 1.0 / 0.40 ms | 1.0 / 0.36 ms | – |
| Shortest path (≤ 6 hops): correct / p50 | 1.0 / 2.66 ms | 1.0 / 2.66 ms | – |
| PageRank (20 iterations) | 9.2 s, top-100 overlap 1.0 | 9.1 s, top-100 overlap 1.0 | – |
| WCC (weakly connected components) | 42.1 s, correct (5,561,207 components) | 40.6 s, correct | – |
| **Hybrid: recall / p50 / p99** | **1.0 / 58.0 ms / 93.5 ms** | 0.9994 / 1,111 ms / 4,170 ms | 0.9994 / 5.4 ms / 8.7 ms |
| Hybrid split, p50: graph / Qdrant | 0.48 ms / **57.5 ms** | 0.49 ms / 1,110 ms | (one query, client-side citations) |

¹ The ef=40 row is the first query batch after the index build. On the float32 runs we had already identified it
as a cold-cache warm-up artifact, because ef=100 is faster than ef=40. The int8 run shows the same pattern; we
assume the same cause.

Memory and disk (peaks sampled from `docker stats`, which includes page cache):

| | Qdrant int8 + FalkorDB | Qdrant + FalkorDB (float32) | Qdrant alone |
|---|---|---|---|
| Qdrant peak | **14.56 GiB** | 25.30 GiB | 25.14 GiB |
| FalkorDB peak | 16.67 GiB | 16.67 GiB | – |
| Peak, both servers together | **30.23 GiB** | 35.27 GiB | 25.14 GiB |
| Qdrant storage on disk | 36.04 GiB | 29.51 GiB | 29.51 GiB |
| Storage, both (Qdrant volume + FalkorDB `used_memory`) | 44.12 GiB | 37.59 GiB | – |

The run took about 1.4 h of instance time. At $0.4713/h that is roughly $0.70, which brought the whole benchmark
to about $21 at that point.

### What changed compared with float32

- **The contention went away.** Qdrant's part of the hybrid query fell from 1,110 ms to 57.5 ms. The graph part
  stayed at about 0.5 ms. The float32 slowdown had been a memory and page-cache problem on a shared 64 GiB box,
  not a problem with the two-server design.
- **Ordinary searches held up.** Recall at k=10 matched float32 (0.9987 vs 0.9985 at ef=100). Latency dropped
  from 6.9 ms to 4.0 ms, and 8-thread throughput doubled (656 vs 307 QPS). The index built in less than half
  the time (17 min vs 36 min).
- **Wide queries got slower.** Every candidate is rescored against a float32 original, and the originals are now
  cold, on disk. A top-100 query rescores 200 vectors and took 282 ms instead of about 8 ms. A range query at
  ≥ 0.80 can rescore thousands and took 460 ms (p99 1.96 s) instead of about 31 ms.
- **Peak memory fell less than predicted.** We had estimated about 7 GB for Qdrant; it peaked at 14.56 GiB.
  That peak probably includes page cache the kernel could reclaim, but we did not measure that split on this run.
  A later spike measured it properly ([page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).
- **Disk grew.** Qdrant now stores the int8 copies as well as the originals, 36.0 GiB instead of 29.5 GiB.
- The hybrid at 58 ms is still about 10× slower than Qdrant alone (5.4 ms). Our working explanation is the same
  rescoring cost: the excluded-papers query also rescores against cold originals. This is a **conjecture**; we
  did not profile it.

### Recommendation at that point

- If we only needed vector search plus "similar papers I don't cite", Qdrant alone was still the simplest and
  fastest option.
- If we wanted real graph queries too (multi-hop traversals, shortest paths, PageRank), Qdrant int8 + FalkorDB on
  one 64 GiB machine was now a solid setup.
- We would keep full precision if wide similarity-threshold queries mattered.
- A 32 GB machine would be tight; we had not tested one at this point.

---

## 2. The Neo4j question, FalkorDB quantization, and licences

### "Would Neo4j serve better? Can we quantize before loading?"

> "let's talk about adding other engines, now i am wondering if neo4j would serve the use case better than qdran
> int8 + falkirdb. i am thinking that we will phase the same issue if neo4j don't accept the quatized vectors, can
> we quantize them before loading them?"

We read the current Neo4j documentation (versions 2026.06 to 2026.08) through Context7. Our Docker Compose file
already listed the `neo4j:2026.11.0-community` image with the Graph Data Science plugin. The short answer: **no need
to pre-quantize, because Neo4j's vector index quantizes internally.** What the docs said at the time:

- The vector index has a `vector.quantization.type` setting: `'none'`, `'scalar'` (int8) or `'binary'`.
  - It was introduced in 2026.06 and replaces the deprecated boolean `vector.quantization.enabled`.
  - The default is `'binary'`; before 2026.08 it was `'scalar'`.
- The index keeps a quantized copy for the search and the full-precision vector on disk.
  - Neo4j's own example puts 1M 768-dim vectors at 784 MB with scalar and 112 MB with binary quantization.
  - From 2026.07 it can rescore the top candidates against the full vectors, searching 1.5× the requested results
    for scalar and 3× for binary.
- That is the same design as our Qdrant int8 run: compact vectors in RAM, full vectors on disk, a few candidates
  rescored. So the memory problem of float32 Qdrant + FalkorDB did not have to happen in Neo4j.
- The HNSW settings are `vector.hnsw.m` (default 16, range 1–512) and `vector.hnsw.ef_construction` (default 100,
  range 1–3200).

**Pre-quantizing is possible but a poor idea.**

- Neo4j can store a `VECTOR` property with `INTEGER8` coordinates. We could scale each unit vector by 127, round,
  and load that.
- We could not confirm from the docs that the vector index accepts INTEGER8 vectors. Settling that would need a
  local test.
- Even if it did, there would be no full-precision copy left to rescore against. We guessed recall would drop from
  about 0.999 to somewhere in 0.97–0.99. That was **a guess, never measured**. The only way to win it back would
  be to rescore in the application against the parquet or DuckDB copy.
- Letting the index quantize gives rescoring for free.

**Neo4j-specific risks that only a run would answer:**

1. **Memory has three parts.** The JVM heap and Neo4j's page cache (for the graph) are separate from the OS cache
   that the Lucene-based vector index relies on. All three must fit under the cap. If Neo4j's own cache is too
   large, the vector index starves: the same contention problem in another form.
2. **Index build time at 6.8M vectors is unknown.** Neo4j's example index had 313–327 Lucene segments for 1M
   vectors, and a search visits every segment. ArcadeDB and SurrealDB had both failed at exactly this step on L.
3. **Vectors take twice the disk.** Each vector is stored once as a node property and again in the index.
4. **Graph loading should be fast.** `neo4j-admin import` bulk-loads offline, and 26M nodes with 176M edges is
   ordinary for it.
5. **PageRank and WCC need the GDS plugin.** Our initial research (`bench/RESEARCH.md`) recorded that GDS
   Community is capped at 4 threads.
6. **Hybrid becomes one query on one server.** It would MATCH the citation neighbours, then run `SEARCH VECTOR`
   with a `WHERE` clause. That clause filters only on properties stored in the index, so excluding about 50 papers
   would probably become a post-filter that needs a larger result limit.

The proposal was a Neo4j adapter run free on S and M locally, then one L run with `scalar` quantization and 1.5×
rescoring. That is the like-for-like comparison with Qdrant int8's 2×. Each L run would cost up to about $3, which
would have taken the total past the approved ~$23. We suggested leaving out **Memgraph**: like FalkorDB it keeps
everything in RAM, and FalkorDB alone had run out of memory at L.

### "Did we try quantization with FalkorDB?"

> "did we try quantization with falkordb? i am hesitant to test neo4j due to the strict license, but not sure how
> much of a difference is with falkordb + qdrant"

**No, and FalkorDB can't do it.** From FalkorDB's documentation:

- The vector index stores float32 only (`vecf32`). Its only options are `dimension` (1–4096), `similarityFunction`
  (cosine or euclidean), `M` (default 16), `efConstruction` (default 200) and `efRuntime` (default 10).
- The docs give the memory formula as `vectors × dimensions × 4 bytes + ~20% HNSW overhead`, or about 3 GB for 1M
  768-dim vectors.

Pre-quantizing doesn't help either: int8 values would be converted back to float32 and take the same 4 bytes per
dimension. That is why FalkorDB alone ran out of memory at L. The full vectors sit in RAM on top of the roughly
17 GiB graph.

The one real lever is **fewer dimensions**. We believed Qwen3-Embedding is trained so that a prefix of its
dimensions (512 or 256) can be used on its own, but **we did not check this**. At 512 dimensions FalkorDB alone
might fit in 64 GiB (an estimate). The cost would be a weaker embedding everywhere, not just a lossy index, so it
would need checking against the full 1,024-dimension results first.

**How much better would Neo4j be than Qdrant int8 + FalkorDB? Probably not much.**

- The combo already had 4 ms kNN, a 58 ms hybrid, correct graph answers and a 30 GiB peak.
- Neo4j uses the same quantize-and-rescore design, so it would probably share the slow wide queries (280–460 ms for
  top-100 and range).
- What it would add is one server and one round trip instead of two: an operational convenience, not a performance
  gain.
- The risks (index build at 6.8M vectors, memory tuning) could only be learned by spending a run.

Given the licence concern, we recommended skipping Neo4j, and the conversation moved on without it. The Neo4j and
Memgraph services stay defined in `bench/docker/compose.yml`, but no adapter was written and neither was ever run.

### Licences

Licensing matters to us: we avoided GPL, SSPL and BSL where possible. The licence facts gathered across the two
answers (from vendor docs, GitHub and `bench/RESEARCH.md`):

| Engine | Licence | Note |
|---|---|---|
| Qdrant | Apache 2.0 | Fully permissive. |
| Neo4j Community | GPLv3 | Copyleft. Stricter commercial terms apply to Enterprise. |
| FalkorDB | SSPLv1 | GPL-like, and also covers offering the database as a service: the source of the complete service must be released. Its docs mention an AGPLv3 option for newer versions, so check the LICENSE of the exact version. |
| Memgraph | BSL 1.1 | Source-available, not open source. No sign of a move to Apache 2.0. |
| SurrealDB | BSL 1.1 | Source-available. |
| ArcadeDB | Apache 2.0 | The vendor states the licence will not change. |
| Apache AGE (Postgres) | Apache 2.0 | Postgres itself: PostgreSQL licence. |
| LadybugDB | MIT | Community fork of Kùzu (the Kùzu repository was archived in October 2025 after Apple acquired Kùzu Inc.). |
| DuckDB (and DuckPGQ) | MIT | |
| LanceDB | Apache 2.0 | |
| JanusGraph, NebulaGraph | Apache 2.0 | Distributed systems, far more than this scale needs. |

Running Neo4j or FalkorDB internally for our own pipeline is generally fine under these licences. Offering the
system as a hosted service is where SSPL reaches further than GPL. This was general background, not legal advice.
If licence is the deciding factor, **Qdrant alone is the cleanest choice**, and it was also the fastest at L.

---

## 3. "Do we need a graph database at all?"

The user explained why a graph database had been on the list in the first place:

> "the graph db would help me to, once i find clusters of similar claims/nodes, then i can create special
> connections between them (after applying reasoning to them). i am anticipating this wouls create a way more
> complicated grpah than what we have right now. do you think we could handle that wihtout a graph db? what other
> graphdbs are there with a better licence?"

**The answer: probably yes, at least for a while.** The reasoning:

- **The graph gets richer, not much bigger.** Reasoned connections come from LLM passes, so the budget for those
  passes limits how many there can be. Even a very large pass would add a few million edges, and the citation
  graph already has 176M. What grows is variety: more node and edge types, and properties on each edge such as
  confidence, rationale, and the model and prompt version that produced it.
- **A columnar store handles that shape well.**
  - *Store:* a `nodes` table and an `edges` table with type, properties and provenance columns. That is the same
    versioning the project already applies to claim extraction.
  - *Clusters:* make each cluster its own node, linked to its members, rather than connecting every pair of
    members. This keeps the edge count down and gives the reasoned links something to attach to.
  - *Graph algorithms* (community detection, PageRank, components): export the edges and run them as a batch job in
    a graph library such as igraph.
  - *Simple traversals* (1–2 hops, "what supports X"): SQL joins or recursive queries in DuckDB.

**When a graph database starts paying off:**

- Open-ended path questions become routine, such as "claims that contradict something that supports X, within 3
  hops, through any edge type".
- People want to explore the graph interactively.
- New edges are written and traversed continuously, not in batches.

Even then, the advice was to keep DuckDB and parquet as the source of truth and load the graph database from it as
a read-only copy that can be rebuilt. That keeps both the engine choice and the licence choice reversible.

Graph engines with better licences, and how they had fared so far:

| Engine | Licence | Fit, as of this point |
|---|---|---|
| LadybugDB | MIT | Embedded like DuckDB, with Cypher plus vector and full-text indexes. The best fit for the workflow on paper, but young, and not benchmarked yet. |
| ArcadeDB | Apache 2.0 | Server with Cypher. On M its graph answers were correct (2-hop 1.0 ms, shortest path 1.9 ms), but its PageRank matched only 33% of the true top 100. At L its vector index didn't build in time. It was never tested as a graph-only store next to Qdrant. |
| Apache AGE | Apache 2.0 | Fine on M (shortest path 335 ms); ran out of memory on shortest path at L. Only worth it if Postgres is already in place. |
| DuckPGQ | MIT | DuckDB's graph extension. The project's existing graph prototype pins DuckDB 1.5.6 for it, and it handles only some query patterns. |
| JanusGraph, NebulaGraph | Apache 2.0 | Distributed; oversized for this data. |
| Neo4j Community | GPLv3 | Copyleft. |
| FalkorDB | SSPL (AGPL option on newer versions) | Copyleft. |
| Memgraph, SurrealDB | BSL 1.1 | Source-available. |

The suggested next step was a free local test of a synthetic "reasoned layer" on M: cluster nodes plus a few
typed, confidence-weighted edge types, queried in DuckDB alone, LadybugDB, and ArcadeDB as a graph-only store. The
user's next message changed direction before that test was set up, and it was never run.

---

## 4. The columnar idea

The user then reframed the requirement:

> "i like the duckdb approach of storing the data in parquet. given that these queries will be behind an LLM, if a
> graph query takes a couple of seconds, it won't make any difference to the user. We ran similarity search also
> with duckdb? do the vector search and the graph data need to be first loaded to memory? how these columnar db
> work? is it the same as ladybugdb?"

This was a turning point in the study. The graph queries are consumed by LLM-driven workflows, so the latency
budget for them is seconds, not milliseconds. That opens the door to engines that are slower per query but need no
server, no RAM-resident index, and no second copy of the data.

**Had we run similarity search with DuckDB?** Not in the benchmark yet. The project's own code already did it:
`topic.py` and `nodes.py` compute `array_cosine_similarity` over vectors stored in parquet.

### How a columnar engine like DuckDB works

- Each column is stored separately and compressed, in chunks of rows (**row groups**). Each chunk records the min
  and max of its values (**zone maps**).
- A query reads only the columns it uses and skips any chunk whose min/max rules out a match.
- Data streams through a bounded memory pool. Memory holds the query's working set (hash tables for joins, sort
  buffers), not the whole dataset, and spills to disk when that runs out.
- So **nothing has to be loaded into memory first**: DuckDB can query parquet files where they sit.

### Vector search in DuckDB, three ways

1. **Exact scan** (what the project did already). Each query reads every vector, so recall is 1.0 by construction.
   - On M (679k claims, about 2.8 GB of vectors) it is well under a second.
   - On L (6.8M papers, 28 GB) we estimated 5–15 s per query on 8 cores. That was **an estimate**; DuckDB vector
     search on L was never measured in this study.
   - An int8 copy (about 7 GB at L) or fewer dimensions would shrink the scan.
   - Batching several queries into one scan spreads the cost; `topic.py` already does this.
2. **The `vss` extension (HNSW).** The DuckDB docs say the whole index must fit in RAM. It is allocated outside
   DuckDB's `memory_limit`, and persisting it to disk is still experimental
   (`hnsw_enable_experimental_persistence`). At L that is the same memory problem as before.
3. **DuckIR**, a newer community extension. Its index works from disk ("out-of-core") and supports any filter
   DuckDB can evaluate, but it was alpha at the time. It was not tested.

### Graph queries in DuckDB

- The edges are just a table (`src`, `dst`, type, properties). Sorted by `src`, the zone maps make 1–2-hop lookups
  fast, and a 2-hop query is two joins.
- Variable-length and shortest paths use recursive SQL, or a breadth-first search (BFS) driven from the client with
  one SQL lookup per level.
- PageRank and community detection run as a batch job (SQL iterations or igraph), with the results written back to
  parquet.

### How LadybugDB differs

LadybugDB looks similar from the outside: it is embedded, stores data by column on disk, and caches pages in a
bounded buffer pool, so the data doesn't have to fit in memory. The differences:

- **Relationships are stored as adjacency lists** (CSR, forward and backward), built at load time. Following an
  edge is a direct lookup instead of a join, which makes multi-hop paths cheaper.
- **Its HNSW vector index lives on disk.** It has two layers: the lower layer holds every vector and is paged
  through the buffer pool. The docs call it "native disk-based". In principle this avoids the index-must-fit-in-RAM
  problem; at this point it was untested.
- **It has its own storage format.** Parquet is copied in (`COPY ... FROM (LOAD FROM 'file.parquet' ...)`), so it
  is a second copy to rebuild, not a query over the files in place.

### LanceDB

LanceDB (Apache 2.0) is the vector counterpart: an embedded library that stores columnar Lance files on disk and
has disk-based vector indexes. It is the option if vector speed matters more than an exact scan allows.

Proposal at this point:

- On M-sized data (the claims as they are today), DuckDB alone probably covers everything: an exact vector scan,
  joins and recursive SQL for the graph, and batch jobs for the algorithms.
- At L size, vector search is the open question: an int8 copy that is scanned, or a disk-based index (LanceDB, or
  LadybugDB if fast multi-hop traversal is also wanted).
- We offered to add all three engines to the benchmark and run them on M locally, at no cost.

> "yes, add duckdb, lancedb and ladybugdb and run on M"

---

## 5. The M run: DuckDB, DuckDB int8, LanceDB and LadybugDB

### Setup

**Tier M:**

- 678,938 claim vectors (Qwen3-Embedding-0.6B, 1024-d, cosine), about 2.5 GB of parquet.
- A graph of 2,613,164 nodes and 12,521,432 edges.
  - Node labels: claim, paper, work, entity.
  - Edge types: `similar_to` 5.36M, `refs` 4.3M, `cites` 1.08M, `mentions` 0.87M, `has_claim` 0.68M,
    `produced_by` 0.13M, `responds_to` 0.09M.
- Filters: `finding` 49.1%, `gap` 4.0%, `gap_2024` 1.4% of claims.

Details are on [Data inventory and tiers](02-Data-Inventory-and-Tiers.md).

**Machine:** the same laptop as the earlier S and M runs (Apple Silicon, arm64), running Docker. The container was
capped at **16g, 8 CPUs, no swap**, the same cap as the M runs of the server engines on
[page 05](05-Results-S-and-M.md).

**A new harness mode for embedded engines.** A server engine runs in its own container while the benchmark
client runs outside the cap. An embedded engine runs inside the client process, so that arrangement would leave
it uncapped. `bench/run.py` gained an embedded mode:

1. On the host, `run.py <engine> M --mem 16g` starts a `bench-embedded` container from
   `ghcr.io/astral-sh/uv:python3.13-trixie-slim`. The repo is mounted at `/work`, and there are volumes for the
   virtualenv, the uv cache and engine data (`/scratch`).
2. It runs `uv sync` for the `bench` dependency group (untimed), then `docker exec`s the same script with
   `--inside`. The whole benchmark, engine and harness together, runs under the 16g cap.
3. The host samples `docker stats` for the container's peak. That figure includes page cache: parquet read in,
   engine files written, and the memory-mapped vectors the harness uses for ground truth.
4. Inside the container, a `CgroupAnon` thread samples cgroup v2 `memory.stat` `anon` every 0.5 s. That is the
   process's own allocations, without page cache, and is reported as **"own memory"**. We added it after the first
   pass because the `docker stats` peaks looked inflated.

**Caveat:** for embedded engines both memory numbers include the benchmark harness itself (ground truth and query
vectors), which the server engines on page 05 do not carry. The vector data alone is about 2.8 GB.

Helpers added to `bench/common.py`:

- `scratch()`: the engine data directory.
- `mem_budget(fraction)`: a fraction of the cap, used to size buffer pools.
- `bench_cpus()` and `dir_bytes()`.
- `Deadline`: a timer thread that calls the engine's `interrupt()`, because DuckDB has no statement timeout.

**Versions:** DuckDB 2.0.0, LanceDB 0.42.1, LadybugDB 0.23.1 (PyPI package `ladybug`). `ladybug` and `lancedb` were
added to the `bench` dependency group. `bench/RESEARCH.md` lists DuckDB 2.0.1 as the latest release; the lock file
resolved 2.0.0.

**How each adapter answers the shared workloads** (the same questions and ground truth as every other engine; see
[Methodology](03-Benchmark-Methodology.md)):

| | DuckDB (`duckdb.py`) | DuckDB int8 (`duckdb_int8.py`) | LanceDB (`lancedb.py`) | LadybugDB (`ladybugdb.py`) |
|---|---|---|---|---|
| Storage | One DuckDB file. `memory_limit` 60% of the cap, 8 threads | Same file, plus a `v8 TINYINT[1024]` column | Lance table written from the vectors in 50k-row batches | One `.lbdb` database. Buffer pool 40% of the cap (6.4 GiB at 16g) |
| kNN, filtered kNN, range | Exact full scan ranked by `array_inner_product` (unit vectors, so inner product = cosine). No index, nothing to sweep | Scan the int8 column (scale = 127 / 99.9th percentile of \|coordinate\| from a 20k sample), keep 4 × k candidates, rescore in float32 | IVF_HNSW_SQ index (HNSW per IVF partition over int8 scalar-quantized vectors), cosine, m=16, ef_construction=128, one partition per 250k rows (3 at M), all partitions probed, `refine_factor=2` against float32. Scalar indexes on id, kind, year, paper. Prefiltered `where`, native `distance_range` | Disk-based HNSW from the `vector` extension: `mu=16`, `ml=32`, `efc=128`, cosine, `efs` swept. Filters through a projected graph per filter (`PROJECT_GRAPH` with a node predicate). Range = kNN(2,048) plus a distance cut |
| Graph | One table per node label and edge type, sorted by `src`, plus both-direction copies for undirected types. k-hop, expand, `answered`, `independent` as SQL; shortest path as a bidirectional BFS from Python, one SQL lookup per level; PageRank as 20 SQL iterations; WCC as min-label propagation with pointer jumping | Same as DuckDB | None | Node and rel tables COPY'd from parquet, stored as CSR adjacency. Cypher `[:cites*1..2]`, `* SHORTEST 1..6`, `NOT EXISTS` subqueries. PageRank and WCC through the `algo` extension |
| Hybrid | One exact SQL statement excluding own, cited and citing papers | Two-stage int8 query with the same exclusion | Citation links held in the client as CSR arrays (as Qdrant alone), then one prefiltered query with `paper NOT IN (...)` | One Cypher query for the excluded papers, then a vector query with k=200 filtered in Cypher |

DuckPGQ was not used. The project's experience was that its parser hook doesn't run on DuckDB 2.0, which is why
the existing graph prototype pins 1.5.6. `RESEARCH.md` recorded a possible workaround for 2.0.1 that we did not
test. All DuckDB graph work here is plain SQL.

**Exploration before the adapters.** A quick script on M timed an exact top-10 in DuckDB:

- About 0.22–0.27 s per query from a native table.
- 0.18 s for a single query on an int8 copy.

That was enough to justify full adapters.

**Smoke tests on S** (56k claims, run directly on macOS outside the container; rows not kept in `results.jsonl`):

| S tier | kNN ef=100 recall / p50 | Graph answers | Hybrid recall / p50 |
|---|---|---|---|
| DuckDB | 1.0 / 56 ms | all correct, including PageRank and WCC | 1.0 / 93 ms |
| DuckDB int8 | 1.0 / 60 ms | all correct | 1.0 / 145 ms |
| LanceDB | 0.9966 / 1.8 ms (2,430 QPS at 8 threads) | no graph | 0.9976 / 3.8 ms |
| LadybugDB | 0.9954 / 2.9 ms | 2-hop, path, expand, `answered`, `independent` correct; PageRank and WCC: `algo` extension failed to load on macOS | 0.9988 / 8.7 ms |

### Results on M

All runs: M tier, laptop Docker, one `bench-embedded` container capped at 16g with 8 CPUs, no swap. The tables
show the second (final) pass from 2026-12-18, which added the own-memory measurement. For LadybugDB, the vector
query rows come from its full run of 2026-12-18/19. Its load, graph and hybrid rows come from a
`--only load,graph,hybrid` rerun right after (see Problems below).

**kNN, k=10:**

| Engine | ef | recall@10 | p50 ms | p99 ms | QPS, 1 client | Load s | Index s |
|---|---|---|---|---|---|---|---|
| DuckDB | exact | **1.0** | 175.2 | 185.7 | 5.7 | 6.66 | 0 |
| DuckDB int8 | int8, 4× rescore | **1.0** | 128.5 | 134.5 | 7.8 | 33.31 | 0 |
| LanceDB | 40 | 0.9856 | 2.86 | 4.02 | 345.7 | 1.26 | 51.99 |
| LanceDB | 100 | 0.9931 | 3.17 | 3.80 | 313.7 | 1.26 | 51.99 |
| LanceDB | 200 | 0.9961 | 3.69 | 4.35 | 270.4 | 1.26 | 51.99 |
| LadybugDB | 40 | 0.9856 | 110.2 | 165.1 | 9.0 | 46.19 ² | 162.1 ² |
| LadybugDB | 100 | 0.9928 | 216.3 | 312.3 | 4.7 | | |
| LadybugDB | 200 | 0.9957 | 359.4 | 524.4 | 2.8 | | |

² Load and index times from the rerun. The full run measured 45.98 s and 164.98 s.

**Vector extras (recall / p50):**

| Engine | k=100 recall / p50 | QPS, 8 threads | `finding` (49.1%) | `gap` (4.0%) | `gap_2024` (1.4%) | Range ≥ 0.80 |
|---|---|---|---|---|---|---|
| DuckDB | 1.0 / 170.5 ms | 8.0 | 1.0 / 93.6 ms | 1.0 / 13.4 ms | 1.0 / 9.9 ms | 1.0 / 264.7 ms |
| DuckDB int8 | 1.0 / 158.7 ms | 8.6 | 1.0 / 68.1 ms | 1.0 / 10.4 ms | 1.0 / 6.9 ms | 1.0 / 285.1 ms |
| LanceDB | 0.9867 / 9.2 ms | **992.2** | 0.9953 / 7.9 ms | 1.0 / 7.3 ms | 1.0 / 8.7 ms | 1.0 / 190.0 ms |
| LadybugDB | 0.9804 / 363.0 ms | 12.2 | 0.9845 / 362.5 ms | 0.9528 / 285.9 ms | 0.9031 / 181.7 ms | 1.0 / 2,235 ms |

**Graph (correct / p50) and hybrid:**

| Engine | Graph load s | 2-hop | Shortest path | 3-hop expand | `answered` (global) | `independent` (global) | PageRank | WCC | Hybrid recall / p50 / p99 |
|---|---|---|---|---|---|---|---|---|---|
| DuckDB | 0.63 | 1.0 / 1.62 ms | 1.0 / 6.15 ms | 1.0 / 1.99 ms | 0.017 s ✓ | 0.575 s ✓ | 0.373 s (top-100 overlap 1.0) | 0.876 s ✓ | 0.999 / 135.9 ms / 142.1 ms |
| DuckDB int8 | 0.64 | 1.0 / 1.79 ms | 1.0 / 6.36 ms | 1.0 / 2.01 ms | 0.016 s ✓ | 0.540 s ✓ | 0.373 s (1.0) | 0.873 s ✓ | 0.9995 / 309.1 ms / 379.9 ms |
| LanceDB | – (no graph model) | – | – | – | – | – | – | – | 0.9948 / 8.88 ms / 13.1 ms ³ |
| LadybugDB | 2.59 | 1.0 / 1.17 ms | 1.0 / **0.90 ms** | 1.0 / **0.52 ms** | 0.045 s ✓ | **failed** (buffer pool full) | **unsupported** (`algo` won't load) | **unsupported** | 0.9984 / 367.3 ms / 509.6 ms |

³ LanceDB has no graph. As with Qdrant alone, the harness keeps the citation links in its own memory and passes
the papers to exclude as a prefilter.

DuckDB's global answers matched the reference exactly: `answered` = 152,010 pairs, `independent` = 307,452 pairs,
WCC = 10,843 components.

**Memory, disk and time to ready:**

| Engine | Load + index (all data) | Peak, `docker stats` (incl. page cache) | Own memory (cgroup `anon`) | Disk |
|---|---|---|---|---|
| DuckDB | **7.3 s** | 9.93 GiB | **7.43 GiB** | 4.79 GiB |
| DuckDB int8 | 34.0 s | 11.49 GiB | 9.82 GiB | 5.91 GiB |
| LanceDB | 53.3 s | 14.01 GiB | 11.40 GiB | **3.36 GiB** |
| LadybugDB | 210.9 s | 9.34 GiB ⁴ | 8.62 GiB ⁴ | 2.78 GiB vectors, 3.05 GiB with graph |

⁴ From the load, graph and hybrid rerun. The full run, which included the vector queries, peaked at 10.01 GiB
(`docker stats`) before it stopped at `independent`.

For comparison, the server engines on M under the same 16g cap ([page 05](05-Results-S-and-M.md)):

| Engine | kNN ef=100 recall / p50 | Filters (recall) | Range ≥ 0.80 p50 | 2-hop / path / expand p50 | Hybrid recall / p50 | Peak | Disk | Load + index |
|---|---|---|---|---|---|---|---|---|
| Qdrant | 0.9966 / 3.11 ms | 0.97–1.0 at 1.8–3.1 ms | 18.6 ms | – | 0.9937 / 3.2 ms | 3.39 GiB | 3.11 GiB | 188 s |
| FalkorDB | 0.9897 / 1.83 ms | 0.73–0.85 | 12.9 ms | 0.34 / 0.58 / 0.37 ms | 0.9974 / 2.2 ms | 7.35 GiB | 6.94 GiB | 1,116 s (with graph) |

A first pass of the four embedded engines (20:25–21:14 UTC) gave numbers within a few percent of these, for
example DuckDB kNN 182.6 ms and LanceDB ef=100 0.9943 / 3.22 ms. LadybugDB was killed in that pass. We reran
everything with the own-memory sampler, so the tables above come from the second pass.

### Problems and fixes

Small adapter problems, all caught in the S smoke tests:

- **DuckDB casting.** `array_inner_product(FLOAT[], FLOAT[1024])` has no matching function. Parquet has no
  fixed-size list type, so `vec` comes back as `FLOAT[]` and must be cast to `FLOAT[1024]`.
- **DuckDB 2.0 deprecated the `x -> ...` lambda arrow.** We switched to the `lambda x: ...` syntax.
- **LanceDB: "ef must be >= k".** The range query asks for 2,048 results with refine. Fixed with
  `ef = max(ef, k × refine)`.
- **LanceDB logged a deprecation warning on every query.** Silenced with `LANCE_LOG=error`.
- **LadybugDB hybrid: "Cannot evaluate expression with type PROPERTY".** Fixed by restructuring
  `RETURN c.emb, list_concat(collect(x.gid), [p.gid])` as
  `WITH c, p, collect(x.gid) AS xs RETURN c.emb, list_concat(xs, [p.gid])`.

**Peak-memory rows went missing from the report.** The host wrote `peak_memory` with a local-time `at`
timestamp, while the container writes UTC. The report keeps only each engine's latest run, ordered by `at`, so it
silently dropped those rows. The fix writes UTC on the host, and the rows already written were shifted by +8 h.

**LadybugDB ran out of memory on M.** This took several rounds to diagnose:

| Attempt | Buffer pool | Vector load | `cache_embeddings` | Outcome |
|---|---|---|---|---|
| 1. First pass, 16g container | 60% of cap | one COPY of all vectors (32.9 s) | true | Killed during the index build (exit 137); peak 15.99 GiB |
| 2. Rerun, 16g | 40% (6.4 GiB) | one COPY (31.8 s) | true | Killed again (exit 137); peak 15.97 GiB |
| 3. Diagnostic on macOS, no container | 6.4 GiB | one COPY (32.4 s) | true | Finished: index 172 s, peak RSS 7.57 GiB. So the build *can* fit |
| 4. Diagnostic in 16g container, sampling cgroup memory | 6.4 GiB | one COPY (32.8 s) | true | **After the load, own memory was already 11.5 GiB.** During the build it climbed to 15.92 GiB, pinned at the cap, and the process died |
| 5. 16g, smaller pool | 3 GiB | one COPY | true | The COPY itself failed: "buffer pool is full and no memory could be freed" |
| 6. 16g, sliced load | 4 GiB | 100k-row slices | false | Stable at 5.3 GiB own memory but CPU-bound at ~2 of 8 cores; stopped after more than 50 min |
| 7. 16g, sliced load | 3 GiB | 100k-row slices (46.4 s) | true | Index build failed: buffer pool full |
| 8. Measurement in a 28g container | 6.4 GiB | 100k-row slices (45.7 s) | true | **Finished:** index 166.7 s, own memory peak 7.84 GiB, about 13.0 GiB including file cache |

The cause: **a single bulk COPY of all 679k vectors left about 11 GiB allocated when the index build started.**
Index build plus that leftover exceeded 16g.

The fix in the adapter:

- Load the vectors in 100k-row slices (`COPY ... WHERE id >= a AND id <= b`).
- Keep the buffer pool at 40% of the cap.
- Keep `cache_embeddings := true`. Without it the build was roughly 20× slower.

With that fix, the full 16g run loaded in 46 s, built the index in 165 s, and ran under the cap. It used about
6 GiB and one CPU core during queries.

**LadybugDB's vector queries were slow on M.**

- kNN at ef=100 took 216 ms, about 70× its S result (2.9 ms) and about 70× LanceDB on M (3.2 ms).
- A range query asks for up to 2,048 results, at 2.2 s p50 each, so the range step alone ran for about 40 minutes.
- Our reading: the disk-based HNSW reads vectors through the buffer pool on every hop. This is a **conjecture**;
  we did not profile it.

**LadybugDB's `independent` query failed and took the run down.**

- `independent` is the global query that joins `similar_to` (sim ≥ 0.8) with `cites` and shared `refs`.
- It raised "Buffer manager exception: Unable to allocate memory! The buffer pool is full", and the uncaught error
  ended the run (exit code 1) before the hybrid step.
- Two harness changes followed:
  - A global graph step that raises a runtime error is now recorded as `failed` and the run continues.
  - A `load` suite (`--only load,graph,hybrid`) loads and indexes the vectors without re-running the vector
    queries. The report keeps the earlier vector rows across such a partial rerun.
- The rerun completed graph and hybrid. `independent` failed the same way again, with the 6.4 GiB pool.

**LadybugDB's `algo` extension (PageRank, WCC) would not load, on macOS or on Linux.**

- On macOS the extension looked for `libnetworkit.dylib` in the build machine's paths.
- In the Linux arm64 container it failed with `libnetworkit.so: cannot open shared object file`.
- LadybugDB's extension server returns 404 for `libnetworkit.so` under both v0.23.0 and v0.23.1, while the
  `algo` extension itself downloads fine.
- We tried borrowing `libnetworkit.so` from the PyPI `networkit` 11.2 manylinux wheel. That exposed two more missing
  libraries, `libarrow.so.2600` (found in pyarrow) and `libgomp`. With both added it still failed with
  `undefined symbol: _ZTVN9NetworKit25ParallelCoreDecompositionE`, an ABI mismatch between the published
  networkit and the one the extension was built against.
- We stopped there and recorded PageRank and WCC as unsupported for LadybugDB 0.23.

### What the M run told us

- **DuckDB alone handled the whole M workload, exactly.**
  - Every vector answer had recall 1.0, and every graph answer was correct, including the global queries,
    PageRank (top-100 overlap 1.0) and WCC.
  - The heaviest per-query step was a full vector scan at about 0.2 s. The slowest whole-graph query took 0.9 s.
  - It was ready 7 s after reading the parquet: no server, no index build.
  - Behind an LLM, 0.1–0.3 s per query doesn't matter.
  - The catch is that an exact scan grows with the number of vectors. At L's 6.8M vectors we estimated roughly
    1.5–2 s per kNN query. That is **an estimate**, still inside the "couple of seconds" budget, but never
    measured.
- **DuckDB int8 was not worth it at M.** kNN got 27% faster (128 vs 175 ms), but hybrid got slower (309 vs 136 ms),
  and it used more memory (9.8 vs 7.4 GiB own) and more disk. At M the vectors already sit in memory, so the scan
  is limited by CPU, not by reading data. We had expected int8 to matter at L, where reading 28 GB per query would
  be the bottleneck; that was never tested.
- **LanceDB is the strong vector half.**
  - Recall 0.993 at 3.2 ms and 992 QPS, close to Qdrant (0.997, 3.1 ms).
  - Filters at 0.995–1.0 recall in about 8 ms, and an index built in 52 s.
  - An embedded library over columnar files on disk.
  - It has no graph, so DuckDB for the graph plus LanceDB for vectors would be an all-file setup with no servers.
    That pairing had not been benchmarked yet.
- **LadybugDB was not ready, at version 0.23.1.**
  - Its graph traversals were the fastest here (path 0.9 ms, expand 0.5 ms), close to FalkorDB.
  - Its disk HNSW cost 200 ms or more per query at M.
  - One global query exhausted its buffer pool.
  - Its graph-algorithms extension cannot be installed.
  - It also needed the sliced-load workaround to fit under 16g.
- **Licences line up with the results.** The two engines that came out well are MIT (DuckDB) and Apache 2.0
  (LanceDB), and so is Qdrant.

Beads tasks for the extra adapters were closed with these notes:

- FAISS was skipped, because DuckDB exact plus LanceDB covered the embedded baselines.
- Neo4j and Memgraph were skipped for licence reasons (GPLv3 and BSL).
- DuckPGQ was not used on DuckDB 2.0.

Nothing ran on EC2 in this phase, so total spend stayed at about $21–22.

The next question came straight from these results: "what kind of architecture would i have if i go with duckdb -
lancedb? what does it mean we won't have a server?" That is the subject of
[Serverless files architecture and the S3 spike](09-Serverless-Files-Architecture-and-S3-Spike.md).

---

## Sources

Repository paths:

- `bench/engines/qdrant_int8.py`, `bench/engines/qdrant.py` (the `_create_collection` / `_search_params` hooks),
  `bench/engines/combo.py`, `bench/engines/falkordb.py`
- `bench/engines/duckdb.py`, `bench/engines/duckdb_int8.py`, `bench/engines/lancedb.py`, `bench/engines/ladybugdb.py`
- `bench/run.py` (`run_embedded`, `run_suites`, `CgroupAnon`, `load_suite`, failed-step recording),
  `bench/common.py` (`ContainerStats`, `scratch`, `mem_budget`, `Deadline`), `bench/report.py` (`latest`,
  `status`, own-memory column)
- `bench/docker/compose.yml` (the `embedded` service; the `neo4j` and `memgraph` services, defined but never run)
- `bench/RESEARCH.md` (versions, licences, GDS thread cap, Kùzu archival)
- `data/bench/results.jsonl`:
  - Engine `qdrant_int8+falkordb`, tier L, 2026-12-18.
  - Engines `qdrant` and `qdrant+falkordb`, tier L.
  - Engines `duckdb`, `duckdb_int8`, `lancedb`, `ladybugdb`, tier M, 2026-12-18/19, including the `exit_code` 137
    and 1 `peak_memory` rows.
- `data/bench/M/manifest.json`

Transcript phase files:

- phase 4: compaction summary; int8 run; the Neo4j, FalkorDB, licence and graph-database
  answers; the columnar explanation; adapters; first and second M passes; the LadybugDB memory investigation.
- phase 5: compaction summary; LadybugDB final run, rerun and `algo` extension
  debugging; the final M comparison.
- `memories.md`: `db-bench-l-int8`, `db-bench-m-embedded`, `db-bench-l-results`.
