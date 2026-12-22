# 01 — Use case and requirements

This page explains what we were choosing a database for, and which requirements and constraints came up while
we did it. Most requirements were not written down at the start. They came up as questions during the week, and
each one changed what we measured next. The page collects them in one place and shows where each came from.

Previous: [Home](Home.md) · Next: [Data inventory and tiers](02-Data-Inventory-and-Tiers.md)

---

## 1. The product

Our research tool reads scientific papers from arXiv and OpenAlex and does four things with them.

1. **It extracts claims.** An LLM reads each paper and writes down its claims, one row per claim. Each claim has
   a *kind*: finding, aim, method, problem, gap, review, model, future work, hypothesis, limitation, dataset, and
   a few rarer kinds. It also carries a quote with its position in the source text and a JSON evidence field.
   Provenance is stamped on every row: prompt version, model, harness version and a config hash. The claim store
   held 678,938 claims from 139,310 papers when we started (see [Data inventory](02-Data-Inventory-and-Tiers.md)).
2. **It embeds them.** Each claim text is turned into a 1024-dimension vector with Qwen3-Embedding-0.6B. Paper
   titles and abstracts are embedded the same way: 1.62M arXiv papers and 6.81M OpenAlex papers.
3. **It links similar claims.** A `similar_to` edge joins each claim to its 10 nearest claims in *other* papers
   whose cosine similarity is at least 0.65. Pairs from the same paper are skipped, and the edge is undirected.
   The LLM also extracts relations between claims: `responds_to` (85,430 edges) and `produced_by` (131,589 edges).
4. **It links papers.** Papers cite papers (`cites`, taken from OpenAlex reference lists), papers have claims
   (`has_claim`), and papers mention entities (`mentions`).

The result is a property graph of papers, claims, cited works and entities, with a vector on every claim. It is
used by LLM-driven workflows and by a UI.

### The prototype we already had

Before this benchmark, the graph lived in DuckDB. One topic (electrochemistry) had been built into a DuckPGQ
property graph by a script, `graph.py`. DuckPGQ is a DuckDB extension that adds SQL/PGQ graph pattern matching.
The script answered a handful of named questions over that graph:

| Pattern | Question it answers |
|---|---|
| `answered` | Which open questions (future work, limitation, gap, question, problem) have a similar claim in a *later* paper that looks like an answer (finding, method, model, dataset)? |
| `tested` | Which hypotheses have a similar finding? |
| `bridges` | Which claims connect three or more themes other than their own (edges with similarity ≥ 0.75)? |
| `independent` | Which near-identical findings (similarity ≥ 0.8) come from papers that neither cite each other nor share a reference, so they may have been reached independently? |
| `consensus` | Which findings are restated by the most other papers (similarity ≥ 0.75)? |

Two of these, `answered` and `independent`, became benchmark workloads, so every engine had to answer the
same questions the prototype already answered (see [Methodology](03-Benchmark-Methodology.md)). The benchmark
versions keep the graph shape of each pattern but drop the prototype's quality filters (hub claims with 30 or more
neighbours, audit flags, validation boilerplate), which are text checks rather than graph work.

The prototype had a practical problem that helped start the study. `graph.py` was pinned to DuckDB 1.5.6 for
DuckPGQ, but the main project database had been written by DuckDB 2.0. DuckDB 1.5.6 refused to open it
("Trying to read a database file with version number 69, but we can only read versions between 64 and 68").
DuckPGQ therefore only worked on a separate per-topic file, and that alone was a reason to look at other engines.

---

## 2. How it started

On 2026-12-16 we asked the agent (Claude Code) a broad question:

> "help me review what kind of data are we hosting and where. i know we have a lot of data in duckdb and i want
> to test other databases. I want to test vector databases and graph databases and i think we can create a good
> mini benchmark with all the vectors and nodes-edges we have"

The agent first took an inventory ([Data inventory](02-Data-Inventory-and-Tiers.md)). It then proposed size tiers
cut from our own data, a set of vector, graph and hybrid workloads taken from what the pipeline already does, and
an engine-agnostic export with exact reference answers. We replied:

> "this sounds good, let's try using docker for S and M. then aws ec2 for the large. please use some subagents to
> fetch latest versions and some initial benchmarks so we have a baseline (how many vectors and how big the
> instance was, etc). I like the docker memory limit. I think postgres and falkirdb could handle both, the vectors
> and the graph so running the benchmark for similarity search & graph on them too would be interesting. There is
> also ArcadeDB, and SurrealDB"

That message set the first round of requirements: Docker with memory limits for the small tiers, EC2 for the large
one, research into published baselines, and engines that do vectors and graphs in one server.

---

## 3. What the product asks of a database

The agent turned the pipeline's real operations into benchmark questions. The table shows how each workload
maps to the product. Exact definitions are in [Methodology](03-Benchmark-Methodology.md).

| Product operation | Benchmark workload |
|---|---|
| "Claims like this one", the core lookup, also used to build `similar_to` | kNN (k nearest neighbours) search, k=10 and k=100 |
| Topic cut-offs and `similar_to` thresholds ("everything with similarity ≥ t") | Range (threshold) search |
| "Similar findings", "similar gaps since 2024", "similar papers in this topic" | Filtered kNN at three selectivities |
| Following citations from a paper | 2-hop citation neighbourhood |
| "How are these two papers connected?" | Shortest citation path, up to 6 hops |
| "What do the papers behind similar claims cite?" | 3-hop mixed expansion (claim → similar claim → its paper → cited papers) |
| The prototype's named patterns | `answered` and `independent`, whole-graph counts |
| Batch analysis of the whole graph | PageRank on citations, weakly connected components (WCC) |
| "Similar claims whose papers don't cite each other" (independent confirmation; on papers, a missing-citation candidate) | Hybrid query: vector search plus a graph exclusion |

A *hybrid query* here means one question that needs both the vector index and the graph: find the nearest
claims, then drop those whose papers are linked by a citation.

---

## 4. Future plans that shaped the requirements

Three plans for the product came up during the week. Each one changed what "fits our use case" meant.

### 4.1 A richer graph: clusters and reasoned connections

On 2026-12-18 we asked:

> "the graph db would help me to, once i find clusters of similar claims/nodes, then i can create special
> connections between them (after applying reasoning to them). i am anticipating this wouls create a way more
> complicated grpah than what we have right now. do you think we could handle that wihtout a graph db? what other
> graphdbs are there with a better licence?"

The agent's answer was an estimate, not a measurement. Reasoned connections come from LLM passes, so their number
is limited by what we can afford to run. Even a very large pass would add a few million edges, while the citation
graph already has 176M. So the graph would mostly get *richer* (more node and edge types, properties such as
confidence, rationale, model and prompt version) rather than much *bigger*. It suggested modelling each cluster as
its own node linked to its members, instead of linking every pair of members.

### 4.2 Queries sit behind an LLM

A few minutes later we added the latency budget that shaped the rest of the study:

> "i like the duckdb approach of storing the data in parquet. given that these queries will be behind an LLM, if a
> graph query takes a couple of seconds, it won't make any difference to the user."

This changed the question from "which engine is fastest" to "which setup answers correctly within seconds, on a
small machine, with the least to operate". It is why embedded, file-based engines (DuckDB, LanceDB, LadybugDB)
were added on 2026-12-18 (see [Engines and harness](04-Engines-and-Harness.md) and
[Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md)).

### 4.3 Live writes from users, not only batch

On 2026-12-21 the write path entered the picture:

> "The updates would come from a user driven parsing of papers and those could be multiple claims from multiple
> documents during the day, not necesarily batch only"

> "i think one use case is that after the service embedd a claim, it would most likely search for similar/closer
> ones, so, controlling when it becomes queriable seems tricky"

> "ok, do you think the extra complexity payback vs running small qdrant nodes? the writer path would be very simple
> if we use qdrant. i am worried about what could go wrong with the queue and the ingest worker. (btw, we will be
> adding now a proper queue service)"

So a claim written by the ingest service must be searchable by that same service right away (read-your-writes),
several documents can arrive during the day, and a queue sits in front of the writer. This moved the decision
away from read-only file replicas (see [Write path and ingest](11-Write-Path-and-Ingest.md)).

### 4.4 Workflows and a UI, scaled to zero

When the final stack was agreed on 2026-12-21, we described how it would run:

> "ok, qdrant + postgres and duckdb for the graph analysis sounds great. i ran this for workflows and some UI, so i
> could even get qdrant to scale to zero easily (if running in k8s, i would just save the volume)"

Traffic comes from workflows and a UI, not from a high-volume public API. A setup that can stop when idle and
restart quickly from its own disk volume is a good fit. Cold start therefore became a requirement, and it was
measured (see [Qdrant quantization and Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

### 4.5 Growth

The data we already hold sets the expected growth. The claim store covers 139,310 papers today. The paper corpus
we have already embedded is 6.81M OpenAlex papers with a 176M-edge citation graph. The full OpenAlex mirror we keep
has 143M works and 1.82B citation edges. On 2026-12-21 we stated the goal for growth:

> "I want to be able to start small, but with high scalability."

The tiers in [Data inventory](02-Data-Inventory-and-Tiers.md) follow this ladder, and that page lists the growth
estimates we made along the way, with what later measurements showed.

---

## 5. Requirements and constraints

Each row names where the requirement came from and what it changed. Quotes are our own messages from the session.
Dates are local (2026-12-16 to 2026-12-21).

| # | Requirement | Where it came from | What it changed |
|---|---|---|---|
| R1 | **Use our own data, with exact reference answers.** | First message (2026-12-16): "a good mini benchmark with all the vectors and nodes-edges we have". | An engine-agnostic export with exact ground truth computed once on the GPU; every engine is scored against it ([Methodology](03-Benchmark-Methodology.md)). |
| R2 | **Test engines that do vectors and graphs in one server.** | "I think postgres and falkirdb could handle both … There is also ArcadeDB, and SurrealDB" (2026-12-16). | Postgres (pgvector + Apache AGE), FalkorDB, ArcadeDB and SurrealDB each run the vector, graph and hybrid suites. |
| R3 | **Include a dedicated vector database.** | "before that, please add qdrant to the test" (2026-12-16). | Qdrant adapter; its hybrid query does the citation lookup in the client. |
| R4 | **Compare one server with two.** | "use qdrant and falkor/postgres - i want to measure how much resources, fast and easy would be to run two servers compared to just using a single one" (2026-12-16). | Two-server setups `qdrant+falkordb` and `qdrant+postgres`; memory is the peak of both containers together. |
| R5 | **Docker with memory limits for S and M; EC2 for L.** | Second message (2026-12-16). | Every engine runs alone in a fresh container with a memory cap equal to its swap cap ([Methodology](03-Benchmark-Methodology.md)). |
| R6 | **A realistically constrained machine, not a big VM.** | "the total data is 26Gb and we will need 128Gb of memory? do we have reason to believe that? I would rather make the test on a constrained machine i would realistically use for this use case" (2026-12-16). | The L instance went from 128 GiB to 64 GiB (r8g.2xlarge, 8 vCPU) with a 52 GB cap and no swap. An out-of-memory failure counts as a result ([Sizing L](06-Sizing-L-Constrained-Machines.md)). |
| R7 | **Seconds are acceptable for graph queries.** | "these queries will be behind an LLM, if a graph query takes a couple of seconds, it won't make any difference" (2026-12-18). | Plain SQL and embedded engines became serious candidates; speed stopped being the main criterion. |
| R8 | **Prefer permissive licences.** | "i am hesitant to test neo4j due to the strict license" and "what other graphdbs are there with a better licence?" (2026-12-18); "not sure about the license, lancedb enterprise seems to be closed source" (2026-12-21). | Neo4j (GPLv3) and Memgraph (BSL 1.1) were never run. FalkorDB was dropped from the final choice partly because it is SSPL/AGPL. The final stack is Apache 2.0, PostgreSQL and MIT licensed (see the table below). |
| R9 | **Keep data as columnar files (parquet, DuckDB).** | "i like the duckdb approach of storing the data in parquet" (2026-12-18). | DuckDB, LanceDB and LadybugDB were added at M. A file-based architecture was tested on S3 ([Serverless files and S3](09-Serverless-Files-Architecture-and-S3-Spike.md), [LanceDB + DuckDB at L](10-Spike-LanceDB-DuckDB-Files-at-L.md)). Parquet stays in the final design as the nightly export for graph analysis. |
| R10 | **Start small, scale out later.** | "I want to be able to start small, but with high scalability. that aws sample architecture seems like a promissing choice" (2026-12-21). | The S3 spike, the L file spike, and the sizing of single small containers (2 CPUs, 4–16 GB). |
| R11 | **Live writes, with read-your-writes for the ingest service.** | The three write-path messages quoted in §4.3 (2026-12-21). | Write-path analysis and a simulated ingest at L ([Write path](11-Write-Path-and-Ingest.md)). |
| R12 | **Simple to operate.** | "the writer path would be very simple if we use qdrant. i am worried about what could go wrong with the queue and the ingest worker" (2026-12-21). | Fewer moving parts outweighed the lower memory of a file-based design. |
| R13 | **Scale to zero for workflows and a UI.** | Final message (2026-12-21), §4.4. | Cold start from a stopped container was measured: Qdrant ready in 5.3 s with a first query of about 57 ms at L, on local NVMe after a page-cache drop. |
| R14 | **Memory-bounded tooling.** | An earlier RAM and swap blow-up on this project, recorded in the agent's project memory before this study. | Exports stream vectors file by file. The runner memory-maps vectors instead of loading 28 GB. Adapters load the 176M-edge graph in slices. |
| R15 | **Spending needs explicit approval.** | Standing rule for the session: EC2 launches and S3 uploads cost money and are outward-facing. | Every EC2 run was proposed with instance type, hourly price and a worst-case cost, and launched only after a yes. Instances terminate themselves after a hard time limit. |

### What we were not optimising for

- **Peak throughput on a large machine.** Published benchmarks already answer that, on hardware we would not buy
  for this ([Methodology §1](03-Benchmark-Methodology.md#1-why-we-built-our-own-benchmark)).
- **Billion-vector scale.** The agent noted on 2026-12-21: "You're at 0.7M claims (M) and 6.8M papers (L)".
- **A distributed graph.** Sharding a graph turns every hop into a network call. The sizes we measured fit one
  machine, so the plan is replicas if query load grows, not shards.

---

## 6. Licences of the engines we considered

Licensing was a requirement in its own right (R8). This table is from the research at the start
(`bench/RESEARCH.md`, checked 2026-12-16) plus later checks during the session. Before ruling FalkorDB out, the agent
re-read its licence file on 2026-12-21: it is dual-licensed, SSPL-1.0 or AGPL-3.0-only, at the user's choice.
The agent noted that either one is stricter than the Neo4j GPLv3 we had wanted to avoid.

| Engine | Licence | Status in this study |
|---|---|---|
| PostgreSQL, pgvector | PostgreSQL licence | Run at S, M, L. Plain Postgres tables are in the final stack. |
| Apache AGE (Postgres graph extension) | Apache 2.0 | Run at S, M, L; not used in the final stack. |
| Qdrant | Apache 2.0 (cluster mode included; only resharding is Cloud-only) | Run at S, M, L; in the final stack. |
| DuckDB | MIT | Run at M; in the final stack for graph analysis over parquet. |
| LanceDB / Lance format | Apache 2.0 (LanceDB Enterprise is closed) | Run at M, on S3, and at L. |
| LadybugDB (Kùzu fork) | MIT | Run at M. |
| ArcadeDB | Apache 2.0 | Run at S, M, L. |
| FalkorDB | SSPL-1.0 or AGPL-3.0-only | Run at S, M, L. Ruled out of the final stack. |
| SurrealDB | BSL 1.1 | Run at S, M, L. |
| Neo4j Community | GPLv3 | Not run, for licence reasons. |
| Memgraph | BSL 1.1 | Not run, for licence reasons. |
| Milvus, FAISS, DuckDB VSS | Apache 2.0 / MIT / MIT | Listed as baselines; not run. LanceDB and exact DuckDB covered the embedded baselines. |
| pgvectorscale, VectorChord | PostgreSQL / AGPL or ELv2 | Researched only. |

Kùzu, the original of LadybugDB, was archived on 2025-10-10 at v0.11.3 after its company was acquired. The
research agents found this, and it is why the fork was the graph candidate we tested.

---

## 7. Timeline of the requirements

| Local date | What we asked or stated | Result |
|---|---|---|
| 2026-12-16 | Inventory the data; build a mini benchmark of vector and graph databases. | Inventory, tier plan, workload plan. |
| 2026-12-16 | Docker with memory caps for S/M, EC2 for L; research baselines; test Postgres, FalkorDB, ArcadeDB, SurrealDB. | Exports, harness, four adapters, `RESEARCH.md`. |
| 2026-12-16 | Add Qdrant; compare two servers with one. | Qdrant and the two-server setups. |
| 2026-12-16 | "we will need 128Gb of memory? do we have reason to believe that?" | L moved to a 64 GiB machine with a 52 GB cap. |
| 2026-12-17 | "sounds good, let's start, go ahead" | L benchmark on EC2 ([L tier on EC2](07-L-Tier-on-EC2.md)). |
| 2026-12-17 | "so far, what are the viable solutions?" | First shortlist. |
| 2026-12-18 | Add Qdrant int8 with FalkorDB; Neo4j or not; FalkorDB quantization; clusters and reasoned links; seconds are fine behind an LLM. | Quantized run at L; licence filter; embedded engines at M. |
| 2026-12-21 | How a DuckDB + LanceDB architecture would run; what uses memory; how to scale out; licences; "start small, but with high scalability". | S3 spike at M ([page 09](09-Serverless-Files-Architecture-and-S3-Spike.md)). |
| 2026-12-21 | Viable options and trade-offs; file option at L; live writes during the day. | L file spike ([page 10](10-Spike-LanceDB-DuckDB-Files-at-L.md)) and write-path analysis ([page 11](11-Write-Path-and-Ingest.md)). |
| 2026-12-21 | Lower-memory Qdrant quantizations; controlling Postgres memory. | Qdrant quantization and plain-Postgres spike at L ([page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)). |
| 2026-12-21 | Qdrant + Postgres, DuckDB for graph analysis, scale to zero on Kubernetes. | Final decision ([page 13](13-Final-Architecture-and-Decision-Log.md)). |

---

## 8. What we would revisit

- **The reasoned-connection layer is an estimate.** "A few million edges" was the agent's reasoning, not a
  measurement. The agent proposed building a synthetic reasoned layer on M to test it; that test was not run.
- **The latency budget was stated for graph queries behind an LLM.** A UI may need tighter numbers for its own
  calls. Cold start from network storage instead of local NVMe was not measured.

---

## Sources

- Repository: `bench/RESEARCH.md`, `README.md`, `bench/export.py` (similar_to rule, filters), `bench/workloads.py` (pattern definitions), `graph.py` (prototype patterns, as read during the session), `data/bench/M/manifest.json`.
- Saved findings: `memories.md` (entries `db-bench`, `db-bench-sizing`, `db-stack-decision`).
- Transcript phases: phase 1 (first two messages, inventory, plan, prototype patterns, DuckDB version error), phase 2 (Qdrant request, two-server request, 128 GB question), phase 4 (Neo4j and licence questions, reasoned-connection estimate, LLM latency budget), phase 5 (licence table, scaling question, "start small"), phase 6 (write-path messages, FalkorDB licence file, scale remarks), phase 7 (final stack message, cold-start numbers).
