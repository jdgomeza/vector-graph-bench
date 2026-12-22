# Engines: versions, images and published baselines (checked 2026-12-16)

Three research agents checked GitHub releases, Docker Hub tags, PyPI and vendor docs. URLs are the sources they cited.
"⚠" = not verified. Re-check tags before an EC2 run.

## Versions and images (all have arm64 images unless noted)

| Engine | Version (date) | Image / package | Licence | Vector | Graph |
|---|---|---|---|---|---|
| Postgres + pgvector + AGE | PG18; pgvector 1.0.0 (2026-12-08); AGE 1.8.0 for PG18 | build: `pgvector/pgvector:1.0.0-pg18-trixie` + AGE tag `PG18/v1.8.0-rc0` (no maintained image has both) | PostgreSQL / Apache-2.0 | HNSW (m16, efc64, ef_search 40), IVFFlat; ≤2,000 dims; iterative scan on by default in 1.0 | openCypher via `cypher()`; 1.8 adds `shortest_path`; **no PageRank/WCC** |
| FalkorDB | 6.4.0 (2026-12-15, Rust engine; C engine is 4.x) | `falkordb/falkordb:6.4.0` | SSPL/AGPL | HNSW (RediSearch), cosine/L2, ≤4,096 dims, `vecf32()`; **no prefilter, no range search** | openCypher subset; `algo.pageRank`, `algo.WCC`, `algo.SPpaths`, BFS |
| ArcadeDB | 26.12.1 (2026-12-08; fixes critical CVEs) | `arcadedata/arcadedb:26.12.1` | Apache-2.0 | `LSM_VECTOR` (JVector 4, maxConnections 32, beamWidth 100), INT8/BINARY/PQ; prefilter; no range search | SQL, openCypher (Bolt), Gremlin plugin; `algo.pagerank`, `algo.wcc`; fast analytics need `db.analyticalView.create` |
| SurrealDB | 4.1.0 (2026-12-08) | `surrealdb/surrealdb:v4.1.0`; SurrealKV only on disk | BSL 1.1 | HNSW (M12, EFC150), DISKANN; `<\|k,ef\|>`; HNSW graph in RAM, not bounded by cache | `RELATE`, `->cites->`, recursion `.{1..3}`, `+shortest`; **no PageRank/WCC** |
| Qdrant | 1.20.4 (2026-12-15) | `qdrant/qdrant:v1.20.4`, `qdrant-client` 1.20.1 | Apache-2.0 | HNSW m16 efc100, scalar/binary/PQ/TurboQuant; filter-aware HNSW + ACORN; `score_threshold` | – |
| LanceDB | 0.42.1 (2026-11-30), embedded | `lancedb` (run in a python container to cap memory) | Apache-2.0 | IVF_RQ (default), IVF_PQ, IVF_HNSW_SQ…; prefilter; `.distance_range()` | – |
| Milvus | 3.0.8 (2026-12-16) | `milvusdb/milvus:v3.0.8` + etcd + minio | Apache-2.0 | HNSW M30 efc360, IVF_RABITQ, DISKANN…; range search | – |
| pgvectorscale | 0.9.1 (2026-09-04) | `timescale/timescaledb-ha:pg18…` (pgvector version inside ⚠) | PostgreSQL | StreamingDiskANN + SBQ, label filter | – |
| VectorChord | 1.1.1 (2026-02-28) | `tensorchord/vchord-postgres:pg18-v1.1.1` (bundles pgvector 0.8.x) | AGPL/ELv2 | vchordrq (IVF+RaBitQ), index range search `<<=>>` | – |
| Neo4j CE | 2026.11.0 (2026-12-08) | `neo4j:2026.11.0-community` + GDS 2026.11.0 | GPL-3.0 | Lucene HNSW ≤4,096 dims, filtered `SEARCH` | Cypher 25; GDS CE capped at **4 threads** |
| Memgraph | 3.15.0 (2026-12-09) | `memgraph/memgraph-mage:3.15.0` | BSL 1.1 | USearch | in-memory; ~110 B/node + 140 B/edge bare; MAGE PageRank/WCC |
| LadybugDB (Kùzu fork) | 0.23.1 (2026-11-29), embedded | `ladybug` on PyPI | MIT | disk HNSW | Cypher, `algo` ext PageRank/WCC, `* SHORTEST`; COPY FROM Parquet |
| DuckDB VSS / DuckPGQ | DuckDB 2.0.1 (2026-11-20) | `duckdb` wheel | MIT | HNSW (usearch), index outside `memory_limit`; prefilter ⚠ | DuckPGQ works on 2.0.1 after `SET active_grammar_extensions = ['duckpgq']`; known 2.0 bugs #391 (ANY SHORTEST), #465 (PageRank sum) |
| FAISS | 1.16.1 (2026-12-04) | `faiss-cpu` | MIT | HNSW, IVF*, RaBitQ, range_search | – |

Kùzu: repo archived 2025-10-10 at v0.11.3 after Apple acquired Kùzu Inc.; LadybugDB is the maintained fork.

## Published baselines closest to our sizes

Vector (none cover 1024-d Qwen3 at 0.7–7M on these engines together; most are vendor-run):

| Dataset | N × dims | Instance | Engine | Recall | QPS | Who |
|---|---|---|---|---|---|---|
| msmarco-qwen-1024 | 8.84M × 1024 | Xeon 6230, 1 core | hnswlib M16 ef80 (build 8.6 h) | 0.955@100 | 1,364 | VIBE (academic) |
| same | same | same | FAISS IVFPQfs nprobe32 (build 9 min) | 0.952@100 | 281 | VIBE |
| Cohere | 1M × 768 | 16 vCPU / 64 GB | Milvus HNSW_SQ8 ef200 (load 355 s) | 0.961@100 | 4,006 | Zilliz (vendor) |
| Cohere | 1M × 768 | QdrantCloud 16c/64g | Qdrant m16 ef120 (load 1,500 s) | 0.955@100 | 1,111 | Zilliz (competitor) |
| Cohere | 10M × 768 | 16c/64g | Milvus / Qdrant | 0.951@100 | 1,833 / 323 | Zilliz |
| dbpedia-openai | 990k × 1536 | 64 CPU / 120 GB container | pgvector 0.8.6 HNSW m16 (build 14 min) | ≥0.95@10 | 462 (1 client), 4,798 (32) | Percona (neutral) |
| same, filtered 1% | | | pgvector 0.8.6, no iterative scan | 0.10 | | Percona |
| dbpedia-openai | 1M × 1536 | 8 vCPU / 32 GB, Docker 25 GB | Qdrant m16 ef128 | 0.967 | 1,261 (100 clients) | Qdrant (vendor, 2024) |
| Cohere | 50M × 768 | r6id.4xlarge 16 vCPU / 128 GB | pgvectorscale 0.7 / Qdrant 1.13 at 0.99 | 0.99 | 472 / 42 | Tiger Data (vendor) |
| – | 1M × 768 | ⚠ | SurrealDB 4.1 HNSW build | – | build 4m34s | SurrealDB (vendor) |

No published recall/QPS for FalkorDB, ArcadeDB, SurrealDB, LanceDB at 1M+, or DuckDB VSS. pgvector 1.0 has no numbers yet.

Graph (no audited LDBC SNB for any engine here):

| Benchmark | Nodes / edges | Instance | Engine | Load | Result | Who |
|---|---|---|---|---|---|---|
| Graphalytics datagen-7_5-fb | 633K / 34.2M | M5 Pro 48 GB, Docker 32 GB | Neo4j CE + GDS / Memgraph / Kùzu / DuckPGQ 1.5 | 657 / 437 / 29 / 0.9 s | PR 6.8 / 4.2 / 0.85 / 1.6✗ s | ArcadeDB (vendor) |
| Graphalytics graph500-22 | 2.4M / 64.2M | same | Neo4j / Memgraph / Kùzu / DuckPGQ | 2,017 / 932 / 54 / 0.6 s | PR 13.1 / 19.0 / 3.3 / 16.5✗ s; Memgraph WCC OOM at 32 GB | ArcadeDB |
| same | same | "identical Docker host" | ArcadeDB (analytical view) | – | PR 0.10 s, WCC 0.08 s | ArcadeDB |
| arXiv 2609.23315 | 1.02M nodes / 5.3M rows | ⚠ | Neo4j / Memgraph / Ladybug / DuckPGQ | 53k / 87k / ~600k / 3.5M rows/s | 20-query geomean 6.9 / 4.8 / 4.1 / 4.2 ms | Corvic AI |
| AIMultiple | 381K / 804K | 8 vCPU / 32 GB | Neo4j 5.26 / Memgraph / FalkorDB | – | 997 / 654 / 6,693 QPS (8 threads) | third party |

Nothing published near L (176M edges) or XL (1.8B) for these engines, and no one publishes hybrid graph+vector numbers.

## Gotchas to design around

- Postgres: write threshold search as a `MATERIALIZED` CTE with ORDER BY/LIMIT (pgvector 1.0 regression note). AGE can't store vectors in agtype: keep embeddings in a relational table keyed by gid. AGE Cypher ignores property indexes (#2348); `IN $param` skips indexes (#2582).
- FalkorDB: vectors must be `vecf32()` or they are silently unindexed; score is a distance; ~0.005% of nodes unreachable in HNSW (#3886) caps recall; concurrent writes disabled on graphs with vector indexes; run Redis with `noeviction`.
- ArcadeDB: set heap via `ARCADEDB_OPTS_MEMORY`; build an analytical view before PageRank/WCC; the 4th `queryNodes` argument is a true prefilter.
- SurrealDB: HNSW lives in RAM outside the cache; `SURREAL_MEMORY_LIMIT` defaults to 2 GiB per query; Python SDK 3.0.0 vs server 4.1 ⚠.
- Neo4j CE GDS: 4 threads max. Memgraph: in-memory; size before loading L.
- DuckDB VSS: HNSW memory not counted in `memory_limit` → the Docker cap is the only guard.
