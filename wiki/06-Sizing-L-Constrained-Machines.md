# 06 · Sizing L: constrained machines instead of big VMs

By the evening of 2026-12-16 every setup had passed S, M and Lmini. The next step was the L tier on AWS EC2. The
plan on the table was seven machines with 128 GiB of RAM each. Before approving it, the user asked:

> "let's make sure we are not over provisioning. the total data is 26Gb and we will need 128Gb of memory? do we have
> reason to believe that? I would rather make the test on a constrained machine i would realistically use for this
> use case, but maybe i am missing something here, is it a best practice to use big vms?"

The honest answer was no: 128 GiB had been picked as a comfortable default and never checked against the M
measurements. This page covers how the plan got there, how we re-estimated memory per engine from measured data,
why we chose to test on a realistically sized machine, and what the L run was set up to do. What actually happened
at L is in [07 · L tier on EC2](07-L-Tier-on-EC2.md).

## The L tier in numbers

| Item | Value |
|---|---|
| Vectors | 6,814,752 OpenAlex paper embeddings, 1024-d float32 (Qwen3-Embedding-0.6B) |
| Raw vector bytes | 6,814,752 × 1,024 × 4 B = 27.9 GB (26.0 GiB) |
| Graph | 25,941,724 paper nodes, 175,988,034 cites edges |
| Files (`du -sh data/bench/L`) | 26G in total: `vectors.parquet` 25G, `edges/` 944M, `nodes/` 244M |
| Filters | recent (year ≥ 2025) 14.44%, topic 0.98%, topic + recent 0.18% |
| Export | `bench/export_l.py`, 1,884 s on the laptop, peak resident memory 31.9 GB |

The "26 GB" the user quoted is the size of the files, and almost all of it is vectors. The graph is about 1.2 GB
on disk. Compared with M, L has about 10× the vectors (679k → 6.81M), 10× the nodes (2.6M → 25.9M) and 14× the
edges (12.5M → 176M). Details in [02 · Data inventory and tiers](02-Data-Inventory-and-Tiers.md).

## How the plan reached 128 GiB

The machine size grew in steps, and none of them was a measurement:

1. **After S (2026-12-16):** one self-terminating r8g.4xlarge (16 vCPU, 128 GiB, $0.943/h on demand), with a hard
   stop at 8 hours. That is about $7.50 at most, plus disk. The idea was to run every setup one after another.
2. **After M and the two-server setups:** seven setups would take well over one instance's 8-hour cap if they ran
   in sequence. So `bench/aws/launch.sh` changed to start **one r8g.4xlarge per setup, in parallel**, each with:
   - a 300 GB gp3 disk (6,000 IOPS, 500 MB/s);
   - a 6-hour cap on the benchmark run (`ENGINE_CAP`) and a 7-hour hard stop (`MAX_MINUTES=420`, shutdown
     behaviour terminate);
   - `MEM=100g` per container and `CPUS=16`;
   - engine memory "sized for a 128 GiB box": Postgres `shared_buffers=24GB`, `maintenance_work_mem=48GB`,
     `shm_size=56g`; ArcadeDB heap 64g.

   Estimated cost: 7 × 7 h × $0.943 ≈ $46 at worst, $20–35 expected. For a possible XL tier (the 1.8-billion-edge
   citation graph) the note said r8g.16xlarge, 512 GiB, $3.77/h. XL was never built.

The 128 GiB came from "give the databases plenty of room", the way published benchmarks usually do. It had not
been compared with the memory we had just measured on M.

## What actually needs memory

The first step of the answer was arithmetic. Almost all of L is float32 vectors, about 28 GB raw. Fast HNSW search
keeps the vectors and the index graph in RAM, so the floor for any engine that serves float32 vectors from memory
is roughly 1.2–1.5× the vectors: about 35–45 GB. That ratio was an estimate. The graph is small by comparison:
about 1.2 GB of parquet.

The second step was to use the measurements we already had. These are the M peaks and storage as they stood when
the question came (679k vectors, 16 GiB caps, 24 GiB for the SurrealDB rerun):

| Setup | Peak memory (GiB) | Vector storage (GiB) | Total storage (GiB) | Comment |
|---|---|---|---|---|
| Qdrant | 3.39 | 3.11 | – | vectors only |
| Postgres | 7.44 | 8.64 | 11.34 | `shared_buffers` 3 GB; the peak follows the cache we gave it |
| ArcadeDB | 10.86 | 3.26 | 4.30 | the 10 GiB JVM heap we set |
| FalkorDB | 7.35 | 6.94 (in memory) | 7.65 (in memory) | everything in RAM |
| Qdrant + FalkorDB | 4.15 (Qdrant 4.05, FalkorDB 1.10) | 3.11 | 3.91 | FalkorDB holds only the graph |
| Qdrant + Postgres | 6.00 (Qdrant 3.86, Postgres 4.99) | 3.12 | 5.82 | |
| SurrealDB (16 GiB cap) | 15.96 | 10.84 | – | out of memory during the graph load |
| SurrealDB (24 GiB cap) | 16.73 | 10.84 | 15.03 | finished |

The table in the session was labelled "GB", but the values were computed with 2^30 bytes, so they are GiB.

## Extrapolating per engine

Scaling the M peaks by 10 (the vector ratio) gave a per-engine expectation for L. This is an estimate, written down
before any L run:

| Engine | Measured peak on M | Expected on L | Fits 64 GiB? |
|---|---|---|---|
| Qdrant | 3.4 GiB | about 35 GB | yes |
| Postgres | 7.4 GiB (the cache we set) | uses what it is given and reads the rest from disk | yes; slower if its ~30 GB index does not stay cached |
| ArcadeDB | 10.9 GiB (the heap we set) | heap plus disk cache | probably |
| FalkorDB | 7.4 GiB: vectors about 6.2 + graph 1.1 | about 60 GB of vectors + about 15 GB of graph ≈ 75 GB | probably not |
| SurrealDB | 16.7 GiB | about 170 GB | no |

FalkorDB keeps everything in memory. It was the one engine where 64 versus 128 GiB would change the outcome. That
is worth knowing, but it is not a reason to buy the bigger machine for everyone.

## Is it best practice to use big VMs?

It depends on the question you are asking.

Published benchmarks (VectorDBBench, ann-benchmarks and vendor runs) mostly use generous, fixed machines. They
answer "how fast can this engine go when nothing constrains it". Even so, the baselines our research agents
collected (`bench/RESEARCH.md`) were not on huge boxes for their data size:

| Published run | Data | Machine |
|---|---|---|
| Zilliz (vendor) | Cohere 1M × 768 and 10M × 768 | 16 vCPU / 64 GB |
| Qdrant (vendor, 2024) | dbpedia-openai 1M × 1536 | 8 vCPU / 32 GB, Docker limited to 25 GB |
| Percona | dbpedia-openai 990k × 1536 | 64 CPU / 120 GB container |
| Tiger Data (vendor) | Cohere 50M × 768 | r6id.4xlarge, 16 vCPU / 128 GB |
| ArcadeDB Graphalytics (vendor) | 2.4M nodes / 64.2M edges | laptop, 48 GB, Docker capped at 32 GB |

Our question was different: "what would we actually run for this use case, and does it fit?" For that, a machine
sized like production gives the more useful answer. On such a box:

- **An out-of-memory failure is a finding**, not a nuisance. It tells you the engine needs a bigger machine, or
  quantization, for this data.
- **No swap** (`memswap_limit = mem_limit`) means a misfit fails cleanly instead of thrashing for hours and
  producing a misleading slow result.
- **Load and index times reflect the CPUs you would pay for**, not a 16- or 64-core box.

The user's instinct, test on "a constrained machine i would realistically use", became a principle for the rest of
the study. The later spikes went further, down to 4 GiB containers with 2 CPUs (see
[10](10-Spike-LanceDB-DuckDB-Files-at-L.md) and [12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

## The decision

We changed `bench/aws/config.sh` before launching anything. Prices are on-demand in us-east-1, looked up with the
AWS pricing API on 2026-12-16:

| | Before | After |
|---|---|---|
| Instance | r8g.4xlarge: 16 vCPU, 128 GiB, $0.943/h | **r8g.2xlarge: 8 vCPU, 64 GiB, $0.4713/h** |
| Container cap (`MEM`) | 100g | **52g** (leaves about 12 GB for the OS and the runner, which needs about 8 GB on L) |
| CPUs per container | 16 | **8**, the same as the local S and M runs, so results line up |
| Postgres | `shared_buffers=24GB`, `maintenance_work_mem=48GB`, `shm_size=56g` | **`shared_buffers=12GB`, `maintenance_work_mem=30GB`, `shm_size=32g`** (12 GB cache plus room for the ~30 GB HNSW build; shared memory counts against the container cap) |
| ArcadeDB heap | 64g | **24g** |
| Per-run cap / hard stop | 6 h / 7 h | unchanged |
| Disk | 300 GB gp3 | unchanged (26 GB of data + the 28 GB memory-mapped vector file + one engine's store) |
| Worst case | 7 × 7 h × $0.943 ≈ $46 | **7 × 7 h × $0.4713 ≈ $23** (we expected $12–18) |

The config comment records the intent: "the box we would actually run 7M x 1024-d float32 vectors on". The user
approved with "sounds good, let's start, go ahead" on the morning of 2026-12-17.

### Why not 32 GiB?

The next size down, r8g.xlarge (4 vCPU, 32 GiB, $0.2356/h), cannot hold 28 GB of float32 vectors plus an HNSW
graph in any engine. It could only work by compressing the vectors with int8 or binary quantization. Qdrant and
pgvector support that; FalkorDB does not. We noted it as a follow-up. That follow-up became the Qdrant int8 run at
L and later the 2-bit quantization spike, which served L from a 4 GiB container (see
[08](08-Quantization-Licences-and-Embedded-Engines.md) and [12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

## What was planned for L

**Setups.** The seven from M: Postgres, FalkorDB, ArcadeDB, SurrealDB, Qdrant, Qdrant + FalkorDB, Qdrant +
Postgres. One instance per setup, all in parallel.

**Each instance** (`bench/aws/launch.sh` and `userdata.sh`, Amazon Linux 2023 arm64):

1. Sets `shutdown -h +420` immediately, with shutdown behaviour terminate. Whatever happens, the instance is gone
   after 7 hours.
2. Installs Docker, the Compose plugin and uv (later also buildx, which Compose needed to build the custom Postgres
   image; see [07](07-L-Tier-on-EC2.md)).
3. Syncs the benchmark code and the L data from an S3 bucket.
4. Runs `timeout 6h ... bench/run.py <setup> L --mem 52g --cpus 8`, the same runner as on the laptop.
5. Uploads its log and `results.jsonl` to S3 every 60 seconds and at the end, then shuts down.

**From the laptop:** `upload.sh` pushes the code and 26 GB of L data to S3 (about $0.60 a month while it stays
there, an estimate). `launch.sh` starts the instances. `watch.sh` shows their states and the tail of each log.
`pull.sh` merges the results into `data/bench/results.jsonl`.

**Adapter changes for L's size**, tested on Lmini first (see [05](05-Results-S-and-M.md#lmini-testing-the-l-code-paths)):

- Vectors are read from a memory-mapped float32 file built once from the parquet, so the runner never holds 28 GB
  in RAM.
- Graph nodes and edges load in slices instead of 176M Python objects.
- Qdrant alone keeps the citation links as int32 CSR arrays (about 1.5 GB) instead of a Python dict.
- Postgres copies its relational cites table in 1M-row CSV chunks.
- The vector metadata as Python tuples costs about 1 GB on the runner side, which we accepted.

**Expected outcomes, written down before launch:** FalkorDB and SurrealDB were likely to run out of memory.
SurrealDB's shortest path (1.35 s on Lmini) was likely to hit the 30 s per-query timeout. Postgres would be slower
if its index did not stay cached.

## How the estimates held up

A preview of [07](07-L-Tier-on-EC2.md), on r8g.2xlarge with 52 GiB caps and 8 vCPUs, so the estimates above can
be checked:

| Engine | Estimate | Measured on L |
|---|---|---|
| Qdrant | about 35 GB, fits | Finished. Peak 25.14 GiB (27.0 GB). Load 249 s, HNSW build 2,280 s. |
| Postgres | fits, slower if not cached | HNSW build 10,238 s (2.8 h) in the first run and 9,843 s in a later one. Peak 43.85 GiB in the first run. In a later run AGE's shortest-path step pushed the container to the 52 GiB cap and the server restarted. |
| ArcadeDB | probably fits | Vector load 5,518 s, then the index build exceeded the harness's 2-hour limit. Peak 41.04 GiB: not out of memory, but no index. |
| FalkorDB | about 75 GB, probably not | Out of memory. Single-threaded vector load 6,876 s, then 51.96 GiB at the 52 GiB cap during the index build. |
| SurrealDB | about 170 GB, no | Vector load 2,737 s, then still building its index at the 6-hour cap (exit 124), at about 50 GiB of 52. |
| FalkorDB graph only (in Qdrant + FalkorDB) | about 15 GB | 16.67 GiB |

The direction was right for every engine. The size was right within about 30% where an engine finished (Qdrant
used less than predicted; FalkorDB's graph slightly more). The surprises were time, not memory: ArcadeDB's and
SurrealDB's index builds, and Postgres's 2.8-hour HNSW build on 8 vCPUs.

One thing the plan missed: in the two-server setups **each container had its own 52 GiB cap** on a 64 GiB machine,
so together they were allowed 104 GiB. At L, Qdrant + FalkorDB peaked at 35.27 GiB together (Qdrant 25.3,
FalkorDB 16.67). Its hybrid query slowed to about 1.1 s, with almost all of the time in Qdrant. We put that down to
memory contention on the shared box (a hypothesis, discussed in [07](07-L-Tier-on-EC2.md)). Quantizing Qdrant to
int8 brought its peak to 14.56 GiB and the pair's hybrid back to 58 ms.

The whole L run, reruns included, cost about $20 (see [15 · Costs, timeline and lessons](15-Costs-Timeline-and-Lessons.md)).

## Lessons

- **Size from your own measurements.** A 10× extrapolation from M predicted which engines would fit on L, and
  roughly how much memory, before we spent anything.
- **A default is not a requirement.** "Big enough to be safe" doubled the cost and would have hidden the most
  useful result: FalkorDB does not fit in 64 GiB with these vectors.
- **Constrain on purpose.** Hard memory caps, no swap and production-like CPU counts turn "does it fit?" into a
  measured yes or no.
- **Watch shared machines.** Two containers with independent caps can still compete for one machine's memory.

## Sources

- Config and scripts: `bench/aws/config.sh` (current: r8g.2xlarge, `MEM=52g`, `CPUS=8`, `ENGINE_ENV`),
  `bench/aws/launch.sh`, `bench/aws/userdata.sh`, `bench/aws/upload.sh`, `bench/aws/watch.sh`,
  `bench/aws/pull.sh`, `bench/docker/compose.yml`, `bench/common.py` (`Tier.vectors` memory map),
  `bench/RESEARCH.md` (published baselines).
- Data: `data/bench/L/manifest.json`, `data/bench/results.jsonl` (M peaks and storage; L `peak_memory`,
  `vector_load`, `vector_index` rows).
- Transcript: phase 2 (the 128 GiB plan, the user's question at [3015], the M peaks query and
  price lookup at [3022]–[3030], the config change at [3037], the answer at [3056]), phase 3 (approval at
  [3093], launch), phase 4 (L outcomes summary).
- Saved findings: `memories.md` (db-bench-sizing, db-bench-l-results, db-bench-l-int8).
