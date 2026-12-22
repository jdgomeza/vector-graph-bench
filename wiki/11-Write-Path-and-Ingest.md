# 11. Write path and ingest

> Date: 2026-12-21. Previous page: [Spike: LanceDB + DuckDB files at L](10-Spike-LanceDB-DuckDB-Files-at-L.md).
> Next: [Spike: Qdrant quantization and Postgres at L](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).

Up to this point the benchmark had measured reads: kNN, filters, graph traversals, hybrid queries. The file
design (option A, LanceDB + DuckDB files pulled from S3) had been described as "batch writes: rebuild the files
and publish them". This page is the discussion that tested that assumption against how our research tool
actually writes data, and that changed the architecture. Most of it is design reasoning backed by product
documentation, not measurement. The one measured part, the ingest loop, is in section 6.

Terms:
- **Read-your-writes**: after a write returns, the same client's next read sees it.
- **Upsert**: insert, or replace if the key already exists.
- **Idempotent**: running the same write twice leaves the same state as running it once.
- **Dead-letter queue (DLQ)**: where a queue parks a message that keeps failing, so it stops blocking others.
- **Redelivery**: the queue hands a message out again when the worker did not acknowledge it (crash, timeout).

## 1. The trigger: writes are not batch

When the user approved the option-A spike at L, they added:

> *"after you start let's talk about the write options. The updates would come from a user driven parsing of
> papers and those could be multiple claims from multiple documents during the day, not necesarily batch only"*

So: users trigger paper parsing during the day; each parsed document yields several claims; claims are embedded
and linked. Writes are small, frequent and user-driven.

### What the documentation said (not measured)
Claude Code checked the current LanceDB and DuckLake docs (via Context7) before answering:
- **LanceDB**: rows appended to a table are searchable straight away. Until the next `optimize()` they sit
  outside the vector index and are brute-force scanned. `optimize()` compacts files and folds new rows into the
  index. Lance writes new files and never changes old ones. Concurrency is optimistic: concurrent appends are
  compatible, but applications must handle failed commits. For concurrent writers on S3 the docs still show a
  DynamoDB-backed commit mode (`s3+ddb://`). An embedded table handle does not pick up another process's writes
  unless `read_consistency_interval` is set or the handle is refreshed (`checkout_latest()`).
- **DuckDB file**: one writer per file, and the file changes in place, so a replica cannot copy "only the
  changes".
- **DuckLake** (MIT): parquet data files on S3 plus a catalog database (Postgres). Multiple writers; on a
  snapshot-id conflict DuckLake retries automatically when the changes don't logically conflict (two inserts into
  the same table don't). Small inserts can be "inlined" into the catalog instead of creating tiny parquet files.

## 2. Three write designs (W1, W2, W3)

The answer, given while the L spike was still running:

| | **W1. One writer service + "today" layer** | **W2. DuckLake for edges** | **W3. Server database for live writes (option C)** |
|---|---|---|---|
| How it works | The parsing pipeline sends each document's claims and edges to one small writer (queue or HTTP). The writer appends to the Lance table on S3 and to a table of new edges. Replicas pick up new files every 30–60 s. Overnight a job compacts the day into the indexed base and rebuilds `graph.duckdb`. | Edges and claim metadata go in DuckLake (parquet on S3 + Postgres catalog). Any parsing worker writes directly; small inserts are kept in Postgres; readers see each new commit. Vectors stay in Lance, as in W1. | Qdrant, plus a graph engine, takes inserts directly. |
| Delay before others see new claims | 30–60 s, or immediately if the API also reads the small "today" layer | Seconds | Immediate |
| Concurrent writers | One, so no conflicts | Many; conflicts retried automatically, appends don't conflict | Many |
| Re-parsing a paper | Delete and re-insert by paper, through the writer | `DELETE` / `INSERT` in a transaction | Upsert |
| Extra infrastructure | One small writer process and a nightly job | Postgres for the catalog | A database server running all the time, RAM sized for the index |
| Licences | MIT / Apache | MIT / Apache + PostgreSQL | Qdrant Apache 2.0; FalkorDB SSPL/AGPL |

The first recommendation was **W1**: everything stays as files, a single writer never deals with concurrent
commits on S3, and people parsing papers produce far fewer writes than one writer can handle. W2 if several
independent services must write or cross-table transactions are needed. W3 only for sub-second visibility on
every query.

It also said plainly what was **not measured**: how searches slow down as unindexed rows grow, how many bytes a
replica copies after a day of writes and after `optimize()`, and how long `optimize()` takes at L. A rough claim
in that answer, "a few thousand claims a day scan in about a millisecond", was an estimate, never measured.

Four questions were put back to the user to decide between W1 and W2: must the user who parsed a paper see its
claims in their next LLM query; how many claims a day; does re-parsing replace earlier claims; are the reasoned
connections created at parse time or later.

## 3. The requirement that changed the design: search right after write

The user answered with the use case that mattered:

> *"i think one use case is that after the service embedd a claim, it would most likely search for
> similar/closer ones, so, controlling when it becomes queriable seems tricky"*

Whatever writes a claim must be able to search it straight away, and other claims written moments earlier must be
included in that search. With a separate writer and replicas that refresh every 30–60 s, a claim is invisible to
the replicas for up to a minute.

### The ingest loop design (W1 adapted)
W1 still works if the **writer is also the service that runs that search**. The proposed loop:

```
queue of parsed documents ──► ingest worker (the only writer)
   1. embed the document's claims
   2. search similar = indexed base (local copy) + today's unindexed rows + this batch's other claims (in memory)
   3. decide links: similar_to, reasoned connections, ...
   4. append claims, vectors and edges in one commit, then publish the new files to S3
   5. take the next document
```

The reasoning:
- **Read-your-writes for free**: per the LanceDB docs, a table handle sees its own committed writes, and the worker
  searches through the same handle it writes with.
- **Two documents parsed at the same moment still find each other**, because one worker handles documents one after
  another: document B's search runs after A's claims are committed. With several writers, two near-duplicate
  claims written in the same second could each miss the other, needing a clean-up pass. This was the strongest
  argument for a single writer over DuckLake's many writers.
- **Claims within a document** are compared in memory (numpy) before anything is written.
- **Throughput** (estimate): one indexed search per claim, about 5–10 ms locally based on the M runs, plus one
  commit; far more than human-driven parsing produces. Embedding would be the slow step.

A write-path test was proposed (append batches, search after each, time `optimize()` at L, about $0.50) but held
until the L spike showed whether the base index even fit a small container.

## 4. "Does the extra complexity pay back vs small Qdrant nodes?"

The user's next message reframed the question:

> *"ok, do you think the extra complexity payback vs running small qdrant nodes? the writer path would be very
> simple if we use qdrant. i am worried about what could go wrong with the queue and the ingest worker. (btw, we
> will be adding now a proper queue service)"*

Claude Code checked Qdrant's docs (Context7) on write visibility and clustering, then answered **yes, use Qdrant
for the live claim vectors**. The key part of the answer was separating failure modes that come with *any* queue
from those that only exist because of the file design:

| Failure | Both designs (comes with the queue) | File design only (code we would write and own) |
|---|---|---|
| A message is delivered twice or retried | Writes must be idempotent: use the claim id as the key and upsert | – |
| A worker crashes mid-document | The queue redelivers; idempotent writes make that safe | A Lance commit is atomic, but the publish to S3 could be half done |
| A message that always fails | Dead-letter queue | – |
| Two documents ingested at once with near-duplicate claims | Each can miss the other. Fix with one consumer per topic, or a periodic clean-up pass | Same |
| Replicas see an inconsistent copy | – | S3 publish and replica sync need a two-step protocol (data files first, then the version file) |
| Nightly `optimize()` and graph rebuild fail or overlap with writes | – | Our job, our retries, our monitoring |
| Searches slow down as unindexed rows pile up | – | Needs tuning and alerts |
| The single writer is a bottleneck or goes down | – | Writes wait in the queue: delayed, not lost |

**The left column is work we will do with any database once the queue exists. Qdrant removes the right column.**

What Qdrant offers on the write side (from Qdrant's docs, not measured at this point):
- An upsert with `wait=true` returns after the point is applied and visible to search (the Python client's
  default). Updates are applied in order through a write-ahead log, so a search straight after the write finds it.
- Several workers can write at once; no single-writer rule to enforce.
- High availability needs **at least 3 nodes**: Raft consensus covers cluster metadata (collections, topology),
  and a majority must agree. Point writes do not go through Raft and are not atomic across replicas; a write
  consistency factor sets how many replicas must confirm, and a short write returns an error to retry (which the
  queue handles). Reads default to consistency `1`.
- Sharding is in the open-source version; only automatic resharding is Cloud-only. Licence Apache 2.0.

What the file design still offered, and why it mattered less here:
- **Scale to zero with S3 as the live source of truth**: valuable for rare, spiky traffic; a claim service that is
  always ingesting doesn't need it. (The user later pointed out Qdrant can also scale to zero on Kubernetes by
  keeping its volume; see [page 13](13-Final-Architecture-and-Decision-Log.md).)
- **Billion-vector scale**: the AWS article's case. We are at 0.68M claims (M) and 6.8M papers (L).
- **Lower RAM**: "probably not much lower", the answer said at the time. The L spike that finished minutes later
  showed LanceDB IVF_PQ at 0.4 GB, so this was the open point the next spike had to settle.

### The graph is the open part
The ingest worker also writes edges live (`similar_to` and the reasoned connections), which Qdrant can't store or
traverse. Options:
1. **Postgres with plain tables (no AGE) as the system of record** for claims, papers and edges: live writes,
   transactions, `WITH RECURSIVE` traversals. A nightly parquet export to S3 feeds DuckDB for whole-graph work
   (PageRank, components, clustering), which DuckDB did in under a second at M. The worker writes Postgres first,
   then Qdrant, both keyed by claim id; a partial failure is fixed by the queue's retry plus a nightly check that
   both stores hold the same claims.
2. **DuckLake for edges**: still needs Postgres as its catalog, so option 1 with an extra layer.
3. **FalkorDB**: SSPL/AGPL and ran out of memory alone at L. Ruled out.

**Pick: Qdrant + Postgres (plain tables) + parquet exports for DuckDB.** One honest gap was called out: Postgres
had done badly in the benchmark, but that was Apache AGE (OOM on path queries) and contention with Qdrant on one
box. Plain SQL edge tables with B-tree indexes had **not** been measured. "I expect 2-hop lookups in single-digit
milliseconds at M, but that's an expectation, not a number." The LanceDB write-path test was dropped in favour of a
test of this stack, which became the qptest spike ([page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)).

## 5. The ingest test design

The ingest loop was measured as the last step of the qptest spike (`bench/qptest.py ingest`). Design:
- **2,000 synthetic claims** from **4 worker threads**, each with its own Qdrant (gRPC) client and Postgres
  connection.
- Claims come in **1,000 near-duplicate pairs**. Each base vector is a benchmark query vector plus Gaussian noise
  (σ 0.02 per dimension, renormalised); its partner adds a further σ 0.005. Ids start at 100,000,000 so they
  can't collide with the 6.8M existing points.
- Both claims of a pair go to the **same worker, in order**. For each claim:
  1. search the collection (top 10, score ≥ 0.65, `hnsw_ef` 100, rescore with oversampling 4);
  2. `upsert(..., wait=True)` with payload `kind="new"`;
  3. one Postgres transaction: insert into `claims_new` and the search hits into `similar_to`, both
     `ON CONFLICT DO NOTHING` (idempotent);
  4. search again (top 1).
- Checks:
  - `visible_right_after_write`: the top-1 hit of step 4 is the claim just written.
  - `pair_found_by_next_search`: the second claim of each pair finds the first in its step-1 search.
  - Counts: Qdrant points with `kind="new"` vs rows in `claims_new`.

Where it ran (from the `qptest.sh` order): Qdrant v1.20.4 restarted in an **8 GB / 2 CPU** container holding the
**int8** collection (the last variant built; Qdrant's int8 needed more than 8 GB to be comfortable, see
[page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md)), and Postgres 18 in the **4 GB / 2 CPU** container
left from the query runs. The test client ran on the other CPUs of an m7gd.4xlarge.

What this test does **not** cover: because a pair is handled by one worker serially, the pair check proves
read-your-writes for the next search; it does not exercise the race between two *different* workers writing
near-duplicates at the same instant. That race is in the "both designs" column above and still needs a
one-consumer-per-topic rule or a clean-up pass. Queue behaviour (redelivery, DLQ) was not simulated either.

A local smoke run on a 50k-row slice of M (Docker, before launch) gave the same correctness: 1.0 / 1.0 and
2,000 / 2,000 claims, 764 items/s.

## 6. Ingest results at L

Source: the `ingest` line of `data/bench/qptest.jsonl`. Tier L collection (6,814,752 points + the new ones).

| measure | value |
|---|---|
| **Read-your-writes** (visible to the next search) | **1.0** (2,000 / 2,000) |
| **Near-duplicate pair found by the next search** | **1.0** (1,000 / 1,000) |
| New points in Qdrant / new claims in Postgres | **2,000 / 2,000** |
| New `similar_to` edges in Postgres | 17,178 |
| Throughput, 4 workers | 47.6 claims/s |
| Search before write | p50 36.7 ms, p95 110.7 ms |
| Upsert with `wait=true` | **p50 1.6 ms**, p95 6.5 ms |
| Postgres transaction | **p50 0.8 ms**, p95 2.1 ms |
| Search after write | p50 28.1 ms, p95 88.7 ms |
| Qdrant container memory during ingest | peak 8.0 GB (at the cap), own memory (anon) 7.37 GB |

### Caveat: the searches ran on a memory-starved collection
The ingest step happened to run on the **int8** collection, which was at its 8 GB cap (in the query runs int8 took
20 ms per kNN at 8 GB and was killed at 4 GB). The 28–37 ms searches, and therefore the 47.6 claims/s, reflect
that. The writes themselves (1.6 ms upsert, 0.8 ms Postgres transaction) are small. With TurboQuant 2-bit the
same search measured 4.9 ms in the query runs, so the loop would be faster, but **the ingest loop itself was not
re-run on TurboQuant 2-bit**. That rerun was offered as a follow-up and not done.

## 7. What we decided here

- Writes are user-driven and continuous, and the service searches right after writing. A design where
  visibility depends on file publishing and replica refresh puts that logic in our code.
- The queue brings idempotency, redelivery and DLQ handling whatever the database. The file design adds replica
  sync, publish protocol, nightly compaction and unindexed-row tuning on top. A database that serves
  read-your-writes removes those.
- **Direction: Qdrant for vectors + Postgres plain tables as system of record + nightly parquet export to S3 for
  DuckDB graph analytics.** The remaining question was memory: could Qdrant match LanceDB IVF_PQ's 4 GB at L, and
  could Postgres stay small and spike-free? That is [page 12](12-Spike-Qdrant-Quantization-and-Postgres-at-L.md).
- The ingest test then confirmed the correctness part in practice: read-your-writes 1.0, near-duplicate pairs
  1.0, counts consistent across the two stores.

Still open: the concurrent near-duplicate race across workers; ingest latency on TurboQuant 2-bit; queue
failure handling, which is application work.

## Sources

- Code: `bench/qptest.py` (`ingest`), `bench/aws/qptest.sh`
- Results: `data/bench/qptest.jsonl` (`step: ingest`)
- Transcript: phase 6 (W1–W3 answer, ingest loop design, failure-mode table,
  graph options, smoke test, qptest report); phase 7 (summary of the write-path discussion);
  saved memories `db-bench-qptest`, `db-stack-decision`
- Documentation consulted through Context7 (not measured): LanceDB (appends searchable before `optimize()`,
  merge-insert index coverage, optimistic concurrency, `read_consistency_interval`, `s3+ddb://`); DuckLake
  (conflict resolution, Postgres catalog, data inlining); Qdrant (`wait=true` upserts, Raft for metadata only,
  3 nodes for HA, read/write consistency, open-source sharding)
