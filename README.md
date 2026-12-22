# Vector + graph database benchmark on our own data

This repository holds a benchmark of vector and graph databases that we ran on the data of our research tool, plus
the architecture spikes that followed it. The tool extracts claims from scientific papers (arXiv and OpenAlex),
embeds them, and links similar claims and citations into a graph. LLM-driven workflows and a UI query that graph.

The point is the method, not a leaderboard. Published benchmarks rarely match your vectors, your graph, your
filters, your memory budget or your expected growth. Ours were 1024-dimensional embeddings, a claim graph with
typed edges, a 176M-edge citation graph, and small containers. So we measured our own data, at three sizes, with
exact ground truth, one engine at a time under a hard memory cap. Then we used the results to choose and
pressure-test an architecture. The whole study was run with Claude Code as the working agent, over six days, for
about $22–23.5 of EC2 time (estimated from instance-hours).

The code is generic. Any dataset that follows the [data contract](#data-contract) can be run through the same
harness.

## The write-up (wiki)

The [wiki](wiki/Home.md) tells the story in order: the questions, the estimates, the runs, what broke, and what
we decided.

1. [Use case and requirements](wiki/01-Use-Case-and-Requirements.md)
2. [Data inventory and tiers](wiki/02-Data-Inventory-and-Tiers.md)
3. [Benchmark methodology](wiki/03-Benchmark-Methodology.md)
4. [Engines and harness](wiki/04-Engines-and-Harness.md)
5. [Results: S and M](wiki/05-Results-S-and-M.md)
6. [Sizing L for constrained machines](wiki/06-Sizing-L-Constrained-Machines.md)
7. [L tier on EC2](wiki/07-L-Tier-on-EC2.md)
8. [Quantization, licences and embedded engines](wiki/08-Quantization-Licences-and-Embedded-Engines.md)
9. [Serverless files architecture and the S3 spike](wiki/09-Serverless-Files-Architecture-and-S3-Spike.md)
10. [Spike: LanceDB + DuckDB files at L](wiki/10-Spike-LanceDB-DuckDB-Files-at-L.md)
11. [Write path and ingest](wiki/11-Write-Path-and-Ingest.md)
12. [Spike: Qdrant quantization and Postgres at L](wiki/12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)
13. [Final architecture and decision log](wiki/13-Final-Architecture-and-Decision-Log.md)
14. [How we worked with Claude Code](wiki/14-How-We-Worked-With-Claude-Code.md)
15. [Costs, timeline and lessons](wiki/15-Costs-Timeline-and-Lessons.md)
16. [Data licences](wiki/16-Data-Licences.md)

[RESEARCH.md](bench/RESEARCH.md) lists the engine versions, images and licences, and the published baselines we
gathered on the first day (checked 2026-12-16).

## Headline results

Each row gives one setup on one tier, with the machine and memory cap it ran under. Columns:

- **kNN:** recall@10 and p50 latency at HNSW `ef`=100, one client. Recall@10 is the share of the exact 10
  nearest neighbours returned, with tie tolerance. p50 is the median latency.
- **Graph:** correctness and p50 latency of the graph queries. 2-hop is the distinct papers within two outgoing
  citation hops.
- **Hybrid:** the 10 nearest items whose papers neither cite nor are cited by the query's paper.
- **Peak memory:** from `docker stats`.

Sources: `data/bench/results.jsonl`, `qptest.jsonl` and `ltest.jsonl`. Full tables: `report.py` and the wiki.

| Tier and setup | Machine and cap | kNN recall / p50 | Graph | Hybrid recall / p50 | Peak memory |
|---|---|---|---|---|---|
| M: Qdrant 1.20.4 | laptop Docker, 16 GB, 8 CPU | 0.9966 / 3.1 ms | – (vector only) | 0.9937 / 3.2 ms | 3.4 GiB |
| M: Postgres 18 + pgvector 1.0 + AGE 1.8 | same | 0.9947 / 4.9 ms | 2-hop 0.73 ms; path 335 ms | 0.9943 / 8.5 ms | 7.4 GiB |
| M: FalkorDB 6.4 | same | 0.9897 / 1.8 ms (`gap` filter, 4%: 0.73) | 2-hop 0.34 ms; PageRank 0.11 s | 0.9974 / 2.2 ms | 7.4 GiB |
| M: DuckDB 2.0, exact scan, embedded | same | 1.0 / 175 ms | 2-hop 1.6 ms; PageRank 0.37 s | 0.999 / 136 ms | 9.9 GiB |
| L: Qdrant alone | EC2 r8g.2xlarge, 52 GB cap | 0.9989 / 7.1 ms (topic filter, 1%: 0.94) | – | 0.9994 / 5.4 ms | 25.1 GiB |
| L: Postgres + pgvector + AGE | same | 0.9961 / 40.8 ms; HNSW build 2.7 h (topic filter: 0.21) | 2-hop 31 ms; shortest path: out of memory | 0.9994 / 287 ms | 52 GiB (cap) |
| L: FalkorDB alone, ArcadeDB, SurrealDB | same | did not finish: FalkorDB out of memory; vector index not built within our time limits | | | |
| L: Qdrant int8 + FalkorDB | same | 0.9987 / 4.0 ms | 2-hop 0.40 ms; PageRank 9.2 s | 1.0 / 58 ms | 30.2 GiB (sum) |
| L spike: Qdrant TurboQuant 2-bit + plain Postgres | 4 GB and 2 CPU per container | 0.998 / 4.9 ms; 313 QPS (8 clients) | 2-hop 4.6 ms; path p50 97 ms | 0.998 / 11 ms | ≤ 4 GB each |
| L spike: LanceDB IVF_PQ + DuckDB file | 4 GB, 2 CPU | 0.994 / 28 ms | 2-hop 8.9 ms | – | 0.4 GB RSS |

Tier sizes:

- **M:** 678,938 claim vectors; 2.6M nodes and 12.5M edges.
- **L:** 6,814,752 paper vectors; 25.9M nodes and 176M citation edges.

The spike rows were scored on 50 to 100 queries with plain id overlap, not tie tolerance. Their machine was an
m7gd.4xlarge for the Qdrant row and an r7gd.2xlarge for the LanceDB row, both with NVMe disk.

**What we chose** ([decision log](wiki/13-Final-Architecture-and-Decision-Log.md)):

- Qdrant with 2-bit quantization (about 4 GB at L) for vectors.
- Postgres plain tables as the system of record for claims and edges.
- A nightly Parquet export to S3, read by DuckDB for graph analysis.

## Repository layout

```
bench/
  export.py        claim tiers: canonical Parquet + exact vector ground truth (`--from DIR` for your own data)
  export_l.py      L tier: OpenAlex paper vectors + citation graph, streamed; graph ground truth included
  synth.py         synthetic source data in the `export.py --from` format (for `mise run smoke`)
  fetch.py         download the published tiers from Hugging Face into data/bench/
  release.py       make a publishable copy of tiers (text columns dropped, big vector files split)
  workloads.py     graph and hybrid reference answers for claim tiers (S, M)
  run.py           harness: fresh container, load, index, query, score; one JSON line per step
  report.py        markdown tables from data/bench/results.jsonl
  common.py        Tier loader, recall/latency scoring, docker stats sampler
  engines/         one adapter per engine (+ combo.py for "vectors in Qdrant, graph elsewhere")
  docker/          compose.yml (one profile per engine, shared caps) and the Postgres+pgvector+AGE image
  queue.sh         run several engines in a row with a wall-clock cap
  aws/             EC2 scripts: main L runs and the three spikes
  s3test.py        spike 1: LanceDB + DuckDB read from S3 vs local disk (M)
  ltest.py         spike 2: LanceDB + DuckDB files in small containers (L)
  qptest.py        spike 3: Qdrant quantization variants + plain Postgres graph + ingest (L)
  RESEARCH.md      engine versions, licences, published baselines
wiki/              the write-up
data/bench/<tier>/ tier files (not in git; see the data contract)
data/bench/*.jsonl results; data/bench/logs/ per-run logs
mise.toml          tool versions (Python, uv), environment and tasks
.env.example       settings for the EC2 scripts and the L export; copy to .env
```

The code expects to sit one level below the repository root (`ROOT = bench/..`). Data goes in
`ROOT/data/bench/`. Dependencies are uv dependency groups in `pyproject.toml`, pinned to the versions that produced
the published results (`duckdb`, `polars` and `numpy` are base dependencies):

| Group | Packages | Used by |
|---|---|---|
| `bench` | `falkordb`, `httpx`, `ladybug`, `lancedb`, `pgvector`, `psycopg[binary]`, `pyarrow`, `qdrant-client`, `redis`, `surrealdb` | everything below |
| `gt` | `torch`, `scipy` | exact ground truth in `export.py` and `export_l.py` (`scipy`: BFS and WCC in `export_l.py`) |
| `data` | `huggingface-hub` | `fetch.py` |

## Requirements

- **Docker** with Compose v2. Buildx is needed for the custom Postgres image, which `docker compose build` makes
  from `docker/postgres/Dockerfile`. Images are pinned in `docker/compose.yml`, and all have arm64 builds.
- **[mise](https://mise.jdx.dev)**, which installs the pinned Python 3.13 and uv 0.13.6 from `mise.toml` and runs
  the tasks below. Without mise, install uv and Python 3.13 yourself and run the `uv run` commands that each task
  wraps (they are listed in `mise.toml`).
- **RAM.** The S and M runs used a 128 GB Apple Silicon laptop, with each engine capped at 12 GB (S) or 16 GB
  (M) and 8 CPUs. The harness itself needs a few GB on top of the cap: it holds a memory map of the vectors and
  the ground truth.
- **Exact ground truth.** `export.py` and `export_l.py` use PyTorch on CUDA or the Apple GPU (MPS) when one is
  available, and the CPU otherwise. We only measured the MPS path:
  - M: 606 s for the whole export, including the exact `similar_to` edges.
  - L: 1,884 s.
  On CPU, S is quick. M's all-pairs `similar_to` pass is 679k × 679k dot products, so expect much longer; we did
  not time it.
- **For L, and for the spikes:** the AWS CLI v2, an S3 bucket, and an EC2 instance profile (see [EC2](#ec2-l-tier)).
  L needs about 28 GB of tier files. `run.py` also writes a 28 GB `vectors.f32.npy` memory map next to them on
  first use.

## Quick start

```bash
mise trust && mise install      # Python 3.13 + uv 0.13.6
mise run setup                  # .venv with every dependency group; mise activates it in this directory
mise run smoke                  # synthetic 6,000-claim tier, Qdrant + Postgres end to end (Docker, a few minutes)
mise run fetch S M              # our published tiers (see "Published data" below), then e.g. `mise run bench qdrant M`
mise tasks                      # everything else
```

`smoke` generates source data with `bench/synth.py`, builds the `SMOKE` tier with `export.py --from`, runs both
engines with a 4 GB cap and prints the report. Its results go to `data/bench/SMOKE/results.jsonl` (via
`BENCH_RESULTS`), so the published `data/bench/results.jsonl` is untouched. Synthetic timings say nothing about
real data; the run only proves the pipeline works on your machine.

Settings for EC2 and the L export are environment variables. Copy `.env.example` to `.env` (gitignored) and mise
loads it for every task.

| Task | Wraps |
|---|---|
| `setup` | `uv sync --group bench --group gt` |
| `fetch <tier>… [--claim-text]` | `bench/fetch.py` |
| `synth <dir>` | `bench/synth.py` |
| `export <tier> --from <dir>` | `bench/export.py` |
| `export:l` | `bench/export_l.py` (inputs from `OA_*`) |
| `workloads <tier>…` | `bench/workloads.py` |
| `bench <engine> <tier> [flags]` | `bench/run.py` |
| `queue <tier> <mem> <engine>…` | `bench/queue.sh` |
| `report [tier]…` | `bench/report.py` |
| `smoke` | the sequence above |
| `release <out> <tier>…` | `bench/release.py` |
| `check` | `python -m compileall bench` |
| `aws:upload`, `aws:launch`, `aws:watch`, `aws:pull` | `bench/aws/*.sh` |

Arguments after the task name go to the script: `mise run bench qdrant M --mem 16g`.

## Published data

Our tiers are on Hugging Face at
[jdgomeza/vector-graph-bench](https://huggingface.co/datasets/jdgomeza/vector-graph-bench), without text:

| Tier | What | Size |
|---|---|---|
| `S` | 56,334 claim vectors, one topic's arXiv papers and their citations | 0.2 GB |
| `M` | 678,938 claim vectors, 2.6M nodes, 12.5M edges | 2.5 GB |
| `Lmini` | 50,000 paper vectors, a small L build for testing the L code paths | 0.2 GB |
| `L` | 6,814,752 OpenAlex paper vectors, 25.9M papers, 176M citations | 28 GB |
| `claim_text` | text of 221,201 S and M claims whose source paper is CC BY, CC BY-SA, CC0 or public domain | 16 MB |

`mise run fetch S M Lmini L` downloads tiers into `data/bench/` and joins split vector files back into one
`vectors.parquet`. Claim text, paper titles, our topic labels and entity names are not in the tiers; no engine
reads them, so every result reproduces without them (we reran Postgres on the published S to check).
`release.py` made the published copy. The dataset card and [Data licences](wiki/16-Data-Licences.md) explain
what was left out and why. Tiers are CC0 1.0; `claim_text` is CC BY-SA 4.0 with its source named on every row.

## Data contract

`common.Tier` reads `data/bench/<tier>/`. Every tier needs the files below. The ids are dense:

- The vector rows are the nodes of one label, called the vector label: `claim` on S and M, `paper` on L. Their
  ids are `0..N-1`, and the row order is the id order.
- Every other node gets a `gid` after those, and gids are unique across labels.

| File | Columns (type) | Notes |
|---|---|---|
| `vectors.parquet` | `id` int64, `key` string, `kind` string, `year` int32, `paper_key` string, `vec` list<float32>[dim] | Unit-normalized; cosine. `kind` is the filter attribute: the claim kind (`finding`, `gap`, …) on S and M, the OpenAlex primary topic id on L. `paper_key` is the owning paper's `key` (on L, the paper itself). |
| `queries.parquet` | `qid` int64 (0..999), `id` int64 | 1,000 indexed vectors used as queries ("items like this one"); seed 42. |
| `gt_knn.parquet` | `qid`, `ids` list<int64>[100], `sims` list<float32>[100] | Exact top-100 by cosine, the query itself included. |
| `gt_filter.parquet` | `qid`, `filter` string, `ids` list<int64>[10], `sims` list[10] | Exact top-10 under each filter in `manifest.filters`. |
| `gt_range.parquet` | `qid`, `t` float64, `n` int64, `ids` list<int64> | Counts at t = 0.65, 0.70 and 0.80; id lists only at 0.80. |
| `gt_hybrid.parquet` | `qid`, `id` int64, `ids` list<int64>, `sims` list<float64> | 200 queries. Up to 10 nearest items (cosine ≥ 0.65, other papers) whose paper neither cites nor is cited by the query's paper. |
| `seeds.parquet` | `kind` string (`khop`/`path`), `a` int64, `b` int64 | 200 start papers with outgoing cites; 200 paper pairs for shortest path (`b` = -1 for `khop`). |
| `nodes/<label>.parquet` | `gid` int64, `key` string, properties | Adapters load only `gid`, plus `kind` and `year` on `claim` and `year` on `paper`. Other columns (`text`, `title`, `topics`) are ignored. |
| `edges/<type>.parquet` | `src`, `dst` int64 gids [+ `src_key`, `dst_key`] [+ `sim` float32] | Sorted by `src, dst`. `similar_to` is undirected, stored once with `src < dst`. L omits the key columns. |
| `gt_graph.json` | `khop2 {seeds, counts}`, `path {pairs, max_hops, lengths}`, `pagerank {top100, scores}`, `wcc {components, largest, singletons}`; claim tiers add `expand {claims, counts}`, `answered`, `independent` | Reference answers. `lengths` holds null when a path is longer than `max_hops` (6). |
| `manifest.json` | `tier`, `dim`, `metric`, `model`, `vectors`, `queries`, `seed`, `filters {name: {kind, year_min, selectivity}}`, `range_mean_hits`, `graph {nodes {label: n}, edges {type: {from, to, n}}}`; L adds `vector_label: "paper"` and `wcc_on: ["paper", "cites"]` | Adapters build their filter predicates from `filters`. `run.py` sizes the graph steps from `graph`. |

The graph workloads assume this schema:

- **Claim tiers (S, M):**
  - Node labels: `claim`, `paper`, `work`, where a work is a cited work outside the set.
  - Edge types: `similar_to` (claim–claim, with `sim`), `has_claim` (paper→claim), `cites` (paper→paper),
    `refs` (paper→work).
  - Optional extra types are loaded too: `responds_to`, `produced_by`, `mentions` → `entity`.
  - `answered` uses claim kinds: open kinds (`future`, `limitation`, `gap`, `question`, `problem`) against
    answer kinds (`finding`, `method`, `model`, `dataset`).
  - `independent` uses `finding`, `refs` and `similar_to` with `sim` ≥ 0.8.
- **Paper tiers (L):** label `paper`, edge type `cites`.

### Bring your own data

1. **Write the files above** for your vectors and graph. Map your items to `claim` (or use `paper` as the vector
   label, as L does), with a `kind` and `year` to filter on. `export.py` shows the assembly:
   - gids;
   - `similar_to` as each item's 10 nearest items in other papers with cosine ≥ 0.65;
   - `cites` and `refs` from reference lists;
   - exact ground truth.

   The easiest route is `export.py --from`: put four Parquet files in one directory and run
   `mise run export <tier> --from <dir>`. The files are:
   - `claims.parquet`: `key`, `paper_key`, `kind`, `year`, `vec` (list<float32>, unit length), optional `text`;
   - `papers.parquet`: `key`, `year`, optional `title`;
   - `refs.parquet`: `paper_key`, `work`, one row per outgoing reference, as an external work id;
   - `paper_work.parquet`: `paper_key`, `work`, the paper's own external ids, so that a reference to one of
     your papers becomes a `cites` edge.

   Our own S and M came from `source_s()` and `source_m()`, which read databases that are not in this
   repository. Write a similar function if you also need the optional extra node and edge types.
2. **Compute the graph and hybrid reference answers:** `mise run workloads <tier>`.
   This applies to claim tiers. `export_l.py` writes `gt_graph.json` and `gt_hybrid.parquet` itself.
3. **Change the filters** in `FILTER_DEFS` (`export.py`) or `filters` (`export_l.py`) to match the selectivities
   that matter to you. Ours were roughly 45%, 5% and 1.4% on claims, and 14%, 1% and 0.2% on L.

### Building L from public OpenAlex data

The L graph is entirely OpenAlex data (CC0), and the vectors contain no text. See
[Data licences](wiki/16-Data-Licences.md) for what we can redistribute. `export_l.py` reads three inputs, by default under
`ROOT/data/openalex/` (override with `OA_VECTORS`, `OA_REFS` and `OA_WORKS`):

| Input | Columns | Ours |
|---|---|---|
| `vectors/*.parquet` | `id` string (OpenAlex work id, `W…`), `title_abstract` list<float32>[1024] | 1,376 files, 6,814,752 works: Qwen3-Embedding-0.6B embeddings of title + abstract |
| `refs/**/*.parquet` | `id` string, `refs` list<string> (cited work ids) | Reference lists of our selected works (176M edges after joining) |
| `works/*_part_*.parquet` | `id`, `primary_topic_id`, `year` (the newest file name wins per id) | Our mirror of the OpenAlex works snapshot |

To rebuild them:

1. Download the works from the public snapshot. No AWS account is needed:

   ```bash
   aws s3 sync s3://openalex/data/parquet/works ./openalex/works --no-sign-request
   ```

   The Parquet copy is about 800 GB; the JSON Lines copy is under `data/jsonl/`.
2. Select your works, and write `id`, `primary_topic.id`, `publication_year` and `referenced_works` (with
   `https://openalex.org/` stripped).
3. Rebuild each abstract from `abstract_inverted_index`. Embed `title + abstract` with
   [Qwen/Qwen3-Embedding-0.6B](https://huggingface.co/Qwen/Qwen3-Embedding-0.6B) at 1024 dimensions.

This repository has no script for the download, selection and embedding steps: our research tool did them. A
rebuild will also not match our vectors exactly, for two reasons. The text formatting before embedding is not
specified here, and later snapshots hold fewer abstracts from publishers that have opted out. We did not measure
the embedding cost, because our vectors already existed.

Then build the tier:

```bash
mise run export:l                                  # ~31 min on our laptop
BENCH_TIER=Lmini BENCH_FILES=10 mise run export:l  # 50k-vector smoke tier
```

## Running locally (S and M)

Get the dependencies and build the tiers (or put your own tier files in `data/bench/<tier>/`):

```bash
mise run setup
mise run export S M          # vectors, graph, exact vector ground truth (our tiers need our private sources)
mise run workloads S M       # graph + hybrid reference answers
```

Run one engine on one tier. Every run starts from an empty volume (`docker compose down -v` first), loads,
indexes, queries and scores, then tears down:

```bash
mise run bench postgres S                          # vector + graph + hybrid
mise run bench qdrant M --mem 16g                  # container cap (default 12g, 8 CPUs)
mise run bench falkordb M --mem 16g --only vector  # one suite
mise run bench postgres S --only load,graph,hybrid # load + index vectors without the vector queries, then graph + hybrid
mise run bench qdrant+falkordb M --mem 16g         # two servers: vectors in Qdrant, graph in FalkorDB
mise run bench postgres S --keep                   # leave the container up to poke at it
CAP=3h mise run queue M 16g postgres falkordb arcadedb surrealdb qdrant   # several in a row, logs in data/bench/logs/
```

`run.py <engine> <tier> [--only vector,graph,hybrid|load,…] [--mem 12g] [--cpus 8] [--keep]`

| Engine name | What runs | Notes |
|---|---|---|
| `postgres` | Postgres 18 + pgvector 1.0.0 + Apache AGE 1.8 (custom image) | Tuning via `PG_SHARED_BUFFERS`, `PG_MWM`, `PG_SHM` in the environment. No PageRank or WCC in AGE. |
| `falkordb` | FalkorDB 6.4.0 | `efRuntime` is fixed at index creation (no ef sweep). No vector prefilter. |
| `arcadedb` | ArcadeDB 26.12.1 | Heap via `ARCADE_HEAP`. PageRank has no edge-type filter, so it is not comparable. |
| `surrealdb` | SurrealDB 4.1.0 (SurrealKV) | No PageRank or WCC. |
| `qdrant` | Qdrant 1.20.4 | Vector only. For hybrid, the citation lookup runs in the client (CSR arrays). |
| `qdrant_int8` | Qdrant with int8 scalar quantization (pinned), originals on disk, rescore ×2 | Usually paired, as `qdrant_int8+falkordb`. |
| `A+B` (`qdrant+falkordb`, `qdrant+postgres`, …) | `engines/combo.py`: vector suite → A, graph suite → B | Hybrid takes two round trips. Peak memory is the sum of both containers. |

Each engine is one Compose profile, and all share the same `MEM` and `CPUS` caps, set by `run.py`. Swap is off
(`memswap_limit` = `mem_limit`), so an engine that does not fit is recorded as out of memory rather than slowed
down. `neo4j` and `memgraph` services exist in `compose.yml`, but they have no adapters.

The containers use dummy local credentials:

- Postgres `postgres`/`bench`
- ArcadeDB `root`/`benchbench`
- SurrealDB `root`/`bench`
- Neo4j `neo4j`/`benchbench`

Their ports are published on high local ports (5xxxx). Do not expose them on a shared network.

### Embedded engines

```bash
mise run bench duckdb M --mem 16g       # DuckDB 2.0: exact vector scan + SQL graph
mise run bench duckdb_int8 M --mem 16g  # int8 copy scanned, float32 rescore
mise run bench lancedb M --mem 16g      # LanceDB 0.42.1 IVF_HNSW_SQ, refine x2 (vector + hybrid)
mise run bench ladybugdb M --mem 16g    # LadybugDB 0.23.1 (Kùzu fork): disk HNSW + Cypher
```

An embedded engine runs inside the capped `bench-embedded` container. That container mounts the repository at
`/work` and installs the `bench` group into a venv volume, untimed. `run.py` re-runs itself inside with
`--inside`. So the cap covers the engine and the runner together. The runner also records `peak_anon`, the
cgroup's anonymous memory without the page cache, as the engine's own memory. Engine data goes in the
`embedded-data` volume, or in `BENCH_SCRATCH` outside the container.

## EC2 (L tier)

L does not fit our laptop's caps. We ran it on Graviton instances in one AWS region:

1. Each run instance self-terminates.
2. It downloads the code and the tier from S3.
3. It runs one setup.
4. It copies `results.jsonl` and its log back to S3 every minute.

No SSH and no inbound ports are needed.

**One-time AWS setup**

- An S3 bucket. The scripts use `s3://<bucket>/<prefix>/bench/{code,data,results,logs,s3test,ltest}/`.
- An IAM role with an instance profile of the same name, allowing `s3:ListBucket` on the bucket and
  `s3:GetObject`/`s3:PutObject` on `<prefix>/bench/*`.
- Local credentials allowing:
  - `ec2:RunInstances`, `ec2:CreateTags`, `ec2:DescribeInstances` and `iam:PassRole` on that role;
  - S3 access to the bucket.
- A default VPC with outbound internet. The instances fetch Docker, uv, images and packages.

**Set the variables in `bench/aws/config.sh`** (`BUCKET` and `ROLE` have no default: put them in `.env`, export
them, or edit the file)

| Variable | Our value | Meaning |
|---|---|---|
| `AWS_REGION` | `us-east-1` | Region for the instances and the bucket (keep them together) |
| `BUCKET` | `<bucket>` | Your bucket |
| `PREFIX` | `<prefix>` (default `db-bench`) | Key prefix; everything goes under `<prefix>/bench/` |
| `ROLE` | `<instance-profile>` | Instance profile name |
| `TIER` | `L` | Tier to upload/run (env override) |
| `INSTANCE_TYPE` | `r8g.2xlarge` | 8 vCPU, 64 GiB, $0.4713/h on demand (2026-12-16); must be arm64 (AL2023 arm64 AMI) |
| `MEM`, `CPUS` | `52g`, `8` | Per-container cap; leaves ~12 GB for the OS and runner |
| `ENGINES` | `postgres falkordb arcadedb surrealdb qdrant qdrant+falkordb qdrant+postgres` | One instance per setup, all launched in parallel |
| `ENGINE_CAP` | `6h` | Wall-clock cap for one setup |
| `MAX_MINUTES` | `420` | Hard power-off (terminate) whatever happens |
| `VOLUME_GB` | `300` | gp3 root volume (6,000 IOPS, 500 MB/s) |
| `SPOT` | `0` | `1` for one-time spot instances |
| `ENGINE_ENV` | `PG_SHARED_BUFFERS=12GB PG_MWM=30GB PG_SHM=32g ARCADE_HEAP=24g` | Engine memory for the 52 GB cap |

**Run**

```bash
TIER=L mise run aws:upload                          # code + pyproject.toml + uv.lock + data/bench/L (sync; ~28 GB the first time)
mise run aws:launch                                 # one instance per setup in $ENGINES (costs money)
ENGINES="qdrant_int8+falkordb" mise run aws:launch  # a single setup
mise run aws:watch                                  # instance states + last lines of each log
mise run aws:watch config.sh 20                     # more lines
mise run aws:pull                                   # merge s3://<bucket>/<prefix>/bench/results/*.jsonl into data/bench/results.jsonl
```

All scripts take an alternative config file as their first argument. `launch.sh` records instance ids in
`bench/aws/.last-instance`, a local file that should not be committed. Smoke-test the L code paths on Lmini
locally before launching (`run.py <engine> Lmini`).

## The three spikes

The main benchmark pointed at "Qdrant + a graph store". Before we committed, we tested two cheaper alternatives:

- Option A: files on S3 or local disk, queried by embedded engines in small containers.
- Option B: Qdrant quantized down to a 4 GB container, next to a plain Postgres.

Each spike is one script plus one self-terminating instance. The instance builds in-region, then times every
query mode in a fresh capped process, after dropping the page cache.

| Spike | Command | Instance (default) | Needs uploaded | What it measures |
|---|---|---|---|---|
| S3 vs local disk, M | `bench/aws/s3test.sh` | `m7g.2xlarge` (`S3T_INSTANCE`), 60 min cap | `TIER=M bench/aws/upload.sh` | LanceDB IVF_HNSW_SQ, IVF_PQ and a 4-bucket fan-out, DuckDB graph file vs Parquet, hybrid; each read from S3 and from gp3; 2 CPU / 4 GB per query process (`systemd-run`) |
| Files at L | `bench/aws/ltest.sh` | `r7gd.2xlarge` with NVMe (`LT_INSTANCE`), 120 min cap | `TIER=L bench/aws/upload.sh` | LanceDB IVF_HNSW_SQ and IVF_PQ plus a DuckDB graph file, pulled from S3 like a new replica, queried in 16, 8 and 4 GB processes |
| Qdrant quantization + Postgres at L | `bench/aws/qptest.sh` | `m7gd.4xlarge` with NVMe (`QP_INSTANCE`), 105 min cap | `TIER=L bench/aws/upload.sh` | Qdrant TurboQuant 4/2-bit, binary 2-bit with 8-bit query, int8 (originals on disk), in 8 and 4 GB containers; Postgres 18 plain `cites` table (no extension); simulated ingest (search → upsert → Postgres transaction) |

Results go to `s3://<bucket>/<prefix>/bench/results/{s3test,ltest,qptest}-<run>.jsonl`. Copy them down by hand,
for example:

```bash
aws s3 cp s3://<bucket>/<prefix>/bench/results/qptest-<run>.jsonl data/bench/qptest.jsonl
```

The Python halves also run on their own:

- `s3test.py`:
  - `s3test.py build OUT`
  - `s3test.py query MODE ROOT QDIR`, with MODE one of `lance_hnsw|lance_pq|lance_fanout|duck_parquet|duck_file|hybrid`
    and ROOT an `s3://` URL or a directory.
- `ltest.py`:
  - `ltest.py build OUT`, `ltest.py build_pq OUT`
  - `ltest.py query MODE ROOT QDIR`, with MODE one of `hnsw|pq|duck|hybrid`.
  - Environment: `LTEST_CACHE_GB`, `LTEST_TIER`, and `LTEST_ROWS` for a smoke test.
- `qptest.py`:
  - `qptest.py qload OUT | pgload | qindex VARIANT | qquery VARIANT OUT | pgquery OUT | ingest OUT`, with VARIANT
    one of `tq4|tq2|bq2a|int8`.
  - It expects Qdrant on `localhost:6333` and Postgres on `localhost:5432` with trust authentication.
  - Environment: `QP_TIER`, and `QP_ROWS` for a smoke test.

## Differences from the code that produced the results

The results in `data/bench/` came from the code as it stood in our research repository. This copy differs only
in ways that do not change what is measured on the published tiers:

- `export.py` gained `--from DIR` (`source_parquet`) for your own data. Our `source_s()` and `source_m()` are kept
  for reference; they read databases that are not included.
- `export_l.py` reads its inputs from `OA_VECTORS`, `OA_REFS` and `OA_WORKS` (same defaults, except the works
  snapshot now defaults to `data/openalex/works`).
- Ground truth uses CUDA when available (before: Apple GPU or CPU only).
- The Qdrant adapter indexes every segment of datasets under 50,000 vectors. Before, a small dataset waited forever
  for an index Qdrant never built. All published tiers have at least 50,000 vectors and ran with the original
  setting.
- Results record `host` as the OS and CPU architecture (`BENCH_HOST` overrides it) instead of the machine name. In
  the published results file the host is reduced to `laptop`, `ec2` or `container` plus the architecture.
- `bench/aws/config.sh` takes the bucket, prefix and instance profile from the environment; `s3test.py` reads
  `AWS_REGION`.
- Database ports are published on 127.0.0.1 only.
- Dependencies are pinned in a new `pyproject.toml` to the versions used for the runs. `mise.toml` pins Python
  3.13 and uv 0.13.6, and the EC2 scripts install that uv version instead of the latest.
- `bench/synth.py`, the `smoke` task and `BENCH_RESULTS` (where result rows go) are new, for testing the pipeline
  without our data. `bench/fetch.py` and `bench/release.py` are new, for the published tiers.

## Reading results

Every measured step appends one JSON line to `data/bench/results.jsonl`. Each line has `engine`, `version`,
`tier`, `workload`, `step`, `mem_limit`, `cpus`, `host`, `at`, plus the step's measurements:

- `recall`, `p50_ms`, `p95_ms`, `p99_ms`, `qps_1`, `qps`;
- `correct`, `timeouts`, `seconds`, `bytes`, `peak_bytes`.

A step that cannot run writes `unsupported`, `crashed`, `failed` or `timeout_s` instead of a number.

```bash
mise run report          # every tier
mise run report M L      # some tiers
```

`report.py` keeps the latest run of each (engine, tier) pair; partial reruns (`--only …`) keep the rows they
did not redo. It prints:

- kNN by ef;
- vector extras: recall@100, 8-thread QPS, the three filters, range search, peak memory, storage;
- graph correctness and latency, and hybrid;
- a "one server vs two" table with each setup's end state (`finished`, `out of memory after …`,
  `time limit after …`).

How to read the numbers:

- Recall is tie-tolerant. Identical claim texts share a vector, so a returned id counts as a hit when its true
  cosine is at least the k-th exact cosine minus 1e-4.
- Latency is sequential, one client, after 50 warm-up queries.
- Peak memory is the `docker stats` peak, which includes the page cache.

The spike files (`s3test.jsonl`, `ltest.jsonl`, `qptest.jsonl`) have one line per mode or variant. The wiki pages
for each spike explain the fields.

## What it costs

| Run | Instance | Time | Cost (on demand, approx.) |
|---|---|---|---|
| L main benchmark: 7 setups in parallel, plus reruns and one int8 run | r8g.2xlarge ($0.4713/h) | up to 7 h each | about $22 in total |
| s3test | m7g.2xlarge (~$0.33/h) | ~8 min | ~$0.05 |
| ltest | r7gd.2xlarge ($0.5443/h) | ~45 min | ~$0.40 |
| qptest | m7gd.4xlarge ($0.8543/h) | ~65 min | ~$0.95 |
| S3 storage for the L tier, the spike files and the code | – | – | ~75 GB, about $1.70 per month |

The total EC2 spend for the study was about $22–23.5, estimated from instance-hours. S and M ran locally at no cloud cost. The largest hidden cost
is time: Postgres took 2.7 hours to build its HNSW index at L on 8 vCPUs.

## Licences

**This repository** (code, wiki, results and logs) is under the [MIT licence](LICENSE).

**Engines** (as recorded in [RESEARCH.md](bench/RESEARCH.md); check before you redistribute images):

| Engine | Licence |
|---|---|
| PostgreSQL | PostgreSQL licence |
| pgvector | PostgreSQL licence |
| Apache AGE | Apache-2.0 |
| Qdrant | Apache-2.0 |
| LanceDB | Apache-2.0 |
| ArcadeDB | Apache-2.0 |
| DuckDB | MIT |
| LadybugDB | MIT |
| FalkorDB | SSPL / AGPL |
| SurrealDB | BSL 1.1 |
| Neo4j Community | GPL-3.0 (compose service only, not benchmarked) |
| Memgraph | BSL 1.1 (compose service only, not benchmarked) |

We preferred permissive licences where results allowed. Our chosen stack (Qdrant, Postgres, DuckDB) is
Apache-2.0, PostgreSQL and MIT.

**Data.** See [Data licences](wiki/16-Data-Licences.md):

- OpenAlex data is CC0, but abstracts may belong to their publishers.
- arXiv metadata is CC0, and each paper has its own licence.
- The Qwen3-Embedding-0.6B model is Apache-2.0.
- The claim texts were written by an LLM from third-party abstracts, so they are not included.
