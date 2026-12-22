# 04 · Engines and harness

This page covers every engine we tested, the exact versions and images, how each adapter loads data and asks
its questions, and every engine quirk or bug that changed a result. It also describes the harness that runs them
(`bench/run.py` and friends) and how we measured the user's "two servers vs one" question.

Results are in [05 · Results S and M](05-Results-S-and-M.md) and [07 · L tier on EC2](07-L-Tier-on-EC2.md). The
workloads and scoring rules are defined in [03 · Benchmark methodology](03-Benchmark-Methodology.md).

A few terms used throughout:

- **HNSW** (Hierarchical Navigable Small World): the graph-based approximate nearest-neighbour index that most
  engines here use. `M` is the number of links per node, `ef_construction` is the search width while building, and
  `ef` (or `ef_search`) is the search width at query time. A larger `ef` gives higher recall and slower queries.
- **Prefilter vs post-filter**: a prefilter applies a metadata condition (for example `kind = 'gap'`) during the
  vector search. A post-filter searches first and drops non-matching results afterwards. That can leave fewer than
  k results, or the wrong ones, when the filter is selective.
- **Hybrid query**: our vector + graph query. It returns the 10 nearest claims (cosine ≥ 0.65, from a candidate pool
  of 200) whose papers neither cite nor are cited by the query claim's paper. On L it is the 10 nearest papers that
  neither cite nor are cited by the query paper.
- **OOM**: out of memory. Containers have no swap, so hitting the memory cap kills the process.

## The engines at a glance

| Setup | Version tested | Image / package | Licence | Role | Tiers run |
|---|---|---|---|---|---|
| Postgres + pgvector + Apache AGE | Postgres 18.7, pgvector 1.0.0, AGE 1.8.0 | custom `bench/postgres:pg18-vector1.0.0-age1.8.0` (573 MB), built `FROM pgvector/pgvector:1.0.0-pg18-trixie` plus AGE from tag `PG18/v1.8.0-rc0` | PostgreSQL licence (Postgres, pgvector), Apache-2.0 (AGE) | one server for vectors, graph and hybrid | S, M, Lmini, L |
| FalkorDB | 6.4.0 (module 60400) | `falkordb/falkordb:6.4.0` | SSPL-1.0 or AGPL-3.0 (dual) | one server for everything | S, M, Lmini, L (OOM) |
| ArcadeDB | 26.12.1 | `arcadedata/arcadedb:26.12.1` | Apache-2.0 | one server for everything | S, M, Lmini, L (index not built in 2 h) |
| SurrealDB | 4.1.0 | `surrealdb/surrealdb:v4.1.0` (SurrealKV storage) | BSL 1.1 | one server for everything | S, M (16 GiB OOM, 24 GiB ok), Lmini, L (6 h cap) |
| Qdrant | 1.20.4 | `qdrant/qdrant:v1.20.4`, `qdrant-client` 1.20.1 | Apache-2.0 | vectors only; hybrid with citation links held in the client | S, M, Lmini, L |
| Qdrant + FalkorDB | as above | both images | Apache-2.0 + SSPL/AGPL | two servers: vectors in Qdrant, graph in FalkorDB | S, M, Lmini, L |
| Qdrant + Postgres | as above | both images | Apache-2.0 + PostgreSQL/Apache-2.0 | two servers: vectors in Qdrant, graph in Postgres/AGE | S, M, Lmini, L |
| Qdrant int8 (+ FalkorDB) | Qdrant 1.20.4 | `engines/qdrant_int8.py` | Apache-2.0 | int8 scalar-quantized copy in RAM, originals on disk | L only |
| DuckDB (exact; and an int8 variant) | 2.0.0 (as recorded in results) | `duckdb` wheel, embedded | MIT | everything as SQL scans, no index | M |
| LanceDB | 0.42.1 | `lancedb` wheel, embedded | Apache-2.0 | vectors only (IVF_HNSW_SQ) | M (and L in a later spike) |
| LadybugDB (Kùzu fork) | 0.23.1 | `ladybug` wheel, embedded | MIT | vectors, graph and hybrid in one embedded database | M |

Neo4j Community (`neo4j:2026.11.0-community` with GDS) and Memgraph (`memgraph/memgraph-mage:3.15.0`) have
services in `bench/docker/compose.yml`, but we never ran them. We skipped them for licence reasons: Neo4j Community
is GPLv3 and Memgraph is BSL 1.1. The embedded engines (DuckDB, LanceDB, LadybugDB) and the quantized variants are
covered in depth in [08 · Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md)
and [12 · Qdrant quantization and Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).

Python clients (bench dependency group, `uv.lock`): psycopg 3.3.10 with pgvector 0.5.1, falkordb 1.8.2 (on
redis 8.2.1), httpx 0.28.1 for ArcadeDB's HTTP API, surrealdb 3.0.0, qdrant-client 1.20.1, pyarrow 26.0.1,
polars 2.1.0, numpy 2.5.4.

### How the list came about

- The user's first brief named the single-server candidates: "I think postgres and falkirdb could handle both, the
  vectors and the graph so running the benchmark for similarity search & graph on them too would be interesting.
  There is also ArcadeDB, and SurrealDB".
- Three research subagents checked current releases, Docker tags, PyPI and vendor docs on 2026-12-16 and wrote
  `bench/RESEARCH.md`. They found no published vector numbers for FalkorDB, ArcadeDB or SurrealDB, and nobody
  publishing combined vector + graph numbers. Our runs had to be our own baseline.
- After the S and M runs of the four single servers, the user asked: "before that, please add qdrant to the test".
- Then: "right, for the vector + graph test, use qdrant and falkor/postgres - i want to measure how much
  resources, fast and easy would be to run two servers compared to just using a single one". That produced the two
  combined setups (see [Two servers vs one](#two-servers-vs-one-how-we-measured-it)).
- The embedded engines, quantization variants and the later spikes came out of the L results and the licence
  discussion (pages [08](08-Quantization-Licences-and-Embedded-Engines.md) to
  [12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

## The harness

### Files

| File | What it does |
|---|---|
| `bench/run.py` | Runs one setup on one tier: fresh container, load, index, query, score. Writes one JSON line per measured step. |
| `bench/common.py` | Shared code: `Tier` (dataset loader), tie-tolerant recall, latency stats, sequential and concurrent query loops, `ContainerStats` (memory sampler), `volume_bytes` (disk use), `record()` (appends to `data/bench/results.jsonl`), `Timeout`. |
| `bench/engines/*.py` | One adapter per engine, all with the same methods: `load_vectors`, `build_vector_index`, `set_ef`, `knn`, `knn_filter`, `range`, `load_graph`, `build_graph_indexes`, `khop2`, `path`, `expand`, `answered`, `independent`, `pagerank`, `wcc`, `hybrid`. An adapter raises `NotImplementedError` for anything the engine cannot do, and the runner records it as "unsupported". |
| `bench/engines/combo.py` | Two servers presented as one adapter: vector methods go to Qdrant, graph methods to the graph engine. |
| `bench/docker/compose.yml` | One Compose profile per engine, with identical memory and CPU caps. |
| `bench/docker/postgres/Dockerfile` | The custom Postgres + pgvector + AGE image (no maintained image ships both extensions). |
| `bench/queue.sh` | Runs several setups one after another on one tier, each under a wall-clock cap, one log per setup in `data/bench/logs/`. |
| `bench/report.py` | Turns `results.jsonl` into markdown tables, keeping only the latest run of each setup. |
| `bench/aws/*.sh` | The EC2 version of the same run (see [06](06-Sizing-L-Constrained-Machines.md) and [07](07-L-Tier-on-EC2.md)). |

### One run, step by step

`uv run --group bench python bench/run.py <engine> <tier> [--only vector,graph,hybrid] [--mem 16g] [--cpus 8] [--keep]`

1. **Clean start.** `docker compose --profile <engine> down -v`, then `docker volume rm -f docker_<engine>`, so
   every run starts with an empty data volume. The extra `volume rm` exists because Compose skips volumes it did
   not create (see [harness bugs](#harness-bugs-we-hit)).
2. **Start.** `docker compose up -d` with `MEM` and `CPUS` in the environment, then `wait_ready()` polls until the
   engine accepts connections.
3. **Start sampling memory.** `ContainerStats` runs `docker stats --no-stream` once a second in a background thread
   for every container of the setup and keeps the peak.
4. **Vector suite.** Load all vectors (timed: `vector_load`), build the index (timed: `vector_index`), then:
   - kNN with k=10 at ef 40, 100 and 200. Each runs 50 untimed warm-up queries, then 1,000 timed queries one at a
     time. It records recall@10, p50/p95/p99 latency and single-client QPS (1,000 divided by the summed latency).
   - kNN with k=100 at the largest ef.
   - Throughput: 3,000 queries (the 1,000 queries three times) over 8 client threads at ef=100. Each thread opens
     its own connection once.
   - Filtered kNN for each of the tier's three filters, at ef=100.
   - Range search: every vector with cosine ≥ 0.80, capped at 2,048 results, scored for precision and recall
     against the exact id sets.
   - Storage after the vector load (`vector_storage`).
5. **Graph suite.** Load the graph (timed), build graph indexes (timed). For Postgres, warm AGE's graph cache
   (`graph_warm`, added later, see the AGE notes). Then:
   - Per-item queries with a 30 s timeout each: 2-hop citations from 200 seed papers, shortest undirected citation
     path (at most 6 hops) for 200 pairs, and on S/M the 3-hop expansion from 200 claims. Each answer is checked
     against the exact reference in `gt_graph.json`.
   - Whole-graph queries with a 600 s timeout: `answered`, `independent` (S/M only), PageRank (scored as overlap
     with the reference top 100) and weakly connected components (WCC, scored as the exact component count).
   - Storage after the graph load (`graph_storage`).
6. **Hybrid suite.** 200 hybrid queries at ef=100, scored by set recall against `gt_hybrid.parquet`.
7. **Always, even after a crash:** record `peak_memory` (with per-container peaks for two-server setups), close
   connections and `down -v` (unless `--keep`).

Every line in `results.jsonl` carries `engine`, `version` (asked from the running server), `tier`, `mem_limit`,
`cpus`, `workload`, `step`, the step's numbers, a timestamp and the host. That made it possible to tell runs apart
afterwards: for example, the SurrealDB M run at 16 GiB and the rerun at 24 GiB.

### Fixed parameters (every engine, where the engine exposes them)

| Parameter | Value |
|---|---|
| HNSW build | M=16, ef_construction=128, cosine |
| Query ef | 40, 100, 200 (k=10); 200 for k=100; 100 for filters, concurrency and hybrid |
| Client threads for throughput | 8 |
| Range search | cosine ≥ 0.80, cap 2,048 |
| Graph timeouts | 30 s per item; 600 s for whole-graph queries |
| Hybrid | min similarity 0.65, candidate pool 200, k=10 |
| Recall | tie-tolerant: a returned id counts if its true cosine is at least the k-th exact cosine minus 1e-4 (duplicate claim texts share a vector) |

Where an engine names things differently, the adapter maps them. ArcadeDB's JVector index calls `M`
`maxConnections` and `ef_construction` `beamWidth`. FalkorDB fixes `efRuntime` when the index is created.

### Docker memory and CPU caps

Every service in `compose.yml` shares one limits block:

```yaml
x-limits: &limits
  mem_limit: ${MEM:-12g}
  memswap_limit: ${MEM:-12g}   # no swap: hitting the cap is an OOM, not a slowdown
  cpus: ${CPUS:-8}
```

Setting `memswap_limit` equal to `mem_limit` means the container cannot swap, so an engine that does not fit fails
cleanly instead of slowing to a crawl. The user liked this from the start ("I like the docker memory limit").

| Tier | Where | Cap per container | CPUs | Notes |
|---|---|---|---|---|
| S | laptop, Docker VM with 31 GiB and 14 CPUs (arm64) | 12 GiB | 8 | |
| M | same | 16 GiB | 8 | SurrealDB OOMed at 16 GiB and was rerun at 24 GiB. We checked first that the other containers in the VM used almost nothing. |
| Lmini | same | 12 GiB | 8 | The first chain was queued at 8 GiB, then restarted at 12 GiB because ArcadeDB's fixed 7 GiB heap plus overhead would not fit in 8. Postgres and the pairs were rerun at 8 GiB on 2026-12-17 to test the AGE fix. |
| L | EC2 r8g.2xlarge (8 vCPU, 64 GiB) | 52 GiB | 8 | See [06](06-Sizing-L-Constrained-Machines.md). |

Engine memory settings inside the cap (environment knobs in `compose.yml` and `bench/aws/config.sh`):

| Engine | S / M | L (EC2) |
|---|---|---|
| Postgres | `shared_buffers=3GB`, `maintenance_work_mem=4GB`, `shm_size=6g`, `max_parallel_maintenance_workers=7`, `max_parallel_workers=8`, `work_mem=64MB`, `effective_cache_size=8GB`, `max_wal_size=8GB`, `synchronous_commit=off`, `jit=off` | `shared_buffers=12GB`, `maintenance_work_mem=30GB`, `shm_size=32g` |
| ArcadeDB | heap `-Xms/-Xmx` 7g on S, 10g on M (`ARCADE_HEAP=10g` for the M queue) | 24g |
| FalkorDB | Redis `--maxmemory-policy noeviction --save '' --appendonly no --proto-max-bulk-len 1gb`; FalkorDB `THREAD_COUNT 8 TIMEOUT_MAX 0 TIMEOUT_DEFAULT 0` | same |
| SurrealDB | `start ... surrealkv:/data/bench.db`, SurrealKV storage on the data volume (no memory setting) | same |
| Qdrant | defaults | same |

For the server engines the Python runner runs on the host, outside the cap, and talks to the container through
Docker's published ports. Latencies therefore include the client and the Docker port forwarding. The embedded
engines have no server, so `run.py` starts a capped `ghcr.io/astral-sh/uv:python3.13-trixie-slim` container and
re-runs itself inside it (`--inside`). Their peak memory then includes the runner. We also record their anonymous
memory from cgroup v2 `memory.stat` (`peak_anon`), which leaves out the page cache that `docker stats` counts.
Page [08](08-Quantization-Licences-and-Embedded-Engines.md) explains why that mattered.

### How resources are measured

| Measure | How | Caveat |
|---|---|---|
| Peak memory | `docker stats` MemUsage, sampled once a second for the whole run; for two servers, the peak of the summed usage plus each container's own peak | A spike shorter than a second can be missed. Our harness notes treat `docker stats` as including page cache, which is why the embedded runs also record cgroup `anon`. |
| Storage | Postgres: `pg_database_size('bench')`. FalkorDB: Redis `used_memory` (FalkorDB runs with persistence off, so this is the in-memory dataset size, not disk). ArcadeDB, SurrealDB, Qdrant: `du -sb` of the data volume, read by a throwaway container because the engine images have no `du`. | `graph_storage` is taken after the graph load, so for single servers it is the total (vectors + graph). |
| Load and index time | Wall clock around `load_vectors`, `build_vector_index`, `load_graph`, `build_graph_indexes` | Qdrant's and ArcadeDB's index timers wait until the index is really usable (see their notes). |
| Ready time ("load + index, all data") | Sum of the four timings above | Used for the one-vs-two comparison. |

### Queueing and reporting

`bench/queue.sh <TIER> <MEM> engine...` runs setups one at a time, each under `timeout ${CAP:-3h}` (we used 1 h for
S, 4 h for M and 30 min for Lmini). If a run fails it tears down that setup's containers and volumes. Running one
setup at a time kept engines from competing for the laptop. Chains of these queues ran in the background for
hours while we wrote the next adapter.

`bench/report.py [tier]` prints markdown tables: kNN, vector extras (filters with their selectivity read from the
tier's manifest, range, peak memory, storage), graph and hybrid, and a "One server vs two" table. It keeps only the
latest run of each (engine, tier): a new `vector_load` row starts a new run. It labels a run "out of memory after
<step>" when a container's peak reached 97% of its cap, "time limit after <step>" when it stopped otherwise, and
"finished" when the hybrid step ran. Because it keeps only the latest run, the Lmini rows it prints today are the
2026-12-17 reruns at 8 GiB for Postgres and the two pairs. Page [05](05-Results-S-and-M.md) quotes the original
12 GiB runs where that matters.

## Two servers vs one: how we measured it

The user asked to "measure how much resources, fast and easy would be to run two servers compared to just using a
single one". `bench/engines/combo.py` makes a pair look like a single adapter:

- **Vectors:** Qdrant holds them, so the pair's vector numbers are Qdrant's.
- **Graph:** FalkorDB or Postgres/AGE holds the whole graph, claims included, but no vectors. Its memory and load
  time cover only the graph.
- **Hybrid query, two round trips:**
  1. The graph server returns the claim's own paper plus every paper it cites or is cited by
     (`citation_neighbourhood`, about 6 lines in each graph adapter).
  2. Qdrant searches from the claim's stored vector (query by point id) with `score_threshold=0.65` and
     `must_not paper ∈ {that set}`.

  A single server answers the same question with one query.
- **Concurrency:** only the vector side is cloned per client thread.

What we recorded for each axis:

| Axis | Measured | Judged |
|---|---|---|
| Resources | Peak of the two containers' summed memory (one `docker stats` call samples both, so the peak of the sum can be lower than the sum of the peaks), each container's own peak, and storage summed over both. | – |
| Speed | Ready time for all data; hybrid recall, p50 and p99. From 2026-12-17 the runner also records the median time spent in each round trip (`graph_p50_ms`, `vector_p50_ms`). | – |
| Ease | Number of servers and round trips per query. | About 50 lines of glue (`combo.py`, now 70 with the split timing and AGE hooks), plus the citation lookup per graph adapter. Loading means writing the same claim ids into two systems and keeping them in sync. Two services to run, back up and tune instead of one. |

Two things to keep in mind when reading the comparison:

- **Each container keeps its own cap.** On the laptop that was harmless. On the 64 GiB EC2 box each container was
  capped at 52 GiB, so a pair could in principle ask for 104 GiB. At L, Qdrant + FalkorDB's hybrid slowed to about
  1.1 s, and the split timing showed the time was in Qdrant, not in the graph lookup. We put this down to memory
  contention on the shared box (a hypothesis, see [07](07-L-Tier-on-EC2.md)).
- **Qdrant alone also runs the hybrid**, but its citation lookup happens in the Python client. The client builds
  compressed sparse row (CSR) arrays of the cites edges in both directions (int32, about 1.5 GB on L) and then runs
  one Qdrant query. That is how you would really use a vector-only store for this question, but it is not a join
  inside a database, and building the adjacency is not included in any timing. `README.md` says so too.

## Engine by engine

### Postgres 18 + pgvector 1.0 + Apache AGE 1.8

**Image.** No maintained image has both extensions, so `bench/docker/postgres/Dockerfile` builds AGE from the
`PG18/v1.8.0-rc0` tag on top of `pgvector/pgvector:1.0.0-pg18-trixie` (573 MB). The server reports
`pg18.7 ... vector1.0.0 age1.8.0`. On EC2 the image is built on the instance, which needed a newer buildx (see
[07](07-L-Tier-on-EC2.md)).

**Vectors.** Table `claim_vec(id bigint primary key, kind text, year int, paper bigint, emb vector(1024))`, loaded
with binary `COPY` via pgvector's `register_vector`, then a btree on `(kind, year)` and `VACUUM ANALYZE`. Index:
`hnsw (emb vector_cosine_ops) WITH (m = 16, ef_construction = 128)`; `hnsw.ef_search` is set per session.
Filtered kNN is a plain `WHERE ... ORDER BY emb <=> q LIMIT k`; pgvector 1.0 has iterative index scans on by
default (per `RESEARCH.md`). Range search runs kNN(cap) inside a `MATERIALIZED` CTE and applies the distance cut
outside it, following a pgvector 1.0 regression note found by the research agents.

**Graph.** AGE stores the graph as `bgraph`. The adapter writes CSVs once per tier under `data/bench/<tier>/age/`,
using AGE id = gid + 1 because AGE ids must be positive. It loads them with `load_labels_from_file` and
`load_edges_from_file`, then adds GIN indexes on vertex properties and btrees on `id`, `start_id` and `end_id`.
Queries are openCypher through `cypher()`. Shortest path uses AGE 1.8's `age_shortest_path(graph, start, end,
'"cites"', '"any"', NULL, max_hops)`. AGE cannot store vectors in its `agtype`, so the hybrid query joins
`claim_vec` with a relational copy of the cites edges, `pcites(src, dst)`, indexed both ways. No PageRank or WCC.

**Quirks and bugs:**

| Symptom | Cause | Fix | Effect |
|---|---|---|---|
| "graph name is invalid" | AGE graph names need at least 3 characters | renamed to `bgraph` | – |
| Extension creation silently rolled back | `psql -c` with several statements runs as one transaction, and the bad graph name aborted it | ran the statements separately | – |
| File load path error `/tmp/age//import/...` | AGE 1.8 confines file loads to a hard-coded base directory, `/tmp/age`; no setting changes it | mounted `data/bench` at `/tmp/age` (read-only) and passed relative paths | – |
| 2-hop scored 0 and shortest path was right only for "no path" pairs | Every CSV property was loaded as a string | `load_labels_from_file(..., true, true)` (`load_as_agtype`) with JSON-quoted strings | 2-hop correct (51 against 51 expected on the first check) |
| `agtype_value_to_text: unsupported argument agtype 8` | A path value cannot be cast to text | `min(age_length(p)::text::int)` | – |
| One 3-hop expand query ran over 5 minutes; `answered` over 10 | AGE turns an undirected pattern `-[]-` into an OR join condition, and the planner nested loops over every edge (a 3.6-billion-row nested loop on S) | split every undirected pattern into its two directed halves (UNION, or a sum of two counts); `jit=off` | expand 3–8 ms, `answered` 0.31 s on S, all correct |
| Postgres on M failed 30 s into the HNSW build: `DiskFull: could not resize shared memory segment ... to 4291941280 bytes: No space left on device` | The parallel HNSW build puts `maintenance_work_mem` (4 GB) in shared memory, and the container's `shm_size` was 2g | `shm_size: ${PG_SHM:-6g}` | M ran fine. On L, `shm_size` 32g, and shared memory counts against the container cap. |
| On L (Qdrant + Postgres): 2-hop 0.0 correct, shortest path 0.015 | AGE's first variable-length match (or `age_shortest_path`) in a connection builds an in-memory copy of the whole graph (220–239 s on L). If `statement_timeout` cancels that first query, the copy stays half built and later queries on the connection return wrong answers fast. Reproduced on Lmini: 100% correct → 0% after a cancel. | `warm_graph()` builds the copy once, untimed (step `graph_warm`). `after_timeout()` reconnects only if the copy was never built, because a cancel after it is built leaves it intact (also verified on Lmini). | L Postgres and Qdrant + Postgres runs launched before 2026-12-17 22:15 UTC have invalid or incomplete graph results. Details in [07](07-L-Tier-on-EC2.md). |
| On L: the shortest-path step drove the Postgres container to its 52 GiB cap and the server restarted | The AGE path search over 176M edges ran out of memory | `is_crash()` / `recover_crash()`: record the step as `crashed`, wait for crash recovery, continue with the hybrid step | The run completes and the report shows "crashed (server out of memory)" for that step |

### FalkorDB 6.4

**Loading.** One property graph holds everything. Claim nodes (paper nodes on L) carry `emb: vecf32(...)`. The
bulk loader cannot write `vecf32` values, so the adapter loads through the Python client with `UNWIND` batches:
1,000 vectors, 20,000 nodes and 20,000 edges per batch. Range indexes on `gid` exist for every label before the
edges are created, so `MATCH` by gid during the edge load is indexed. The adapter waits until `db.indexes()` reports
every index `OPERATIONAL`.

**Vectors.** `CREATE VECTOR INDEX ... OPTIONS {dimension: 1024, similarityFunction: 'cosine', M: 16,
efConstruction: 128, efRuntime: 100}`, queried with `db.idx.vector.queryNodes`. The score is a distance.

**Graph.** Cypher. Shortest path is `shortestPath((a)-[:cites*..6]-(b))`. PageRank is `algo.pageRank('paper',
'cites')`. WCC is `algo.WCC({nodeLabels, relationshipTypes})`. Both are scoped to the right labels, so FalkorDB is
the only server engine whose PageRank and WCC match the reference exactly on every tier.

**Hybrid.** One Cypher statement: `queryNodes` for the candidate pool, then `MATCH` the papers and
`NOT (px)-[:cites]-(pc)`.

**Quirks:**

- `efRuntime` is an index option, not a query option, so there is no ef sweep: FalkorDB is measured at ef=100 only
  (`ef_fixed`). With k=100 the search width equals k. That is probably why its recall@100 was the lowest of the
  server engines (0.948 on S, 0.940 on M); we did not test another `efRuntime`.
- No vector prefilter, so filtered kNN is a post-filter over `min(4096, ceil(k × 3 / selectivity))` candidates
  (recorded as `filter_mode`). This is why its filtered recall fell to 0.73–0.85 on M and 0.21–0.28 on Lmini (see
  [05](05-Results-S-and-M.md)).
- No range search: kNN with k = 2,048, then a distance cut.
- Research notes we designed around: vectors must go through `vecf32()` or they are silently left unindexed, and
  Redis must run with `noeviction`.
- It keeps everything in RAM. On L the single-threaded vector load took 6,876 s, and then the index build hit the
  52 GiB cap (peak 51.96 GiB): out of memory. Graph only, without vectors, it used 16.67 GiB on L.
- Storage is reported as Redis `used_memory`, because persistence is off.
- Licence: dual SSPL-1.0 / AGPL-3.0. `RESEARCH.md` listed it as "SSPL/AGPL" from the start, and we confirmed it
  from the repository's licence file on 2026-12-21, when the licence question came up (see
  [08](08-Quantization-Licences-and-Embedded-Engines.md)).

### ArcadeDB 26.12.1

**Transport.** HTTP API (`/api/v1/command/bench`) with a keep-alive `httpx` client and basic auth. The database is
created through `/api/v1/server`.

**Schema up front.** Vertex types, a `LONG gid` with a unique index, `emb ARRAY_OF_FLOATS`, and edge types. Loads
are therefore typed, and the gid lookups during the edge load are indexed. Loads are Cypher `UNWIND` batches: 500
vectors, 10,000 nodes and 10,000 edges per batch.

**Vectors.** `CREATE INDEX ON claim (emb) LSM_VECTOR METADATA {dimensions: 1024, similarity: 'COSINE',
maxConnections: 16, beamWidth: 128}` (JVector). The graph behind the index is built on first touch, so the adapter
runs one throw-away query inside the timed index step. Otherwise the build would be charged to the first real
query. Queries are SQL: `SELECT gid FROM (SELECT expand(vector.neighbors('claim[emb]', :q, :k, {efSearch: :ef,
where: "...", maxDistance: ...})))`. The `where` option is a true prefilter. `maxDistance` gives range search.

**Graph.** Cypher (`shortestPath`, variable-length matches). `algo.pagerank` and `algo.wcc` after an attempt to
create a Graph Analytical View (`db.analyticalView.create`, vendor guidance). The adapter ignores a failure there;
we did not record whether the view was created.

**Hybrid.** Two SQL calls (fetch the query vector, then candidates with `maxDistance`) and one Cypher call to drop
cited and citing papers, then a sort in the client.

**Quirks and bugs:**

| Symptom | Cause | Fix |
|---|---|---|
| Server settings ignored | Settings must go in `ARCADEDB_SETTINGS`, not `JAVA_OPTS`; the heap goes in `ARCADEDB_OPTS_MEMORY` | corrected in `compose.yml` |
| PageRank top-100 overlap 0.0 and WCC returned 0 on S | `algo.*` has no label or edge-type filter, yields record ids (RIDs), and `WHERE node:paper` on a yielded RID did not work | PageRank: take the top 20,000 RIDs, resolve their type and gid in one SQL call, keep papers, return the top 100. WCC: run on the edge type and subtract the vertices of other labels (which are singletons). WCC then became correct. PageRank stayed not comparable on S/M (overlap 0.2 and 0.33), because it ranks claims and works too. On Lmini, where the graph is only papers and cites, the overlap is 1.0. |
| Lmini run failed: `Type with name 'similar_to' was not found` | The schema step always declared `similar_to.sim`, which L-shaped data does not have | declare it only when the edge type exists |
| On L: no vector index | After a 5,518 s vector load, the index build exceeded the harness's own 2 h client timeout (peak 41.04 GiB, under the cap) | Recorded as "index not built within 2 h". With more time it might finish; we did not retry. |

### SurrealDB 4.1

**Model.** Records addressed by id (`claim:<gid>`, `paper:<gid>`). Edges are relation tables
(`INSERT RELATION INTO cites $rows`), and claims carry a `paper` record link. Loads are batched `INSERT ... RETURN
NONE`: 500 vectors, 10,000 nodes and 10,000 edges per batch. Python SDK 3.0.0 over WebSocket.

**Vectors.** `DEFINE INDEX claim_emb ON claim FIELDS emb HNSW DIMENSION 1024 DIST COSINE TYPE F32 EFC 128 M 16`,
plus an index on `(kind, year)`. kNN uses the KNN operator `emb <|k,ef|> $q`, with ef per query. Filters are a
`WHERE` next to the KNN operator. Range is kNN(cap) plus `vector::distance::knn()` and a distance cut.

**Graph.** Native traversal: 2-hop is `array::distinct(array::flatten([->cites->paper,
->cites->paper->cites->paper]))`. Shortest path is the recursive idiom `@.{..6+shortest=paper:b}(<->cites<->paper)`.
The global patterns query the `similar_to` edge table directly. No PageRank or WCC. Queries carry a SurrealQL
`TIMEOUT` clause.

**Quirks and bugs:**

| Symptom | Cause | Fix |
|---|---|---|
| M run failed: `TransportTimeoutError: timed out while query: no answer within 30s` during `DEFINE INDEX` | The Python client stops waiting for a reply after 30 s by default, and the HNSW build on 679k vectors takes minutes | Wrap each call in `db.timeout(wait)`: no limit (`wait=None`) for loads and index builds, and the server-side timeout + 30 s for queries |
| Shortest path only 54% correct on S | When no path exists, `+shortest` returns every explored path (a list of lists) instead of nothing | Count a result only if it is a flat path ending at the target |
| 3-hop expand only 13% correct on S | `<->similar_to<->claim.paper->cites->paper` returned nested arrays | `array::flatten(array::union(->similar_to->claim, <-similar_to<-claim).paper->cites->paper)`. Path then scored 40/40 on a check sample and expand 39/40, then all correct with the union. |
| `AlreadyExistsError: Database record claim:0 already exists` on a rerun | A leftover data volume (see harness bugs) | Explicit volume removal on every `down` |
| M at a 16 GiB cap: the WebSocket closed during the edge load | Memory peaked at 15.96 GiB of 16 GiB; recorded as out of memory | Rerun at 24 GiB: finished, peak 16.73 GiB |
| L: still building the vector index at the 6 h cap (exit 124), about 50 GiB of 52 | Vector load took 2,737 s on 8 vCPU; the HNSW build did not finish | None. Not viable on this box. Research notes say its HNSW lives in RAM, outside the storage cache. |

Licence: BSL 1.1.

### Qdrant 1.20

**Loading, following Qdrant's bulk-import guidance (checked through Context7):**

1. Create the collection (cosine) with `indexing_threshold=0`, so no HNSW is built during the upload.
2. Create payload indexes first: `kind` (keyword), `year` (integer) and `paper` (integer). Qdrant then adds its
   filter-aware links when it builds the HNSW.
3. `upload_collection(batch_size=512, parallel=4, wait=True)` over gRPC.
4. The timed index step: `update_collection(hnsw m=16, ef_construct=128, indexing_threshold=10000)`, then wait
   until the status is green and `indexed_vectors_count` has reached the point count. The status can read green
   briefly before the optimizer starts, so green alone is not enough.

**Queries.** `query_points` with `SearchParams(hnsw_ef)`. Filters are native `FieldCondition`s (`MatchValue`,
`Range`). Range search is native `score_threshold`.

**Graph.** None. The graph steps are recorded as unsupported, and the runner skips the rest of the graph suite
(this branch was added to `run.py` for Qdrant).

**Hybrid.** Alone: client-side CSR adjacency, then one query by point id with `must_not` `MatchAny` on `paper`.
In a pair, the graph server provides the exclusion set.

**Quirks.** None changed a result. `upload_collection(parallel=4)` forks worker processes, and the gRPC library
logged "FD from fork parent still in poll list" warnings. The runs completed
and their results are complete.

**Quantized variant (`qdrant_int8.py`, L only).** Original float32 vectors with `memory=COLD` (memory-mapped, read
from disk on demand), an int8 scalar copy with `memory=PINNED` (always in RAM, quantile 0.99). Searches rescore
2× oversampled candidates against the originals. Results in [07](07-L-Tier-on-EC2.md) and
[12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).

### Embedded engines (summary; details in page 08)

| Engine | How the adapter works | Headline issue |
|---|---|---|
| DuckDB 2.0 | No index. kNN, filters and range are full scans ranked by `array_inner_product`, so recall is 1.0 by construction. Graph tables are sorted by `src`; shortest path is a bidirectional BFS driven from Python; PageRank and WCC are SQL loops. A timer thread calls `interrupt()` as the timeout. | Exact but about 175 ms per kNN on M. The int8 variant added nothing. |
| LanceDB 0.42 | IVF_HNSW_SQ (HNSW per IVF partition over int8 vectors), refine ×2 against float32; scalar indexes for prefilters; native `distance_range`; hybrid with client CSR like Qdrant alone. | – |
| LadybugDB 0.23 (MIT fork of Kùzu) | Columnar, CSR adjacency, disk HNSW; filtered kNN through projected graphs; PageRank/WCC via the `algo` extension. | Disk HNSW slow on M; `independent` failed with "buffer pool full"; `algo` extension broken on macOS and Linux; a single COPY of all vectors held about 11 GB, so vectors are copied in 100k slices. |

## Harness bugs we hit

None of these were engine problems, but each could have produced a wrong number if missed:

- **One connection per query.** The concurrency worker used `local.setdefault(tid, eng.clone())`, which opens a
  connection on every call, because Python evaluates the default first. Postgres S showed 432.7 QPS with 8
  threads. With an explicit `if tid not in local` check, the rerun gave 2,987.
- **Two `Timeout` classes.** `Timeout` was defined in `run.py`. An adapter importing it while `run.py` runs as
  `__main__` gets a second class, so the runner would never catch the adapter's timeouts. Moved to `common.py`.
- **Leftover volumes.** The engine images have no `du`, so storage is read by a throwaway container. Running
  `docker run -v <volume>` on a volume that no longer existed created it, and Compose then refused to remove it
  ("Volume was not created by Docker Compose"), so the next run started with old data (the SurrealDB
  `AlreadyExistsError`). Fixed with a `docker volume inspect` guard and an explicit `docker volume rm -f` on every
  `down`.
- **`queue.sh` reported failure on success.** Its last line was `[ $rc -ne 0 ] && docker compose ... down`, which
  returns 1 when the engine succeeded. A background chain reported "failed" for a Postgres M run that had exited 0.
  Fixed to `[ $rc -eq 0 ] || ...`.
- **zsh `noclobber`** refused to overwrite an old log, so one rerun never started. We delete logs first or use
  `>|`.
- **Progress invisible** when a background run was piped through `grep` (buffering). We read `results.jsonl`
  directly instead.
- **The report mixed runs.** It first kept the latest row per step regardless of run, showed "unsupported" for
  steps that had simply not run, and had no failure status. Fixed on 2026-12-17 (latest run only, explicit
  status).
- **The report hard-coded the S/M filter names.** It now reads them from each tier's manifest.

## Sources

- Code: `bench/run.py`, `bench/common.py`, `bench/report.py`, `bench/queue.sh`, `bench/engines/*.py`,
  `bench/docker/compose.yml`, `bench/docker/postgres/Dockerfile`, `bench/aws/config.sh`, `bench/aws/userdata.sh`,
  `README.md`, `bench/RESEARCH.md`, `pyproject.toml` / `uv.lock` (bench group).
- Results: `data/bench/results.jsonl` (version strings, `mem_limit`, peaks), `data/bench/logs/*.log` (including
  `surrealdb-M-16g-oom.log`).
- Transcript: phase 1 (adapter build, AGE and SurrealDB debugging, first S results),
  phase 2 (M runs, Qdrant, two-server setups, Lmini), phase 3 and
  phase 4 (AGE cache, crash handling, L outcomes, report fixes),
  phase 5 and phase 6 (licences).
- Saved findings: `memories.md` (db-bench, db-bench-age-vle-cache, db-bench-l-results, db-bench-m-embedded).
