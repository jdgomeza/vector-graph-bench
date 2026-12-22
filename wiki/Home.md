# Choosing a vector + graph stack from our own measurements

This wiki records how we chose the databases for a research tool. The tool extracts claims from scientific
papers, embeds them, and links similar claims and citations into a graph. LLM-driven workflows and a UI then
query that graph.

We did not pick the stack from published benchmarks. Over six days (2026-12-16 to 2026-12-21) we worked with
Claude Code, an AI coding agent, to run the study ourselves:
- profiled our own data;
- cut it into tiers that match where we are and where we expect to grow;
- ran the same questions against twelve engine setups under hard memory caps;
- ran three architectural spikes on small EC2 machines to test the designs still in the running.

The pages follow the order in which things happened, including wrong turns, out-of-memory crashes and bugs
in our own harness. That is the part we most wanted to show: how an architecture was narrowed down by
measurement, one question at a time.

## The answer we reached

| Layer | Choice | Measured at L (6.8M vectors, 176M citation edges) |
|---|---|---|
| Vectors | Qdrant 1.20, TurboQuant 2-bit (or binary 2-bit with 8-bit queries), full vectors on disk | 4 GB container: kNN 4.9 ms p50, recall@10 0.998, 2.5 GB of its own memory, ready 5.3 s after a cold start |
| System of record | Postgres 18, plain tables for claims and edges (no graph extension) | 4 GB container: 2-hop 4.6 ms, shortest path 97 ms p50, peak 2.1 GB, mostly file cache |
| Graph analysis | DuckDB over a nightly parquet export to S3 | 2-hop 8.9 ms in 4 GB; whole-graph algorithms run offline |
| Writes | Queue + ingest worker: search, upsert, edges in one Postgres transaction | Every claim was searchable right after its write (2,000/2,000) |

The whole study cost about $22–23.5 of EC2 time, estimated from instance-hours (see
[Costs](15-Costs-Timeline-and-Lessons.md)). The decision and its trade-offs are on
[Final architecture](13-Final-Architecture-and-Decision-Log.md).

## How the study unfolded

1. **[Use case and requirements](01-Use-Case-and-Requirements.md):** what the tool does and why graph queries
   can take seconds but vector search cannot. Also the constraints we set: permissive licences, small machines,
   room to grow.
2. **[Data inventory and tiers](02-Data-Inventory-and-Tiers.md):** what we already hosted, and the S / M / L tiers
   cut from it (56k claims, 679k claims, 6.8M papers with 176M citations), with exact ground truth.
3. **[Benchmark methodology](03-Benchmark-Methodology.md):** the workloads (kNN, filtered, range, hybrid,
   k-hop, paths, PageRank, WCC), scoring, memory caps, and why published numbers were not enough.
4. **[Engines and harness](04-Engines-and-Harness.md):** Postgres (pgvector + AGE), FalkorDB, ArcadeDB, SurrealDB,
   Qdrant and the two-server combinations, plus every engine quirk that changed a result.
5. **[Results at S and M](05-Results-S-and-M.md):** the laptop runs in memory-capped Docker containers.
6. **[Sizing L on constrained machines](06-Sizing-L-Constrained-Machines.md):** "the data is 26 GB, do we really
   need 128 GB of RAM?" We halved the machine.
7. **[L tier on EC2](07-L-Tier-on-EC2.md):** 16 launches on a 64 GiB machine, the AGE cache bug, and Qdrant alone
   coming out ahead.
8. **[Quantization, licences and embedded engines](08-Quantization-Licences-and-Embedded-Engines.md):**
   - Qdrant int8 with FalkorDB.
   - Why we did not test Neo4j.
   - Whether we need a graph database at all.
   - DuckDB, LanceDB and LadybugDB at M.
9. **[Serverless files and the S3 spike](09-Serverless-Files-Architecture-and-S3-Spike.md):** what "no server"
   means, what uses memory, and LanceDB/DuckDB querying straight from S3.
10. **[Spike: LanceDB + DuckDB files at L](10-Spike-LanceDB-DuckDB-Files-at-L.md):** IVF-PQ fits in 4 GB at 28 ms.
    HNSW-SQ needs about 16 GB.
11. **[Write path and ingest](11-Write-Path-and-Ingest.md):** writes arrive all day and every new claim
    immediately searches for its neighbours. This made a file-based design costly.
12. **[Spike: Qdrant quantization + Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md):** four
    quantization variants in 8 and 4 GB, plain Postgres graph tables, and the ingest loop.
13. **[Final architecture and decision log](13-Final-Architecture-and-Decision-Log.md):** the stack, how it runs
    on Kubernetes with scale-to-zero, and all 26 decisions with their evidence.
14. **[How we worked with Claude Code](14-How-We-Worked-With-Claude-Code.md):** the conversational loop,
    research subagents, approval gates on paid runs, smoke tests, and the bugs caught along the way.
15. **[Costs, timeline and lessons](15-Costs-Timeline-and-Lessons.md)**
16. **[Data licences](16-Data-Licences.md):** what of our data can be published, and what cannot.

## About the sources

Each page ends with its sources: files in this repository (code, `data/bench/*.jsonl` results, logs, manifests)
and phases of the working session's transcript, which is not published:

1. data inventory, plan, published-baseline research, harness and first S runs;
2. two-server setups, M runs and the sizing question;
3. the L runs on EC2;
4. Qdrant int8, the Neo4j and licence question, embedded engines at M;
5. the serverless-files questions and the S3 spike;
6. the options, the LanceDB/DuckDB spike at L, the write path and the Qdrant/Postgres spike;
7. the decision and this write-up.

Numbers in the pages come from the results files where they exist. Figures that came only from the session
(for example, local probes whose scripts were not kept) are labelled as such.

## Reproducing it

The [README](../README.md) explains how to run the harness on your own data, or on an L tier rebuilt from public
OpenAlex data. It also covers the EC2 scripts and the three spikes.
