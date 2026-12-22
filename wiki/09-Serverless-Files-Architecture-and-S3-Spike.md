# 09. A serverless, file-based architecture and the S3 spike

This page covers one afternoon of questions, on 2026-12-21. Two days earlier we had run three embedded engines
(DuckDB, LanceDB and LadybugDB) through the M tier (see
[Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md)). DuckDB answered
every graph query correctly. LanceDB came close to Qdrant on vector search. Both are libraries, not servers, and both
store their data as columnar files. That raised an architecture question before any further benchmarking.

The questions came one after another. Each answer was measured before the next question was asked:

1. *"What kind of architecture would I have if I go with DuckDB + LanceDB? What does it mean that we won't have a
   server? Do we need the data on an SSD in a shared permanent VM? How long does the first query take?"*
2. *"The exact kNN over parquet took 2.4 s every time. That is DuckDB. Do you have the number for LanceDB?"*
3. *"What uses memory? When I query, does each library fetch the full set of vectors with labels? Is the index kept
   in memory? What is kept after the cold disk? What is stored as 'warm disk'?"*
4. *"LanceDB has an enterprise version that handles distribution and scaling. Does DuckDB have something like that?
   How complicated would it be to distribute the load into smaller containers? I know Qdrant does it, but I'm not
   sure about the licence, and LanceDB Enterprise seems to be closed source."*
5. *"I saw the AWS article on 1B vectors with LanceDB and S3. Go ahead with the S3 test so we get an idea of the
   trade-offs. I want to be able to start small, but with high scalability."*

The first four were answered with local measurements on the developer laptop plus library documentation. The fifth
became a small, self-terminating EC2 spike that cost about $0.05.

Terms used on this page:
- **kNN:** k-nearest-neighbour search, the top-k most similar vectors.
- **Exact (flat) kNN:** compare the query with every vector. Recall is 1.0 by construction.
- **ANN index:** an approximate index that skips most vectors. Both indexes below are ANN indexes.
  - **IVF_HNSW_SQ** (LanceDB): vectors are clustered into partitions (IVF), each partition has an HNSW graph, and
    the vectors in the index are compressed to 8 bits per dimension (SQ, scalar quantization).
  - **IVF_PQ:** partitions plus product quantization, which compresses each vector into a few bytes.
- **nprobes:** how many IVF partitions a query searches.
- **refine_factor:** re-rank `refine_factor × k` candidates against the full-precision float32 vectors.
- **recall@10:** the fraction of the true top 10 that the engine returns.
- **p50 / p95:** median and 95th-percentile latency.
- **Cold disk:** the OS file cache was emptied first, so every file read goes to the device.
- **Warm disk:** the files are already in the OS file cache.

---

## 1. What "no server" means, and the first-query test

### The architecture

Postgres, Qdrant and FalkorDB each run as their own program. Your application talks to them over the network, which
brings a port, credentials, an always-on process to monitor and upgrade, and memory reserved even when idle.

DuckDB and LanceDB work like SQLite. They are code inside your process, and a query is a function call that reads
files. There is no database to run, but **your application becomes the server.** The LLM's tool calls go to your
service (an API, an MCP server or a script), and that service calls DuckDB and LanceDB:

```
LLM tool call ──► your service (one Python process)
                    ├─ duckdb  → graph.duckdb   (or the parquet files directly)
                    └─ lancedb → claims.lance/  (vectors + IVF_HNSW_SQ index)

batch job (after an extraction run) ──► rebuilds both from parquet
```

The design rule that matters is how each library handles writes. We checked both in the library docs (via Context7)
and did not test them:
- **DuckDB:** one process may write to a database file at a time. Several processes may open it read-only.
- **LanceDB:** writes are versioned, so readers keep working while a writer appends. A reader sees new data only if
  it sets `read_consistency_interval`. The default is no check, for performance.

At the time our data arrived in batches (extraction runs, then link passes), so the proposed pattern was:
1. A batch job rebuilds the DuckDB file and the Lance table from parquet.
2. The query service opens both read-only.
3. Parquet stays the source of truth.

This "batch only" assumption was later dropped: the user said writes would come from user-driven paper parsing during
the day. See [Write path and ingest](11-Write-Path-and-Ingest.md).

### Does the data need an SSD on a permanent, shared VM?

The answer was no. The data needs durable storage, not a permanent VM. There were three ways to set it up:

1. **One small VM with an SSD volume, with the service running on it.** This is the simplest, and it is what we
   measured locally. M takes about 8 GB of files (DuckDB 4.8 GiB, Lance 3.4 GiB). Nothing is shared, because only
   the service reads the files.
2. **Files on S3, with compute that starts on demand** (a container or a function). Per the docs, LanceDB opens
   `s3://` URIs directly, and DuckDB can `ATTACH` a database file over HTTPS or S3 read-only. You pay nothing while
   idle, but every byte comes over the network. *At this point this option was unmeasured.* Section 5 measures it.
3. **A laptop.** The same files run unchanged, so development matches production.

### How long does the first query take? (local measurement)

**Setup:**
- Tier M: 678,938 claim vectors, 1024-d float32, cosine on unit vectors.
- The `bench-embedded` container on the developer laptop (macOS, Docker Desktop, aarch64), capped at 16 GB and
  8 CPUs.
- DuckDB 2.0.0 and LanceDB 0.42.1.
- The files were built once with the benchmark adapters (`bench/engines/duckdb.py`, `bench/engines/lancedb.py`).
  DuckDB load: 7.3 s for the vectors, 0.6 s for the graph. LanceDB load: 1.7 s, then a 51 s IVF_HNSW_SQ index build
  (3 partitions, m=16, ef_construction=128). The build process peaked at 7,959 MB RSS.
- Measurement: drop the OS file cache, then time a fresh Python process ("cold disk"). Then run a second fresh
  process without dropping the cache ("warm disk").
- The script, `coldstart.py`, was a throwaway and is not in the repository.

| step | cold disk | warm disk (new process) | steady state |
|---|---|---|---|
| `import duckdb` + `import lancedb` | 59 + 538 ms | 24 + 388 ms | – |
| open DuckDB file + open Lance table | 27 + 26 ms | 14 + 2 ms | – |
| first LanceDB indexed kNN | **201 ms** | 136 ms | 3.7 ms (#2), 3.2 ms (mean of #3–12) |
| first DuckDB 2-hop | 7.8 ms | 4.7 ms | 2.0–2.7 ms |
| first hybrid (DuckDB finds excluded papers, LanceDB searches) | 14.0 ms | 11.6 ms | 8.8–10.9 ms |
| DuckDB global "answered" query | 1.9 ms | 1.3 ms | – |
| DuckDB exact kNN (full scan, no index) | 1,299 ms | 268 ms | 132–134 ms |
| whole process | 2.65 s | 1.15 s | – |
| max RSS | 4,056 MB | 4,172 MB | – |

What this showed:
- **A cold process returns its first vector answer about 0.8 s after it starts.** That is import 0.6 s, plus file
  opens 0.05 s, plus the first kNN 0.2 s. Graph answers take milliseconds. Most of the start-up is importing
  `lancedb` and loading the index on the first search. A dummy query at start-up hides it.
- The hybrid rows come from only three queries each and were not checked for recall here. The benchmark-grade hybrid
  numbers are on [page 08](08-Quantization-Licences-and-Embedded-Engines.md) (LanceDB 0.995 / 8.9 ms at M).
- This ran on a laptop SSD. We noted at the time that a cloud disk reads more slowly when cold. Per the AWS docs, a
  gp3 volume's baseline is 125 MB/s. Section 5 measured exactly that effect.

### Graph and vectors straight from parquet

We also ran DuckDB directly over the tier's parquet files, with an in-memory connection and no database file:

| query | cold #1 / #2 / #3 | warm #1 / #2 / #3 |
|---|---|---|
| exact kNN over `vectors.parquet` | 2,607 / 2,361 / 2,458 ms | 2,499 / 2,361 / 2,291 ms |
| 2-hop over `cites.parquet` | 13.8 / 6.7 / 8.9 ms | 7.2 / 7.8 / 8.6 ms |

Process max RSS was about 3.0 GB. Graph lookups over raw parquet were fine. Vector search over parquet was not:
**2.4 s every time, even with the file cached.** That suggested a split:
- the graph stays in parquet (or a DuckDB file) and is queried by DuckDB;
- the vectors go into Lance, which is also a columnar file format, but one built for vector search.

We only tested 2-hop this way. Whole-graph queries such as PageRank and WCC re-read the edges on every iteration, so
they may still want a DuckDB file. That was noted and not measured.

---

## 2. Exact kNN: DuckDB over parquet versus LanceDB

The user's follow-up was precise: the 2.4 s was DuckDB, so what is LanceDB's number? LanceDB cannot search parquet.
It only searches its own Lance format. So the comparable number is LanceDB scanning every vector of a Lance table with
the index switched off (`bypass_vector_index()`, which per the docs forces an exhaustive scan).

**Setup:** same container and tier. The 679k vectors were loaded into an unindexed Lance table, which took 1.3 s.
Then 20 queries ran in each of a cold-cache process and a warm-cache process, scored against the tier's exact
ground truth. The script, `lanceflat.py`, was a throwaway.

| engine and storage | first query, cold disk | first query, warm disk | after that | recall@10 |
|---|---|---|---|---|
| DuckDB over **parquet** | 2.6 s | 2.5 s | 2.4 s | 1.0 (exact) |
| DuckDB on its **own file** | 1.3 s | 0.27 s | 0.13 s | 1.0 (exact) |
| LanceDB on **Lance files, no index** | 0.40 s (396 ms) | 0.33 s (334 ms) | 0.31 s (median of #3–20: 305 / 308 ms) | **1.0** (measured) |
| LanceDB **with its IVF_HNSW_SQ index**, for reference | 0.20 s | 0.14 s | 0.003 s | 0.993 (benchmark run) |

LanceDB import took 487 ms cold and 373 ms warm. Max RSS was 2,168 MB cold and 2,272 MB warm.

What this showed:
- **LanceDB's exact scan is about 8× faster than DuckDB over parquet.** It is in the same range as DuckDB on its own
  file (0.31 s versus 0.13 s once warm). Neither is a reason to choose one over the other.
- **The index is what changes things:** 3 ms instead of 300 ms.
- **Why parquet is slow.** This is our explanation, not profiled. Parquet has no fixed-size vector type. DuckDB reads
  the column as a variable-length `FLOAT[]` list (the adapters must cast it to `FLOAT[1024]`), and it decodes and
  converts every vector on every query. Lance and DuckDB's own file store vectors so they can be scanned directly.
- An exact scan grows linearly with the number of vectors. We said at the time that LanceDB exact search at L
  (6.8M vectors) would take about 3 s. That was an estimate and was never measured.

---

## 3. What uses memory: the memory model of each engine

The question had several parts: does a query fetch every vector with its labels, is the index kept in memory, and
what do "cold" and "warm disk" mean? Some answers are documented library behaviour, and some we measured.

### What the docs say (checked via Context7, not tested by us)

- **LanceDB** keeps a per-process *index cache*, 6 GB by default (`Session(index_cache_size_bytes=...)`), and a
  *metadata cache*, 1 GB by default. For IVF indexes, a cache entry is one IVF partition. The cache lives as long
  as the process. LanceDB Enterprise adds a tiered index cache that spills to local disk. That is an Enterprise
  feature, not in the open-source library.
- **DuckDB** has a buffer manager that caches 256 KiB pages of its own database file. Pages stay in memory until
  `memory_limit` pressure evicts them, least-recently-used first. The default limit is 80% of physical RAM. DuckDB
  does not use mmap: each buffer is allocated individually. This comes from the DuckDB memory-management post and
  its ICDE 2024 out-of-core paper.

### What we measured

**Setup:** same M files and container. We dropped the OS file cache, then ran one process through the steps below.
After each step we sampled:
- the process's anonymous memory (`RssAnon`: heap, which holds the libraries' caches);
- the container cgroup's file cache (`memory.stat` `file`: file pages the kernel keeps);
- DuckDB's own accounting (`duckdb_memory()`).

The script, `memprobe.py`, was a throwaway. On disk:
- DuckDB file: 4.9 GiB.
- Lance table: 2.6 GiB of data. `_indices` holds the vector index (773 MiB) and four scalar indexes (id, kind, year,
  paper; 0.4–3.1 MiB each).

| step (running total) | time | process anon | file cache | DuckDB | what happened |
|---|---|---|---|---|---|
| Python started (numpy, polars) | – | 120 MiB | 190 MiB | – | |
| import duckdb + lancedb | 0.58 s | 180 MiB | 451 MiB | – | |
| open both | 0.04 s | 188 MiB | 519 MiB | 1 MiB | only file headers are read |
| **first** LanceDB indexed kNN | 0.16 s | **1,094 MiB** | 1,260 MiB | 1 MiB | the whole vector index is loaded into the index cache |
| 200 more LanceDB kNN | 0.66 s | 1,029 MiB | 1,303 MiB | 1 MiB | each query re-ranks 20 full vectors (refine 2 × k 10) |
| 200 DuckDB 2-hop | 0.29 s | 1,088 MiB | 1,309 MiB | 4 MiB | DuckDB caches only the edge pages it touched |
| 100 hybrid | 0.95 s | 1,172 MiB | 1,335 MiB | 6 MiB | |
| DuckDB global join over cites | 0.02 s | 1,245 MiB | 1,335 MiB | 6 MiB | |
| 2 DuckDB exact kNN (full scan) | 1.29 s | **3,981 MiB** | 4,031 MiB | **2,702 MiB** | the whole vector column (tag `BASE_TABLE`) is read and kept |
| 2 LanceDB exact kNN (no index) | 1.01 s | 4,996 MiB | 6,659 MiB | 2,702 MiB | 2.6 GiB of vectors streamed through; about 1 GB more held |
| 2 s idle | 2.03 s | 4,818 MiB | 6,659 MiB | 2,702 MiB | nothing is given back until exit or memory pressure |

### The answers

- **Does a query fetch every vector and its labels?** No. An indexed search reads the index plus about 20
  full-precision vectors to re-rank. Only an exact search reads every vector, and even then only the vector column,
  because the storage is columnar. Labels such as `kind` or `year` are read only when a query filters on them, through
  small per-column scalar indexes.
- **Is the index kept in memory?**
  - **LanceDB: yes, all of it, after the first query.** The 773 MiB index holds every vector at 1 byte per dimension
    (about 700 MB) plus the HNSW graph. It is loaded into the index cache on the first search. That is why the first
    query takes 0.16–0.2 s and later ones take 3 ms. The full-precision vectors (2.6 GiB) stay on disk.
  - **DuckDB had no vector index here.** It caches the file pages it has read, until exit or memory pressure. Graph
    lookups cached a few MB. One exact vector scan pulled in the full 2.7 GB vector column, which then stayed.
- **Cold versus warm disk:**
  - *Cold:* after a reboot, or when the cache is dropped on purpose, the first read of each file comes from the device.
  - *Warm:* the OS keeps every file it has read in RAM that nothing else is using. A new process that reads the same
    files gets them from RAM, which is why the second fresh process started faster. This copy belongs to no process.
    It survives an application restart, is lost on reboot, and is dropped as soon as programs need the memory.
- **What is kept after a cold start?**
  - In the process, gone when it exits: LanceDB's decoded index (about 0.9 GB) and whatever DuckDB has cached.
  - In the file cache, kept across restarts: the files' raw bytes.
  - The same data often sits in both places. That is why tools such as `docker stats`, which count the file cache,
    show more memory than the application needs.

### What this meant for sizing

- **Vector search, graph and hybrid at M need about 1.2 GB of process memory.** A 4 GB container is enough, with
  room left for the file cache. Section 5 confirmed this: every S3-spike process ran under a 4 GB cap.
- **Keep exact scans out of the query service.** One exact query moves the process from 1.2 GB to 4–5 GB, and that
  memory stays held. If exact results are needed, cap DuckDB's `memory_limit` or run them as a separate batch job.
- **At L the index would outgrow LanceDB's default cache.** We estimated a 7–8 GB index for 6.8M vectors,
  extrapolated from M. That is above the 6 GB default cap, so the cap would have to be raised. The L spike later
  measured the IVF_HNSW_SQ index at **7.65 GB**. See
  [Spike: LanceDB + DuckDB files at L](10-Spike-LanceDB-DuckDB-Files-at-L.md).

---

## 4. Distribution: LanceDB Enterprise, DuckDB's options and Qdrant

This question had a licensing side and an architecture side. We did not answer from memory:
- licences came from the GitHub API (`gh api repos/<org>/<repo> --jq .license.spdx_id`);
- DuckDB and Qdrant behaviour came from their docs and source via Context7;
- LanceDB Enterprise and MotherDuck came from web searches of the vendors' own pages.

**Everything in this section except the licences is a vendor or documentation claim. We did not test it.**

| | open source (licence, from GitHub) | how it scales, per its docs | what is closed or paid |
|---|---|---|---|
| **DuckDB** | MIT | One process. A database file has one writer at a time; many processes can open it read-only. | – |
| **DuckLake** (DuckDB's table format) | MIT | Data as parquet on S3 plus a catalog database (Postgres). Many DuckDB processes in different containers can read and write the same tables. The DuckDB FAQ calls it production-ready. | – |
| **Quack** (DuckDB client–server protocol; introduced in 1.5.3, polished in 2.0) | MIT | Turns one DuckDB into a server that other processes connect to. It scales up one machine (the docs say to a few TB), not out. | – |
| **MotherDuck** | closed, managed service | Gives each user or service account its own DuckDB instance (a "duckling"), in five sizes. That scales by number of users; one query still runs on one instance. | everything |
| **Lance format + LanceDB** | Apache-2.0 | Embedded library. Tables can live on S3, and any number of processes in separate containers can read them. | – |
| **LanceDB Enterprise** | closed | Splits query routing, execution and background work across nodes, and spreads one vector search over workers. | everything |
| **Qdrant** | Apache-2.0 | Cluster mode is in the open-source build: shards, replicas, Raft consensus, moving shards between peers (`cluster.enabled`). | Only *resharding* (changing a collection's shard count later) is gated to Qdrant Cloud in the source we read, so the shard count is chosen up front. |

So the strict-licence concern applied to LanceDB Enterprise and MotherDuck, and we did not need either. DuckDB,
DuckLake, Lance/LanceDB and Qdrant are all MIT or Apache-2.0, and that includes Qdrant's distributed mode.

### How hard is it to spread the load over smaller containers?

The question covers two different things, and they differ a lot in difficulty:

1. **More identical copies (replicas). Easy, and probably all we need.** If the data changes only when a job
   publishes new files, every query container can hold the same read-only files:

   ```
   batch job ──► S3: graph (parquet or DuckLake) + claims.lance/
                       │ copied or read at start-up
      ┌────────────────┼────────────────┐
   query container 1   container 2   container N   ← load balancer / LLM tool calls
   (DuckDB + LanceDB in-process, read-only, ~1.2 GB each at M)
   ```

   - The containers never talk to each other: no consensus, no coordination, no shard map.
   - Scaling is adding or removing containers.
   - Rollout means the batch job writes a new version and the containers switch to it. LanceDB versions tables
     natively, and DuckLake has snapshots.

2. **Splitting the data across containers (sharding). Needed only when the data no longer fits one machine.**
   - *Vectors split easily:* put a slice in each container, send every query to all of them, and merge the top-k by
     distance. With LanceDB that is router code we would write ourselves (our estimate was roughly 100 lines).
     Qdrant's cluster mode does it for you.
   - *The graph is the hard part:* a 2-hop or path query crosses from one slice into another, so every hop becomes a
     network call. Distributed graph databases exist to solve this, and none of these tools solves it.

The sizes suggested neither was needed yet:
- M needed about 1.2 GB per process.
- The L vector index was estimated at 7–8 GB; later measured at 7.65 GB.
- The L graph (176M citation edges) fits in one DuckDB file on one machine; 1.7 GB, per page 10.

One machine holds the data, and replicas handle query load. Sharding becomes relevant only if the planned
"reasoned connection" layer grows the graph far beyond L.

The recommendation at this point was DuckDB plus LanceDB, files on S3, and identical read-only query containers. It
came with two escape hatches:
- **DuckLake** (still MIT, plus a small Postgres catalog) if several pipelines need to write at once;
- **Qdrant's cluster mode** if live writes with replication and failover become necessary, at the cost of running
  servers again.

The cheapest open question was what reading from S3 actually costs. The user approved that test next.

---

## 5. The S3 spike

### The reference: 1B+ vectors on LanceDB and S3

The user had read the AWS Architecture Blog post *"A scalable, elastic database and search solution for 1B+ vectors
built on LanceDB and Amazon S3"* (published 22 Sep 2025,
<https://aws.amazon.com/blogs/architecture/a-scalable-elastic-database-and-search-solution-for-1b-vectors-built-on-lancedb-and-amazon-s3>).
Our web-fetch subagent could not read the page; it returned only navigation. So we downloaded the page with `curl`
and extracted the article text. Everything below is the article's own claim:

- **Use case:** protein embeddings for enzyme discovery at a biotech company. There were 3.5 billion 960-d vectors.
- **Storage:** the vectors are split into "buckets" of about 200M vectors each. Each bucket is a separate table of
  the open-source LanceDB library, version 0.21.1 in their snippets. All tables sit in one LanceDB database on S3.
- **Index:** IVF-PQ on cosine distance, with `num_partitions = sqrt(rows)` and `num_sub_vectors = dim / 16`.
- **Indexing cost:** 108 compute hours on i4i.8xlarge instances for 3.5B vectors. The indexed database is about
  12.9 TB on S3, which is described as "the only fixed cost".
- **Querying:** an AWS Step Functions state machine runs one Lambda per bucket, then one aggregation Lambda that
  merges the top-k by `_distance` (map-reduce). Their snippet used `nprobes=1, refine_factor=1`.
- **Large query batches:** they download a bucket to local instance storage (i4i, NVMe, not EBS) and query it
  there, using AWS Batch.
- **Latency:** given only qualitatively, as answers "in seconds". The post gives no p50/p95, no recall and no
  cold-start numbers. It says Lambda handled single queries of up to 50,000 ANNs, and that runtime grows linearly with
  the number of ANNs requested.

This is a published reference, not a benchmark we could reuse: it gave no latency or recall figures at our scale.
The point of the spike was to measure the same pattern on our own data.

### Design

The goal was to measure what a container or a Lambda pays to serve our workload directly from S3, compared with a
local disk, at M. Lambda's own start-up was left out on purpose.

**Code (new):**
- `bench/s3test.py` has two sub-commands, `build OUT` and `query MODE ROOT QSET`. ROOT is either an `s3://` prefix
  or a local directory.
- `bench/aws/s3test.sh` launches one self-terminating EC2 instance that builds the files in-region, uploads them,
  runs every mode and uploads the results.

**What `build` creates** (all cosine, the same 678,938 claims, built on the instance):

| table / file | what it is | parameters |
|---|---|---|
| `claim_hnsw` | the index we benchmarked on M | IVF_HNSW_SQ, `num_partitions = ceil(N/250k) = 3`, m=16, ef_construction=128 |
| `claim_pq` | the article's index | IVF_PQ, `num_partitions = int(sqrt(N)) = 823`, `num_sub_vectors = 1024/16 = 64` |
| `b0`…`b3` | the article's bucket layout, scaled down: claims split into 4 tables | each IVF_HNSW_SQ, 1 partition, m=16, ef_construction=128 |
| `graph.duckdb` | graph side for 2-hop and hybrid | tables `cites` (sorted by src), `cites_u` (both directions, sorted), `claim_paper` |
| `cites.parquet` | raw edges, for DuckDB-over-parquet | copied from the M tier |

Every Lance table also gets BTREE scalar indexes on `paper` and `id`. The query set holds 51 query vectors with their
exact top-10, 51 hybrid queries with exact ground truth, and 51 2-hop seeds with their true counts, all taken from
the M tier's ground truth. It stays on local disk.

**Query modes.** Each mode runs one first query, then 50 timed queries:

| mode | query | search settings |
|---|---|---|
| `lance_hnsw` | top-10 kNN on `claim_hnsw` | nprobes 3 (all partitions), ef 100, refine_factor 2 (same as the M benchmark) |
| `lance_pq` | top-10 kNN on `claim_pq` | nprobes 20, refine_factor 10; then a second pass `np40r50`: nprobes 40, refine_factor 50 (re-rank 500 candidates) |
| `lance_fanout` | top-10 on each of `b0`–`b3` in 4 threads, merged by distance | nprobes 1, ef 100, refine 2 per bucket |
| `duck_parquet` | 2-hop (directed cites, 1–2 hops, distinct, seed excluded) over `read_parquet(cites.parquet)` | DuckDB, 2 threads |
| `duck_file` | the same 2-hop over `ATTACH graph.duckdb (READ_ONLY)` | DuckDB, 2 threads |
| `hybrid` | DuckDB finds the claim's paper and every paper it cites or is cited by, then LanceDB searches `claim_hnsw` with prefilter `paper NOT IN (...)` and similarity ≥ 0.65 (`distance_range(upper_bound=0.35)`) | nprobes 3, ef 100, refine 2 |

On S3, DuckDB used `LOAD httpfs` and `CREATE SECRET (TYPE s3, PROVIDER credential_chain, REGION 'us-east-1')`.
LanceDB used `storage_options={"region": "us-east-1"}`. Credentials came from the instance role.

**What each run records:**
- `import_ms`, `open_ms`, `first_query_ms` and `first_query_rx_MB`;
- p50/p95 over the 50 timed queries, and recall or correctness;
- `rx_MB`: total bytes received over the process's life, from `/proc/net/dev` on all non-loopback interfaces. The
  instance does nothing else during a run, so this counts S3 traffic;
- `max_rss_MB`;
- `label`: `cold` or `restart`.

**Isolation, so the first query pays for everything it fetches:**
- Before every cold run: `sync; echo 3 > /proc/sys/vm/drop_caches`.
- Each run is a fresh process, capped like a small container or Lambda:
  `systemd-run --scope -p MemoryMax=4G -p AllowedCPUs=0-1 taskset -c 0,1`, which means **2 CPUs and 4 GB**.
- Order: all six modes against S3, then all six against the local disk.
- At the end, two `restart` runs of `lance_hnsw`, one on S3 and one on disk, with **no** cache drop. These show what
  survives a process restart.

**Machine:**
- m7g.2xlarge: 8 vCPU, 32 GiB (arm64). About $0.33/h on demand, per the price quoted at the time.
- Amazon Linux 2023 arm64.
- A 60 GB gp3 root volume at baseline performance. Per AWS, gp3's baseline throughput is 125 MB/s.
- Region us-east-1, the same region as the bucket.
- `shutdown -h +60` as a hard cap, and the instance terminates itself on shutdown.
- The full 8 vCPUs were used only for the build. Queries ran on 2 CPUs.
- Same Python 3.13 and locked dependencies as the benchmark: DuckDB 2.0.0, LanceDB 0.42.1.

**Procedure:**
1. Upload the benchmark code and the M tier (2.6 GB `vectors.parquet` plus edges) to S3 with `bench/aws/upload.sh`.
   This ran at about 57 MiB/s from the laptop.
2. `./bench/aws/s3test.sh` launches the instance. Its user-data script:
   1. installs uv;
   2. syncs the code and the M data from S3;
   3. installs DuckDB's httpfs;
   4. runs `build`;
   5. uploads the built files to S3, which took **16 s**;
   6. runs the 12 cold runs and the 2 restart runs;
   7. uploads `s3test-<timestamp>.jsonl` and the log, then shuts down.

**Local dry run first.** Every mode ran in the laptop container against a local directory before anything went to AWS.
The rows are labelled `ebs` but ran on a laptop SSD, with no cap and the cache not dropped.

| mode | first | p50 | recall / correct |
|---|---|---|---|
| lance_hnsw | 209 ms | 2.7 ms | 0.9902 |
| lance_pq (np20 r10) | 18 ms | 4.5 ms | 0.8824 |
| lance_pq, nprobes 60, refine 10 | – | 5.3 ms | 0.896 |
| lance_pq, nprobes 40, refine 50 | – | 11.3 ms | 0.974 |
| lance_fanout | 98 ms | 4.6 ms | 0.998 |
| duck_file | 11 ms | 7.4 ms | 1.0 |
| duck_parquet | 16 ms | 11.8 ms | 1.0 |
| hybrid | 133 ms | 9.3 ms | 0.9955 |

The dry run changed the test design. Tripling the probes for IVF-PQ barely moved recall (0.882 to 0.896), but
re-ranking more candidates against the full vectors did (0.974). The limit is PQ's compression, not the number of
partitions searched. So the `np40r50` pass was added to measure what that re-ranking costs on S3. Local build
times: 48.8 s (`claim_hnsw`), 27.7 s (`claim_pq`), about 10.5 s per bucket.

### Results

Source: `data/bench/s3test.jsonl`. M tier. Every run was a fresh process with 2 CPUs and 4 GB. "Start-up" means
import plus open. MiB values come from the script's `/ 2**20`.

**Build on the instance** (8 vCPU):

| artifact | build | size |
|---|---|---|
| `claim_hnsw` (IVF_HNSW_SQ) | 84.0 s | 3,601,444,110 B (3.35 GiB) |
| `claim_pq` (IVF_PQ) | 52.8 s | 2,840,142,386 B (2.65 GiB) |
| `b0`–`b3` | 18.5 / 18.7 / 19.0 / 19.0 s | about 900 MB each |
| `graph.duckdb` | 0.2 s | 9,711,616 B (9.3 MiB) |
| upload of all of it to S3 | 16 s | – |

**Cold runs** (cache dropped first):

| mode | storage | import | open | first query | MiB fetched by end of first query | p50 / p95 | MiB in total (51 queries) | recall / correct | max RSS |
|---|---|---|---|---|---|---|---|---|---|
| lance_hnsw | **S3** | 1,679 ms | 500 ms | **2,983 ms** | **729** | **165.0 / 228.2 ms** | 739 | 0.9922 | 1,241 MiB |
| lance_hnsw | gp3 | 1,557 ms | 153 ms | **5,132 ms** | – | **6.6 / 7.1 ms** | – | 0.9922 | 1,438 MiB |
| lance_pq (np20 r10) | S3 | 1,723 ms | 514 ms | 1,830 ms | **7** | 293.8 / 556.9 ms | 220 (both passes) | **0.8765** | 263 MiB |
| lance_pq (np20 r10) | gp3 | 1,571 ms | 134 ms | 343 ms | – | 16.5 / 21.2 ms | – | 0.8765 | 250 MiB |
| lance_pq np40r50 | S3 | – | – | – | – | 294.6 / 444.5 ms | 3.02 per query | 0.966 | – |
| lance_pq np40r50 | gp3 | – | – | – | – | 123.2 / 131.1 ms | – | 0.966 | – |
| lance_fanout (4 buckets) | S3 | 1,744 ms | 600 ms | 2,182 ms | 728 | 124.9 / 252.9 ms | 783 | 0.998 | 1,111 MiB |
| lance_fanout (4 buckets) | gp3 | 1,564 ms | 139 ms | 5,070 ms | – | 9.7 / 10.8 ms | – | 0.998 | 1,101 MiB |
| duck_file (2-hop) | **S3** | 227 ms | 785 ms | 123 ms | 5 | **13.5 / 13.9 ms** | 5 | 1.0 | 176 MiB |
| duck_file (2-hop) | gp3 | 187 ms | 173 ms | 49 ms | – | 13.3 / 13.8 ms | – | 1.0 | 124 MiB |
| duck_parquet (2-hop) | S3 | 230 ms | 1,928 ms | 281 ms | 24 | 33.4 / 38.0 ms | 24 | 1.0 | 272 MiB |
| duck_parquet (2-hop) | gp3 | 197 ms | 146 ms | 81 ms | – | 20.2 / 21.6 ms | – | 1.0 | 135 MiB |
| **hybrid** | **S3** | 203 ms* | 568 ms* | 3,141 ms | 734 | **205.8 / 257.1 ms** | 749 | 0.9955 | 1,434 MiB |
| **hybrid** | gp3 | 198 ms* | 183 ms* | 5,264 ms | – | **20.0 / 22.7 ms** | – | 0.9955 | 1,482 MiB |

\* In `hybrid` mode, `import`/`open` time only DuckDB. The LanceDB import and table open happen after that and are
counted only in the process total (16.03 s on S3, 8.3 s on gp3).

**Restart runs** (a second process right after the first, with no cache drop):

| mode | storage | import | open | first query | MiB fetched | p50 / p95 | recall |
|---|---|---|---|---|---|---|---|
| lance_hnsw | S3 | 786 ms | 275 ms | **2,526 ms** | **731** | 166.8 / 210.5 ms | 0.9922 |
| lance_hnsw | gp3 | 783 ms | 2 ms | **672 ms** | – | 4.9 / 5.5 ms | 0.9922 |

**The following are our arithmetic on the rows above, not separate measurements:**
- The S3 first query for `lance_hnsw` pulled 729 MiB in 2.98 s, about 245 MiB/s. The chat summary at the time said
  "about 290 MB/s", which these rows do not support. The gp3 first query read about the same index in 5.13 s,
  about 140 MiB/s, consistent with gp3's 125 MB/s baseline.
- Bytes per query after the first, from (total − first) / 50:
  - `lance_hnsw` on S3: about 0.2 MiB;
  - `lance_fanout`: about 1.1 MiB;
  - `hybrid`: about 0.3 MiB;
  - `lance_pq` np20 r10: about 1.3 MiB (220 − 7 − 3.02 × 49);
  - `lance_pq` np40r50: 3.02 MiB, measured directly.
- Warm S3 against warm gp3: about 25× slower for `lance_hnsw` (165 versus 6.6 ms) and about 10× slower for
  `hybrid` (206 versus 20 ms). The graph-only `duck_file` showed no difference (13.5 versus 13.3 ms).
- The start-up cost of the instance's own run order: import on a cold gp3 root volume took about 1.6–1.7 s for
  LanceDB. It dropped to 0.79 s when the libraries were already in the file cache (restart runs).

Not explained, and not investigated: `duck_parquet` on S3 spent 1.9 s in `open` (only `LOAD httpfs` and
`CREATE SECRET`, no file access). It also fetched 24 MiB for a 7.5 MB `cites.parquet`.

**Cost:**
- The instance ran about 8 minutes: launched about 20:00 UTC, results uploaded 20:08 UTC. That is about $0.05.
- The S3 data left behind: about 10 GB of test files plus 2.6 GB of M data. We estimated about $0.30/month. That
  figure is an estimate from list prices, not a bill.
- At the user's request the data was kept, and the L spike later reused the S3 setup.

### What the numbers meant

- **Reading LanceDB from S3 costs about 5 s before the first answer, then about 165–200 ms per query.** Start-up
  (import plus open) takes 2.2 s. The first query then downloads 729 MiB, essentially the whole index, in 3.0 s. After
  that the index is in memory. But every query still re-ranks its candidates against the full-precision vectors, which
  live on S3, so each query pays a few S3 round trips. On a local disk the same queries take 5–7 ms.
- **S3 has no cache shared across processes.** The restart run downloaded the 731 MiB again and took 2.5 s for its
  first query. On a disk, the OS file cache cut a restart's first query to 0.67 s. On S3, every new Lambda or
  container instance pays the full cold start.
- **A gp3 disk at baseline is *slower* than S3 for a cold start** (5.1 s versus 3.0 s), because it reads at about
  125 MB/s. Once warm it is about 25× faster than S3. A cold start from network block storage was flagged as
  something to watch. The final decision's open items list "cold start on EBS" as untested
  (see [page 13](13-Final-Architecture-and-Decision-Log.md)).
- **The article's IVF-PQ index fixes the cold start but costs recall and latency.**
  - It downloads only 7 MiB up front.
  - At our settings, recall is 0.88.
  - Reaching 0.97 means re-ranking 500 candidates: about 3 MiB of S3 reads and about 295 ms per query.
  - On gp3 that same setting took 123 ms. That is random reads of full vectors from a cold disk; this is our reading,
    not profiled.
  - This suits the article's use (batch searches where "seconds" is fine) better than ours.
- **Buckets queried in parallel help a little on S3** (125 versus 165 ms) and improved recall slightly (0.998 versus
  0.992). They become necessary only at the article's scale of about 200M vectors per bucket. L's 6.8M vectors fit
  in one table.
- **The graph does not care where it lives.**
  - A DuckDB file on S3 answered 2-hop in 13.5 ms, the same as from disk.
  - DuckDB fetched only the blocks the queries needed: 5 MiB in total from a 9.3 MiB file.
  - Parquet on S3 was slower (33 ms) but still fine for queries behind an LLM.
- **Memory stayed small.** No run exceeded 1.6 GiB RSS under the 4 GB cap. The IVF-PQ runs used about 250 MiB.

### What we said to do with it

To "start small but with high scalability", the recommendation was to keep the article's storage layout but not its
query path. S3 holds the data as the source of truth, and long-lived containers serve queries from a local copy:

```
batch job ──► S3: claims.lance/ (+ buckets later) and graph.duckdb      ← source of truth
                │  each container downloads the files on start (~3–5 s at M), then runs a warm-up query
     ┌──────────┼──────────┐
 container 1   container 2   …        2 CPU / 4 GB each at M: hybrid ~20 ms, 2-hop ~13 ms
```

- **Start small:** one container.
- **Scale:** add identical containers. Split the vectors into buckets only when one table no longer fits a container.
- **Pure Lambda on S3**, as in the article: about 5 s for the first query on each new instance, plus Lambda's own
  start-up, which we did not measure, then about 200 ms per query. That still fits "a couple of seconds behind an
  LLM". It is the cheapest option at low traffic, but slower than a container. Both read the same files, so switching
  later is a deployment change, not a migration.

Not measured in this spike:
- Lambda's own cold start, and the S3 bandwidth from inside Lambda (we ran on EC2 in the same region);
- LanceDB search without refine, which could bring S3 queries closer to local speed at some cost in recall;
- anything at the L tier.

---

## 6. What happened next

The user then asked for the viable options and their trade-offs. Three came out of this page:

| option | how it runs | what we had measured |
|---|---|---|
| **A** | DuckDB + LanceDB files on S3, served from long-lived containers | hybrid 20 ms in 2 CPU / 4 GB at M |
| **B** | the same files, Lambda reading S3 directly | about 5 s first call, then about 200 ms |
| **C** | a Qdrant server plus a graph engine | the earlier L results |

FalkorDB's licence was re-checked at this point: SSPL-1.0 or AGPL-3.0. That weighed against C-with-FalkorDB.

The recommendation was A, and its main open risk was that it had never been run at L. The user approved an option-A
spike at L on a small EC2 instance, kept the S3 test data, and in the same message changed a premise: writes would
come from user-driven paper parsing throughout the day, not only in batches. Those two threads continue in:
- [Spike: LanceDB + DuckDB files at L](10-Spike-LanceDB-DuckDB-Files-at-L.md). The L index came in at 7.65 GB as
  estimated, and IVF_PQ became viable at L with more probes.
- [Write path and ingest](11-Write-Path-and-Ingest.md). Live writes changed the picture for a files-only design.
- [Spike: Qdrant quantization and Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md) and
  [Final architecture and decision log](13-Final-Architecture-and-Decision-Log.md). The final stack was Qdrant plus
  plain Postgres tables, with a nightly parquet export to S3 for DuckDB graph analysis. That analysis path relies on
  this page's finding that DuckDB reads parquet and DuckDB files on S3 at near-local speed.

Lessons from this phase:
- **Answer architecture questions with a 30-second measurement when you can.** "How long is the first query?" and
  "what stays in memory?" each took one throwaway script and a cache drop. Each answer changed what we asked next.
- **Separate documented behaviour from measured behaviour.** The cache defaults, the write rules and the
  distribution features above come from docs and vendors. The latencies, bytes and memory come from our runs.
- **Published reference architectures rarely give the numbers you need.** The AWS post describes a sound pattern
  but reports latency only as "seconds". Eight minutes of EC2 gave us cold start, warm latency, bytes per query and
  recall for our data and our queries.

---

## Reproducing

Local parts (sections 1–3):
- The throwaway scripts (`coldstart.py`, `lanceflat.py`, `memprobe.py`) were not kept in the repository.
- The same measurements can be rebuilt from `bench/engines/duckdb.py` and `bench/engines/lancedb.py` inside the
  `embedded` compose profile (`bench/docker/compose.yml`).
- Drop the OS file cache between cold runs: on Docker Desktop, use a privileged container running
  `sync; echo 3 > /proc/sys/vm/drop_caches`.

S3 spike (section 5):

```bash
# 1. dry run locally (inside the embedded container): build, then each mode against a local dir
python bench/s3test.py build /scratch/s3t
python bench/s3test.py query lance_hnsw /scratch/s3t /scratch/s3t      # and lance_pq, lance_fanout, duck_file, hybrid
cp data/bench/M/edges/cites.parquet /scratch/s3t/ && python bench/s3test.py query duck_parquet /scratch/s3t /scratch/s3t

# 2. on AWS: set BUCKET/PREFIX/ROLE/AWS_REGION in bench/aws/config.sh (bucket in the same region), then
TIER=M bench/aws/upload.sh          # code + M tier to s3://<bucket>/<prefix>/bench/
bench/aws/s3test.sh                 # one m7g.2xlarge, self-terminating after at most 60 min
# results: s3://<bucket>/<prefix>/bench/results/s3test-*.jsonl -> copy to data/bench/s3test.jsonl
```

The instance role needs read/write on `s3://<bucket>/<prefix>/bench/*`. Delete `s3://<bucket>/<prefix>/bench/s3test/`
afterwards if you do not need it.

## Sources

Repository:
- `bench/s3test.py`, `bench/aws/s3test.sh`, `bench/aws/config.sh`, `bench/aws/upload.sh`
- `data/bench/s3test.jsonl` (every S3-spike number on this page)
- `bench/engines/duckdb.py`, `bench/engines/lancedb.py` (adapters used to build the local files)
- `data/bench/M/manifest.json`, `data/bench/M/gt_knn.parquet`, `gt_hybrid.parquet`, `gt_graph.json` (ground truth)
- `data/bench/results.jsonl` (M LanceDB/DuckDB reference numbers, versions)

Session transcript (not published):
- phase 5: transcript lines [5995]–[6505]. These hold the questions, the local
  cold-start, flat-scan and memory-probe outputs, the docs lookups, the licence checks, the S3 spike design, the dry
  run, the results and the answers.
- phase 6: the compaction summary, which restates the S3 results and the AWS article
  facts, and [6542]–[6629], the options A/B/C and the user's next decision.
- `memories.md`: `db-bench-s3test`, `db-bench-m-embedded`, `db-bench-ltest`, `db-stack-decision`.

External (documentation and vendor claims, not our measurements):
- LanceDB docs via Context7 (`/lancedb/lancedb`): S3 connect, `read_consistency_interval`, `bypass_vector_index`,
  Session cache sizes, IVF search parameters, Enterprise tiered cache.
- DuckDB docs via Context7 (`/duckdb/duckdb-web`): concurrency FAQ, DuckLake, Quack, read-only ATTACH over
  HTTPS/S3, credential_chain secrets, the memory-management post, and the ICDE 2024 out-of-core paper.
- Qdrant source via Context7 (`/qdrant/qdrant`): `ClusterConfig` in `src/settings.rs`, the shard replica sets and the
  resharding gate.
- GitHub API licence lookups: lancedb/lance, lancedb/lancedb, duckdb/duckdb, duckdb/ducklake, duckdb/duckdb-quack,
  qdrant/qdrant (and FalkorDB/FalkorDB in the follow-up).
- LanceDB Enterprise architecture and features pages; MotherDuck hypertenancy and duckling-size pages (web search).
- AWS Architecture Blog, 22 Sep 2025:
  <https://aws.amazon.com/blogs/architecture/a-scalable-elastic-database-and-search-solution-for-1b-vectors-built-on-lancedb-and-amazon-s3>
