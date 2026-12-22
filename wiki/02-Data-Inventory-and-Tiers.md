# 02 — Data inventory and tiers

This page covers the data we started with, how we cut it into benchmark tiers, and how the exact reference
answers were computed. It ends with the growth estimates we made and how they compared with what we later
measured. Every number comes from the session transcript, the tier manifests (`data/bench/<tier>/manifest.json`)
or the reference-answer files (`gt_graph.json`, `gt_*.parquet`).

Previous: [Use case and requirements](01-Use-Case-and-Requirements.md) · Next: [Benchmark methodology](03-Benchmark-Methodology.md)

---

## 1. The starting inventory (2026-12-16)

The first thing the agent did was look at what we were hosting and where. It read only metadata (DuckDB catalog
queries, parquet footers, `du`), so the inventory itself stayed small in memory.

### 1.1 Where the data lived

| Location | What | Size |
|---|---|---|
| Laptop (Apple Silicon, 128 GB RAM, arm64) | `data/` folder, nearly all of it OpenAlex | about 300 GB; 427 GB of disk free |
| Laptop | `arxiv.duckdb`, the main project database (written by DuckDB 2.0) | 3.5 GB (3,484,692,480 bytes) |
| Laptop | SQLite stores: claim extraction (one file) and topic labels (one file per topic) | extraction 1.5 GB |
| An S3 bucket (us-east-1) | A copy of the OpenAlex mirror and mirror-v2, plus code and logs | 209.2 GiB in 9,516 objects |

The S3 bucket held a copy of what was local, not a separate dataset. The OpenAlex vectors were not in S3 at the
start; benchmark data was uploaded later (see [L tier on EC2](07-L-Tier-on-EC2.md)).

The largest local folders:

| Folder | Size | Contents |
|---|---|---|
| `data/openalex` | 245 GB | mirror-v2 128 GB, mirror (v1) 81 GB, vectors 24 GB, topic sets 9.1 GB, refs 1.6 GB, works 937 MB |
| `data/topics` | 21 GB | per-topic claim maps; electrochemistry alone 12 GB |
| `data/embed` | 12 GB | arXiv paper vectors (11 GB of parquet parts) |
| `data/arxiv-metadata-oai-snapshot.json` | 5.3 GB | arXiv metadata dump |
| `data/extraction` | 3.9 GB | claim extraction store and claim vectors |

### 1.2 Tables in the main DuckDB file

Row counts are DuckDB's `estimated_size`, except `claims`, which was counted exactly.

| Table | Rows | What it holds |
|---|---|---|
| `papers` | ~3.25M | arXiv metadata |
| `paper_entities` | ~877k | entities per paper (321,016 distinct entities over 140,270 papers) |
| `claims` | 678,938 | one row per extracted claim: kind, text, quote and offsets, evidence, prompt/model/harness version |
| `claim_links` | 217,954 | LLM-extracted claim relations: `produced_by` 131,589, `responds_to` 85,430 |
| `paper_labels` | ~143k | per-topic labels for each paper |
| `topic_papers` | 141,381 | papers selected per topic: carbon capture 100,825, data centres 38,238, membrane hydration cycling 2,318 |
| `nodes` | ~113k | an older, single-topic claim table |

The claims came from 139,310 papers, all of them OpenAlex works. The most common claim kinds were finding
(333,261), aim (96,577), method (83,436), problem (72,772), gap (27,377), review (17,879), model (13,811),
other (10,978), future (8,309), hypothesis (3,787), limitation (3,624) and dataset (2,762).

### 1.3 Vectors

All vectors are 1024-dimension float32 from **Qwen3-Embedding-0.6B** and are compared by cosine similarity. The
export normalises every vector to unit length, so cosine equals the inner product.

| Set | Rows | Raw size | Location |
|---|---|---|---|
| Claim texts | 663,708 | 2.7 GB | `data/extraction/claim_vectors.parquet` |
| Electrochemistry claim nodes | 56,334 | 0.2 GB | `data/topics/electrochemistry/node_vectors.parquet` |
| arXiv papers, two vectors each (title+abstract, title) | 1,622,129 | 6.6 GB per vector | `data/embed/qwen3-0.6b/` |
| OpenAlex papers (title+abstract) | 6,814,752 | 27.9 GB | `data/openalex/vectors/` (1,376 parquet files) |

There are 678,938 claims but only 663,708 claim vectors, because the vector file is keyed by claim *text* and
identical texts share one vector. Every claim found its vector (zero misses). These duplicates are why recall is
scored with a tie tolerance (see [Methodology](03-Benchmark-Methodology.md#4-ground-truth-and-scoring)).

### 1.4 Graph data

| Set | Nodes | Edges | Location |
|---|---|---|---|
| Electrochemistry DuckPGQ graph | 56k claims, 12k papers | 355k `similar_to`, 443k paper references, 15k `cites` | a per-topic `graph.duckdb` |
| Claim store | 139k papers, 679k claims, 877k entity rows | 132k `produced_by`, 85k `responds_to`, topic labels | `arxiv.duckdb` |
| OpenAlex citations (topic sets plus all of arXiv) | 7.59M citing works, 19.39M distinct cited works | 176,133,470 references | `data/openalex/refs/` (1.6 GB) |
| OpenAlex mirror-v2, all four domains, years 2000–2026 | 143,017,047 work rows (58,221,739 with references) | 1,824,275,483 references | `data/openalex/mirror-v2/` (128 GB) |

Two findings from this step decided how the tiers were built:

- **The refs file covered only part of the claim store.** Only 30,558 of the 139,310 claim papers had a row in
  `data/openalex/refs`. Mirror-v2 covered all 139,310, with 5,397,720 references. The M tier therefore takes its
  citations from mirror-v2.
- **The DuckPGQ prototype could not read the main database.** `graph.py` was pinned to DuckDB 1.5.6, and that
  version cannot open a file written by DuckDB 2.0 (storage version 69). See
  [Use case](01-Use-Case-and-Requirements.md#the-prototype-we-already-had).

---

## 2. Cutting the tiers

The agent proposed tiers so that the *same questions* could run from small to large, each tier made of data we
actually use:

| Tier | Vectors | Graph | Where it runs |
|---|---|---|---|
| S | 56k electrochemistry claims | the electrochemistry graph, ~854k edges | laptop, Docker |
| M | 679k claims (the whole claim store) | claim store + citations among those papers + `similar_to` | laptop, Docker |
| L | 6.8M OpenAlex papers | the refs citation graph, 176M edges | EC2 |
| XL | none | mirror-v2, 1.8B edges | EC2 (never built) |

Two extra decisions came later:

- **Lmini** (2026-12-16) is a 50k-vector slice of L, made by the same script with only the first 10 vector files.
  Its purpose was to test the L code paths locally before paying for EC2. It caught at least one adapter bug before
  launch: ArcadeDB tried to create a `similar_to` property on a tier that has no `similar_to` edges.
- **XL was never built.** It would have needed an r8g.16xlarge (512 GiB, $3.77/h). The questions we cared about
  were answered at L, and our expected growth does not reach XL soon (§6).

### 2.1 The rule for `similar_to`

S and M rebuild `similar_to` edges with the rule `graph.py` already used. Each claim gets its 10 nearest claims in
*other* papers with cosine ≥ 0.65. The edge is undirected and deduplicated, keeping the higher similarity. The
export computes this exactly on the laptop GPU (Apple MPS via PyTorch), 2,048 claims at a time.

**Validation.** The S export reproduced the existing `graph.duckdb` exactly: 354,706 `similar_to` edges and
15,184 `cites` edges, the same counts as the prototype. That confirmed the exporter follows the prototype's rule
before any engine was measured.

### 2.2 Tier S: one topic, the existing prototype graph

Source: the electrochemistry `graph.duckdb` plus its node vectors. Export time: 6 s (peak RSS 3.4 GB).

| | |
|---|---|
| Vectors | 56,334 claims |
| Nodes | claim 56,334 · paper 11,874 · work 236,548 → **304,756** |
| Edges | `similar_to` 354,706 · `has_claim` 56,334 · `cites` 15,184 · `refs` 428,198 → **854,422** |
| Filters (selectivity) | `finding` 0.4187 · `gap` 0.0516 · `gap_2024` (gap and year ≥ 2024) 0.0149 |
| Mean range hits | 72.1 at cosine ≥ 0.65 · 14.486 at ≥ 0.70 · 1.745 at ≥ 0.80 |

A *work* is an OpenAlex work that one of our papers references but that is not itself in the tier. `refs` edges
point to works; `cites` edges join two papers that are both in the tier.

### 2.3 Tier M: the whole claim store

Source: `arxiv.duckdb` claims joined to their vectors (by text) and to `topic_papers` (for the year), plus
reference lists from mirror-v2. Where a work appears in several mirror update partitions, the newest row wins
(`QUALIFY row_number() OVER (PARTITION BY id ORDER BY filename DESC) = 1`). It also adds entities and the
LLM-extracted claim relations. Export time: 606 s. Peak RSS was 24.4 GB, mostly GPU buffers for the exact search.

| | |
|---|---|
| Vectors | 678,938 claims |
| Nodes | claim 678,938 · paper 139,310 · work 1,475,494 · entity 319,422 → **2,613,164** |
| Edges | `similar_to` 5,360,080 · `has_claim` 678,938 · `cites` 1,080,902 · `refs` 4,315,345 · `responds_to` 85,430 · `produced_by` 131,589 · `mentions` 869,148 → **12,521,432** |
| Filters (selectivity) | `finding` 0.4909 · `gap` 0.0403 · `gap_2024` 0.0137 |
| Mean range hits | 1,549.168 at ≥ 0.65 · 369.747 at ≥ 0.70 · 13.533 at ≥ 0.80 |

### 2.4 Tier L: the embedded paper corpus

Source: all 6,814,752 OpenAlex paper vectors plus the `data/openalex/refs` citation graph. Year and primary topic
come from mirror-v2. **In L the vectors belong to papers, not claims**, because claims exist only for the 139k
papers of the claim store. L therefore tests vector count and citation-graph scale, not claim-specific patterns.
Export time: 1,884 s, about 31 minutes; peak RSS 31.9 GB on the laptop.

| | |
|---|---|
| Vectors | 6,814,752 papers (`vector_label: paper`) |
| Nodes | paper **25,941,724**: the 6.8M papers with vectors plus every citing or cited work in the refs graph |
| Edges | `cites` **175,988,034** (deduplicated, self-citations dropped) |
| Filters (selectivity) | `recent` (year ≥ 2025) 0.1444 · `topic` (the most common primary topic, T10068) 0.0098 · `topic_recent` 0.0018 |
| Mean range hits | 398.617 at ≥ 0.65 · 106.267 at ≥ 0.70 · 4.649 at ≥ 0.80 |

Because L has no claims, the claim-only workloads (3-hop expansion, `answered`, `independent`) do not exist there.
WCC runs over `cites` between papers instead of `similar_to` between claims (`wcc_on: ["paper", "cites"]`).

An earlier version of our README described L as "~19M papers / ~176M cites". That figure is the 19.4M distinct *cited* works from
the inventory. The exported graph also includes citing works, so the manifest's 25,941,724 is the node count to use.

### 2.5 Tier Lmini: L's shape at 50k

Source: the first 10 OpenAlex vector files and only their own reference lists (`BENCH_FILES=10 BENCH_TIER=Lmini`).
Export time: 16 s.

| | |
|---|---|
| Vectors | 50,000 papers |
| Nodes / edges | paper 251,838 / `cites` 265,090 |
| Filters (selectivity) | `recent` 0.0005 · `topic` (T10004) 0.0522 · `topic_recent` 0.0 |
| Mean range hits | 6.609 at ≥ 0.65 · 2.331 at ≥ 0.70 · 1.064 at ≥ 0.80 |

Lmini is a functional test tier, not a performance tier. Its first 10 files happen to contain almost no 2025
papers, so `recent` is extremely rare and `topic_recent` matches nothing. All 1,000 queries have an empty exact
answer for `topic_recent`, so that filter's recall on Lmini is meaningless.

### 2.6 Tier summary

| | S | M | Lmini | L |
|---|---|---|---|---|
| Vectors | 56,334 | 678,938 | 50,000 | 6,814,752 |
| Vector on | claim | claim | paper | paper |
| Raw float32 matrix (`vectors.f32.npy`) | 230,744,192 B | 2,780,930,176 B | 204,800,128 B | ~28 GB (not cached locally) |
| Graph nodes | 304,756 | 2,613,164 | 251,838 | 25,941,724 |
| Graph edges | 854,422 | 12,521,432 | 265,090 | 175,988,034 |
| Export time (manifest) | 6 s | 606 s | 16 s | 1,884 s |
| Folder on disk now | 462 MB | 5.5 GB | 397 MB | 26 GB |
| Benchmark memory cap | 12 GB | 16 GB (24 GB for one SurrealDB rerun) | 12 GB (8 GB for some runs) | 52 GB on a 64 GiB EC2 instance |
| CPUs per container | 8 | 8 | 8 | 8 |

Folder sizes include the memory-map cache (`vectors.f32.npy`) and, for S, M and Lmini, the CSV files the Postgres
adapter writes for AGE. At export time S was 215 MB and M was 2.6 GB. The L folder is mostly
`vectors.parquet` (26,686,727,223 bytes); `edges/cites.parquet` is 982,977,657 bytes and `nodes/paper.parquet`
256,203,083 bytes. This is the "26 GB" that the L sizing discussion refers to
([Sizing L](06-Sizing-L-Constrained-Machines.md)).

---

## 3. What each tier's graph looks like

These numbers come from the reference answers. They show how much work each graph query does at each tier.

| | S | M | Lmini | L |
|---|---|---|---|---|
| 2-hop citation neighbourhood, mean distinct papers (median / max) | 14.75 (6 / 143) | 168.965 (78 / 1,669) | 53.87 (45 / 499) | 789.995 (357 / 7,473) |
| Shortest-path pairs connected within 6 hops (of 200) | 85 | 155 | 147 | 198 |
| Path length histogram, lengths 2 / 3 / 4 / 5 / 6 | 3 / 9 / 15 / 31 / 27 | 4 / 28 / 51 / 41 / 31 | 1 / 3 / 34 / 6 / 103 | 1 / 10 / 91 / 82 / 14 |
| 3-hop expansion, mean distinct papers (max) | 12.225 (126) | 72.845 (313) | – | – |
| `answered` (global count) | 15,192 | 152,010 | – | – |
| `independent` (global count) | 651 | 307,452 | – | – |
| WCC: components / largest / singletons | 3,682 / 52,575 / 3,629 | 10,843 / 667,734 / 10,548 | 44,514 / 203,181 / 44,240 | 5,561,207 / 20,353,265 / 5,546,222 |
| WCC over | `similar_to` (claims) | `similar_to` (claims) | `cites` (papers) | `cites` (papers) |
| Range hits at ≥ 0.80: p99 / max | 7 / 32 | 169 / 1,223 | 2 / 6 | 70 / 346 |
| Hybrid: answers found (of 200 × 10), queries with none | 1,655, 9 | 1,918, 4 | 358, 99 | 1,816, 5 |

The range search returns at most 2,048 results per query. The largest exact answer at ≥ 0.80 is 1,223 (M), so the
cap never cuts off a correct answer at that threshold. At ≥ 0.65 the M maximum is 34,982 hits (p99 15,872), which
is why the benchmark measures range search at 0.80 only.

---

## 4. How the exports work

Two scripts produce every tier. Both write the same engine-agnostic layout, so every adapter reads one format.

```
data/bench/<tier>/
  vectors.parquet        id (dense integer = node gid), key, kind, year, paper_key, vec FLOAT[1024], unit length
  queries.parquet        qid, id: 1,000 indexed vectors used as queries (seed 42)
  gt_knn.parquet         exact top-100 per query (ids, sims), the query itself included
  gt_filter.parquet      exact top-10 per query under each filter
  gt_range.parquet       hit counts at 0.65 / 0.70 / 0.80; hit ids at 0.80
  nodes/<label>.parquet  gid (unique across labels), key, properties
  edges/<type>.parquet   src, dst (gids) [+ src_key, dst_key on S/M] [+ sim on similar_to]
  seeds.parquet          200 seed papers for 2-hop; 200 paper pairs for shortest path
  gt_graph.json          graph reference answers
  gt_hybrid.parquet      hybrid reference answers (200 queries)
  manifest.json          counts, filter definitions and selectivities, timings
```

**`bench/export.py` (S, M).**
- DuckDB reads the sources. Results pass to Polars through a temporary parquet file, because pyarrow was not
  installed at first.
- Node gids are dense: claims take 0..N−1, equal to their vector ids, then papers, works and entities follow.
- A reference to one of our own papers becomes a `cites` edge. Any other reference becomes a `refs` edge to a work.
- Exact kNN, filtered kNN and range ground truth are computed on the GPU, 250 queries at a time.
- Filters are written to the manifest as definitions (`{kind, year_min}`), and each adapter builds its own
  predicate from them.

**`bench/export_l.py` (L, Lmini).** Written to stay memory-bounded (R14 on the [Use case](01-Use-Case-and-Requirements.md) page):
- Vectors are streamed one file at a time, never all 28 GB at once. A pyarrow `ParquetWriter` appends to
  `vectors.parquet`.
- The GPU keeps a running top-200 per query, plus a running top-10 per filter and running range counts.
- DuckDB builds the citation graph under a 12 GB memory limit with a temp directory for spills.
- Graph ground truth uses scipy: CSR adjacency for 2-hop, `dijkstra(unweighted=True, limit=6)` for paths,
  `connected_components` for WCC. PageRank uses numpy (`bincount` power iteration).

**Reading the vectors back.** `common.Tier.vectors()` converts `vectors.parquet` once into a memory-mapped
`vectors.f32.npy`, one row group at a time. The runner can then score L without holding 28 GB in RAM.

**Bugs met while exporting, all fixed:**
- `year` is a keyword after a `::INT` cast in DuckDB; it needed `AS year`.
- The first L export crashed on its first file: normalising an Arrow-backed numpy view in place raised
  "output array is read-only". The fix was to write `arr = arr / norm`.
- The mirror-v2 folder also holds `deleted_ids.parquet` with a different schema, so globs must match `*_part_*.parquet`.

---

## 5. How the reference answers were computed

Every reference answer was computed once, outside every engine under test, with plain DuckDB SQL, numpy, scipy or
PyTorch. The scoring rules are on the [Methodology](03-Benchmark-Methodology.md) page.

**Vector ground truth** (`export.py`, `export_l.py`):
- 1,000 query vectors are drawn with seed 42 from the indexed vectors themselves. The real workload is "claims
  like this one", so each query's own vector is in the index and counts in its answer.
- Exact top-100 by cosine. L keeps a top-200 pool, which the hybrid answer needs.
- Exact top-10 under each of the three filters.
- Range: the number of vectors at cosine ≥ 0.65, ≥ 0.70 and ≥ 0.80, plus the full id list at ≥ 0.80.

**Graph ground truth** (`workloads.py` for S/M, the graph section of `export_l.py` for L). Each definition is spelled
out in [Methodology](03-Benchmark-Methodology.md#3-workloads).
- 2-hop: 200 seed papers that have outgoing citations. Count the distinct papers 1 or 2 outgoing `cites` hops
  away, excluding the seed. On S/M this is a DuckDB SQL union.
- Shortest path: 200 random pairs of such papers. Count the hops over `cites` ignoring direction, up to 6, or "no
  path". On S/M this is a Python BFS; on L, scipy.
- 3-hop expansion (S/M): for 200 query claims, the distinct papers cited by the papers of the claim's `similar_to`
  neighbours.
- `answered` and `independent` (S/M): global counts with the prototype's definitions.
- PageRank: damping 0.85, 20 iterations, dangling mass spread evenly. Kept as top 100 papers with scores.
- WCC: union-find over `similar_to` on S/M; scipy over `cites` on L. Kept as component count, largest component
  and singleton count.

**Hybrid ground truth.** For the first 200 query vectors: rank all vectors by exact cosine, drop the query's own
paper and every paper that cites it or that it cites, and keep the first 10 at cosine ≥ 0.65. On L this runs
inside the exact top-200 pool.

**Cost.** Computing S's graph references took 3.5 s. M's took 166 s (6.9 GB RSS).

---

## 6. Growth estimates: what the data might become

Before measuring L we made several estimates. They are listed here as estimates, next to what was measured later.
Results pages link back here.

### 6.1 The scale ladder

| Level | Today | What it stands for |
|---|---|---|
| S | one topic's claim graph | the prototype |
| M | the whole claim store: 679k claims from 139k papers | what the product holds now |
| L | 6.8M embedded OpenAlex papers, 176M citations | the paper corpus we have already embedded, a stand-in for vector count and citation-graph scale |
| XL | 143M works, 1.82B citations (mirror-v2) | the full mirror; not built |

The final memory setting (see [Final architecture](13-Final-Architecture-and-Decision-Log.md)) was chosen to
"leave room for M to grow into L".

### 6.2 Estimates made before L, and what we measured

| Estimate (date, source) | Measured later |
|---|---|
| **Memory at L.** Almost all of L is vectors: 6.8M × 1024 float32 is about 28 GB. Fast vector search keeps vectors and index in RAM, so the floor was put at roughly 1.2–1.5× the vectors, about 35–45 GB (2026-12-16). | Qdrant at L peaked at 25.1 GiB (26,993,869,455 bytes) with float32 vectors on a 52 GB cap ([L tier on EC2](07-L-Tier-on-EC2.md)). |
| **Per engine, scaling M peaks by 10** (2026-12-16): Qdrant ~35 GB; FalkorDB ~75 GB (vectors ~60 GB + graph ~15 GB), "probably not" within 64 GB; SurrealDB ~170 GB, no; Postgres and ArcadeDB disk-backed, sized by their configuration. | FalkorDB alone ran out of memory at the 52 GB cap. SurrealDB's and ArcadeDB's vector index builds were too slow to finish at L. Postgres fitted but took 2.7 h to build its HNSW index ([L tier on EC2](07-L-Tier-on-EC2.md)). |
| **A 32 GB machine only works with quantization** (int8 or binary) (2026-12-16). | Qdrant int8 at L peaked at 14.6 GiB. Qdrant TurboQuant 2-bit answered in a 4 GB container with 2.5 GB of its own memory ([Qdrant quantization at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)). |
| **The reasoned-connection layer** would add "a few million edges" against 176M citations: richer, not bigger (2026-12-18). | Not measured. A synthetic test was proposed but not run. |
| **DuckDB exact scan at L**: roughly 5–15 s per query on 8 cores (2026-12-18). | Not measured at L. At M the exact scan took 175 ms ([Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md)). |
| **LanceDB index at L**: about 7–8 GB, extrapolated from M (2026-12-21). | 7.65 GB for IVF_HNSW_SQ with 28 partitions ([LanceDB + DuckDB at L](10-Spike-LanceDB-DuckDB-Files-at-L.md)). |
| **Qdrant sizing for production**: one node with int8 in memory and originals on disk; "at L, 16 GB is tight and 32 GB is comfortable" (2026-12-21). | Superseded by the 2-bit quantization results: a 4–5 GiB limit was recommended. |
| **Write rate**: one serial ingest worker could handle "thousands of claims a minute, far more than people parsing papers produce" (2026-12-21, for the file design). | The simulated Qdrant + Postgres ingest at L, deliberately memory-starved, measured 48 items/s ([Write path](11-Write-Path-and-Ingest.md)). |

The pattern held: the estimates were in the right range where they rested on M measurements. The best example is
the LanceDB index (7–8 GB estimated, 7.65 GB measured). The 1.2–1.5× rule overestimated Qdrant's float32
footprint, and quantization moved the floor much further than the first sizing assumed.

---

## 7. Can the data be published?

The export scripts rebuild every tier from the source files, so the benchmark can be reproduced from the inputs
in §1. What we may redistribute (OpenAlex metadata, the derived vectors, the claim texts) is covered on
[Data licences](16-Data-Licences.md), and the repository README explains how to regenerate the rest.

---

## Sources

- Repository: `bench/export.py`, `bench/export_l.py`, `bench/workloads.py`, `bench/common.py` (`Tier`, memory-mapped vectors), `README.md`, `bench/aws/config.sh`.
- Data: `data/bench/{S,M,Lmini,L}/manifest.json`, `data/bench/{S,M,Lmini,L}/gt_graph.json`, `gt_range.parquet`, `gt_hybrid.parquet`, `gt_filter.parquet` (statistics computed for this page), `data/bench/results.jsonl` (Qdrant L peak memory), `data/bench/logs/export_L.log` (the failed first L export).
- Saved findings: `memories.md` (`db-bench-sizing`, `db-bench-l-results`, `db-bench-l-int8`, `db-bench-ltest`, `db-bench-qptest`, `db-bench-m-embedded`, `db-stack-decision`).
- Transcript phases: phase 1 (inventory, tier plan, S and M exports, coverage checks), phase 2 (L and Lmini exports, sizing estimates), phase 4 (reasoned-layer and DuckDB-at-L estimates), phase 5 (LanceDB index estimate), phase 6 (Qdrant sizing and write-rate estimates), phase 7 (memory limit "room for M to grow into L").
