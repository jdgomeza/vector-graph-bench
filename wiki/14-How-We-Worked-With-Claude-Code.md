# 14. How we worked with Claude Code

The whole study, from "what data do we have?" to a committed architecture decision, ran as one Claude Code session
over six calendar days (2026-12-16 to 2026-12-21; work happened on four of them). This page describes how that
worked in practice: who decided what, how the agent gathered facts, how money was spent, how state survived, and how
mistakes were caught. It is the place where the central point of this write-up is argued:

> **We validated an architecture for our use case and its expected growth from our own measurements, on our own
> data, on machines the size we would actually run, instead of relying on published benchmarks.**

## What "our own measurements" bought us

Published benchmarks answer "how fast can this engine go on a generous machine on a standard dataset". Our questions
were different: will it fit in a container we would pay for, does the hybrid query work, do the graph answers come
back correct, and what happens when claims are written all day. The research agents found almost nothing that spoke
to those questions (see [RESEARCH.md](../bench/RESEARCH.md)):

| Question | What published sources offered | What we measured |
|---|---|---|
| Vector search at our dimension and size | VIBE msmarco-qwen-1024, 8.84M × 1024 on one core: hnswlib recall@100 0.955 at 1,364 QPS. Vendor runs on 768-d and 1536-d sets on 16 vCPU / 64 GB boxes | Qdrant TurboQuant 2-bit, 6.8M × 1024, 2 CPUs and 4 GiB: recall@10 0.998 at 4.9 ms p50, 313 QPS |
| FalkorDB, ArcadeDB, SurrealDB, DuckDB VSS vector numbers | "No published recall/QPS" | FalkorDB out of memory at L in 52 GiB; ArcadeDB and SurrealDB did not finish their index; DuckDB exact search 175 ms at M |
| Graph engines near 176M edges | "Nothing published near L (176M edges) ... for these engines" | AGE out of memory on shortest path; FalkorDB 2-hop 0.36 ms, PageRank 9.1 s; Postgres plain tables 2-hop 4.6 ms in 4 GiB |
| Hybrid graph + vector queries | "No one publishes hybrid graph+vector numbers" | Every setup, with recall against exact ground truth: from 5.4 ms (Qdrant + in-app arrays) to 3.5 s (Qdrant + Postgres/AGE contending for one box) |
| Filtered search on narrow filters | Percona: pgvector 0.8.6 recall 0.10 under a 1% filter | pgvector 1.0 at L: 0.21 on our 1% topic filter; Qdrant 0.92–0.94 for every quantization |
| How much memory we need | Benchmarks fix a big box | 128 GiB planned → 64 GiB tested → 4 GiB per container in the final design |

The last row is the one that mattered most. Without the user's push to test on a constrained machine, we would have
sized for 128 GiB.

## The conversational loop

The user steered every step with a question or a one-line instruction; the agent did the work in between and came
back with measurements, a recommendation and, when money was involved, an explicit question. There were 26 user
prompts in the whole study. Each row below is one prompt (quotes lightly edited for typos); the right-hand column is
what it led to.

| Local date | User prompt | What followed |
|---|---|---|
| 12-16 | "help me review what kind of data are we hosting and where ... I want to test vector databases and graph databases" | Data inventory; tier proposal S/M/L/XL; workloads drawn from the existing pipeline |
| 12-16 | "use docker for S and M, then AWS EC2 for the large. Please use some subagents to fetch latest versions and some initial benchmarks ... postgres and falkordb could handle both ... There is also ArcadeDB, and SurrealDB" | 3 research subagents; export, ground truth, harness, 4 engine adapters; S runs |
| 12-16 | "before that, please add qdrant to the test" | Qdrant adapter, queued behind running jobs |
| 12-16 | "use qdrant and falkor/postgres - I want to measure how much resources, fast and easy would be to run two servers compared to just using a single one" | Two-server combo engine; one-vs-two table at M |
| 12-16 | "the total data is 26Gb and we will need 128Gb of memory? do we have reason to believe that? ... is it a best practice to use big VMs?" | Admission that 128 GiB was an unmeasured default; extrapolation from M; r8g.2xlarge 64 GiB with a 52 GB cap |
| 12-17 | "sounds good, let's start, go ahead" | 26 GB upload, 7 EC2 instances, then fixes and relaunches |
| 12-17 | "so far, what are the viable solutions?" | First ranking: Qdrant alone best; Qdrant + FalkorDB viable with contention |
| 12-18 | "add a qdrant int8 quantization run with falkordb" | One EC2 run: hybrid 1.1 s → 58 ms |
| 12-18 | "would neo4j serve the use case better ... can we quantize them before loading them?" | Docs check: Neo4j quantizes internally; risks and cost of a run |
| 12-18 | "did we try quantization with falkordb? I am hesitant to test neo4j due to the strict license" | FalkorDB is float32-only; licence table; recommendation to skip Neo4j |
| 12-18 | "could we handle that without a graph db? what other graph dbs are there with a better licence?" | Edges-as-tables design; licence table of graph engines |
| 12-18 | "I like the duckdb approach of storing the data in parquet ... how do these columnar dbs work? is it the same as ladybugdb?" | Explanation; proposal to add embedded engines |
| 12-18 | "yes, add duckdb, lancedb and ladybugdb and run on M" | Three new adapters, an in-container harness, a LadybugDB memory investigation |
| 12-21 | "what kind of architecture would I have if I go with duckdb - lancedb? ... how much time does it take to run the first query?" | Local cold-start measurements |
| 12-21 | "do you have the number for lancedb?" (exact scan) | Measured: 0.3–0.4 s |
| 12-21 | "what is it that uses memory? ... what is kept after the cold disk?" | Docs check plus a memory probe, step by step |
| 12-21 | "does duckdb have something like that [a distributed edition]? ... I know qdrant does it, but not sure about the license" | Scaling options and licences, checked against docs and GitHub |
| 12-21 | "go ahead with the s3 test ... I want to be able to start small, but with high scalability" | S3 spike on EC2 |
| 12-21 | "what are our viable solutions and the tradeoffs" | Options A, B, C; recommendation A |
| 12-21 | "let's launch option A at L on a small EC2 ... the updates would come from a user driven parsing of papers" | Option-A spike at L; write designs W1–W3 |
| 12-21 | "after the service embeds a claim, it would most likely search for similar ones" | Serial ingest-worker design |
| 12-21 | "do you think the extra complexity pays back vs running small qdrant nodes? ... I am worried about what could go wrong with the queue and the ingest worker" | Failure-mode table; switch to Qdrant + Postgres plain tables |
| 12-21 | "are there any other qdrant quantizations ...? how can we control the memory usage/spike [in Postgres]?" | Quantization options and Postgres memory budget, from current docs |
| 12-21 | "go ahead with the qdrant and postgres test at L" | qptest spike: the final numbers |
| 12-21 | "qdrant + postgres and duckdb for the graph analysis sounds great ... scale to zero ... I would just save the volume" | Operational notes for Kubernetes; decision saved |
| 12-21 | "I want to publish this benchmark ... first commit what we have" | Commit, then this wiki |

Two patterns stand out. First, the user's domain knowledge changed the direction more than once: the constrained
machine, the licence filter, "graph queries sit behind an LLM, so seconds are fine", and above all the write path
("controlling when it becomes queryable seems tricky"). Second, the agent's job was to turn each of those into a
measurement quickly, and to say plainly when a claim was an estimate.

## Subagents for research and side work

- **Three research agents in parallel (2026-12-16).** One each for vector engines, graph engines and the multi-model
  engines the user named. Each prompt asked for "current facts, not memory", a cited URL for every fact, versions,
  Docker images, index parameters, licences and published baselines with dataset, size, instance and parameters.
  While they ran, the main session checked Docker and started the database-agnostic export. Their output became
  `bench/RESEARCH.md`, with unverified facts marked ⚠.
- **One web-fetch agent (2026-12-21)** to summarize the AWS article on LanceDB and S3 for a billion vectors. It could
  only see the page's navigation, so the main session downloaded the page and extracted the text itself.

Subagents were used where the work was independent and the summary was what mattered. Everything that needed
judgement on our results stayed in the main session.

## Current library docs through Context7

Library facts changed during the study, and several engines had releases in December 2026. The session made about 60
Context7 documentation lookups (15 library resolutions, 47 doc queries in the transcript), plus 6 web searches.
Examples:

- the pgvector, AGE, FalkorDB, ArcadeDB and SurrealDB APIs before writing each adapter (2026-12-16);
- Qdrant's quantization and memory-tier options, which showed TurboQuant as the documented default and listed the
  binary 2-bit mode with an asymmetric 8-bit query (2026-12-21);
- Qdrant's `wait=true` upsert semantics and write ordering, which settled the read-your-writes question;
- LanceDB's index cache, read consistency and append behaviour; DuckLake's multi-writer model;
- Neo4j's vector index quantization and rescoring (to answer "can we quantize before loading?" without a run);
- Postgres's `work_mem` and `hash_mem_multiplier` rules for the memory budget.

The practical rule the project's instructions set: look up the docs before writing library code or stating a library
fact, even for well-known libraries. It also surfaced options we would not have tested from memory: the docs
lookup on 2026-12-21 showed that Qdrant's docs now put TurboQuant first, and TurboQuant 2-bit became the final choice.

## Local runs in memory-capped Docker

- S and M ran on a laptop whose Docker VM had 31 GB and 14 CPUs, alongside other containers.
- Every engine container had `mem_limit` equal to `memswap_limit` (no swap) and `cpus=8`. An engine that did not fit
  was killed and the run recorded an out-of-memory result, instead of thrashing for hours.
- Runs were queued one at a time (`bench/queue.sh`) so no two benchmarks shared the machine.
- Embedded engines (DuckDB, LanceDB, LadybugDB) ran the harness inside a capped container, and the harness sampled the
  cgroup's anonymous memory ("own memory") as well as Docker's figure, which includes page cache. The same distinction
  later explained why Qdrant int8 "used" 14.6 GiB at L.
- Scripts were kept memory-bounded (streamed parquet row groups, sliced loads), because this machine had once run
  out of RAM and swap.

## Self-terminating EC2 instances

Every paid run used the same pattern, reused from an earlier project script and adapted in `bench/aws/`:

```bash
# in the instance's user data (bench/aws/userdata.sh, s3test.sh, ltest.sh, qptest.sh)
shutdown -h +$MAX_MINUTES          # hard stop, whatever happens
( while sleep 60; do aws s3 cp $LOG $S3/logs/...; aws s3 cp $RES $S3/results/...; done ) &
...                                # install, sync code and data from S3, run the benchmark
shutdown -h now                    # normal end
```

```bash
# at launch (bench/aws/launch.sh and the spike launchers)
aws ec2 run-instances ... --instance-initiated-shutdown-behavior terminate \
    --metadata-options HttpTokens=required \
    --block-device-mappings "...DeleteOnTermination=true..." \
    --tag-specifications "...{Key=project,Value=db-bench}..."
```

- A shutdown from inside the instance terminates it, and the disk is deleted with it, so nothing keeps billing.
- Logs and results reach S3 every minute, so a crash or a hard stop still leaves evidence.
- Hard stops: 420 minutes for the main L runs (with a 6 h cap on the benchmark itself), 60 for the S3 spike, 120 for
  option A, 105 for the Qdrant + Postgres spike.
- `watch.sh` and `pull.sh` followed instance states and merged results; background waits woke the session when an
  instance terminated, instead of polling.
- The spikes used instances with local NVMe (r7gd.2xlarge, m7gd.4xlarge) and capped each query process with
  `systemd-run -p MemoryMax=... -p AllowedCPUs=0-1` or `docker update --memory --cpuset-cpus`, dropping the page cache
  before each cold start.

## Explicit approval before every paid action

The project's rules (and the session's own constraints, restated after every context compaction) were: launching EC2
or uploading to S3 costs money and needs the user's explicit approval each time; a notification from a background
task is not approval; ask as the last paragraph of the message, naming the action, the target and the cost.

| Proposal (agent) | Estimate given | User's answer |
|---|---|---|
| Upload 26 GB to S3 and launch 7 × r8g.4xlarge (128 GiB) for L | likely $20–35, at most about $46 | Questioned the size (D10); after the change to 7 × r8g.2xlarge, at most about $23: "sounds good, let's start, go ahead" |
| One Qdrant int8 run at L | about $1–2 | "add a qdrant int8 quantization run with falkordb" (ran for about $0.70) |
| Neo4j adapter, then 1–2 L runs | up to about $3 each, past the approved cap | Declined for licence reasons |
| FalkorDB with 512-d vectors at L, or a local graph-analytics check | up to about $3; free | Not taken up |
| DuckDB alone at L | about $3–5 | Not taken up |
| S3 read-latency test (it uploads data, so it needed a go-ahead) | "a few cents of S3 traffic"; it then ran on one m7g.2xlarge at about $0.33/h with a 60-minute hard stop | "go ahead with the s3 test" (about $0.05) |
| A Lambda cold/warm test | – | Not taken up |
| Option A at L on one small instance, keeping S3 data | about $0.50–1 | "let's launch option A at L on a small EC2, keep the test data in S3" (about $0.40) |
| LanceDB write-path test | about $0.50 | Dropped by the agent after the switch to Qdrant |
| Qdrant quantization + plain Postgres at L | about $1–1.50 | "go ahead with the qdrant and postgres test at L" (about $0.95) |

Every paid run, with machine, duration and cost, is on [Costs, timeline and lessons](15-Costs-Timeline-and-Lessons.md).
Commits followed the same rule: the project's agent instructions forbid commits and pushes unless asked, so nothing
was committed until the user asked on the last day (commit `259be66`); nothing was pushed.

## Cost tracking

- Every progress report ended with the spend so far and the S3 data kept.
- For the L run the agent computed instance-hours from `aws ec2 describe-instances` (launch time to the state-change
  time) at $0.4713/h plus about $0.075/h for the disk. Halfway through (2026-12-17) that gave 11.8 instance-hours for
  the three instances still listed, "$5.56 compute + ~$0.88 disk", and about $14 in total.
- That method has a weakness we hit: AWS stops listing terminated instances after a while. At the end of the L run
  the same query returned "0.0 instance-h", so the final L figure (about $20) is an estimate from the instance-hours
  recorded along the way, not a bill.
- Small per-run errors accumulated. The per-run estimates add up to $22.1–23.4, one progress report said $24.40 (an
  arithmetic slip, caught while writing this wiki: $22.50 + $0.95 is $23.45), and we quote about $22–23.5 overall.
  We have not reconciled this with the AWS bill.

## Persistent notes: beads issues and `bd remember`

The project tracks work with beads (`bd`), an issue tracker that keeps issues in a local database synced through git,
and the agent instructions require it instead of ad-hoc TODO lists.

- **Issues:** one epic for the benchmark with seven child tasks (export, research, Docker harness, vector adapters,
  graph adapters, hybrid, EC2 for L/XL). Tasks were claimed, retitled as scope changed ("Qdrant/LanceDB/DuckDB VSS
  baselines pending") and closed with a reason ("L tier done on r8g.2xlarge ... ~$20, all instances terminated").
- **Findings:** `bd remember` stored ten dense notes that outlive the session, each written right after a result:
  `db-bench` (layout and gotchas), `db-bench-sizing`, `db-bench-age-vle-cache`, `db-bench-l-results`,
  `db-bench-l-int8`, `db-bench-m-embedded`, `db-bench-s3test`, `db-bench-ltest`, `db-bench-qptest`,
  `db-stack-decision`. The AGE note, for example, records the exact failure ("If that first query is cancelled by
  statement_timeout the copy stays half built and later queries on that connection return wrong answers fast") and
  which runs it invalidated.
- **Results as the durable record:** every measurement is one JSON line in `data/bench/*.jsonl`; `bench/report.py`
  rebuilds the tables from them. Nothing in the conclusions depends on the conversation's memory.

## Context compactions, and how state survived them

The conversation outgrew the model's context six times. Each time Claude Code replaced the earlier conversation with
a written summary and continued.

| # | Local time | Where the work was |
|---|---|---|
| 1 | 12-16 17:08 | S results in, M runs and the L export queued |
| 2 | 12-16 22:14 | Sizing question answered, EC2 approval pending |
| 3 | 12-17 17:39 | L reruns in flight on EC2 |
| 4 | 12-18 16:11 | LadybugDB M run in progress |
| 5 | 12-21 13:04 | S3 spike done and reported (12:10) |
| 6 | 12-21 17:59 | Qdrant + Postgres spike done and reported (17:04) |

What made this safe:

- The summaries carried the constraints forward explicitly, every time: approval needed for EC2 and S3, no commits,
  Context7 before library facts, memory-bounded scripts, no personal details to external services. They also listed
  every user message verbatim, the pending task and the next step.
- They recorded work in flight: instance states, which background task would wake the session, and what the user
  had not yet been told. That last part could lag. Both of the last two summaries said the latest results were
  "fetched but not yet reported", although the report had gone out minutes before the compaction; the summary is
  written without seeing the final messages. No harm came of it, because the user's next message replied to the
  report, but it is a reason to keep the durable record outside the conversation.
- Facts the summaries might blur lived elsewhere: results in jsonl files, findings in `bd remember`, task status in
  beads, code on disk. After compaction 3 the session resumed by reading the background task's output, merging the
  S3 results and rendering `report.py L`, not by trusting memory.

## Smoke tests before paid runs

- **Lmini**, a 50k-vector, L-shaped tier, ran every L code path locally before the first launch, and every fix was
  regression-tested on it before a relaunch (for example: AGE warm-up 0.13 s, 2-hop, path and hybrid all 1.0).
- The S tier was rerun after the L changes, to check nothing broke on claim data.
- `ltest.py` ran on a 100k-row slice of M locally; `qptest.py` ran every step against throwaway local Qdrant and
  Postgres containers on a 50k-row slice, including the ingest checks (2,000 / 2,000 in both stores, every claim
  visible after its write). Then the local containers and files were removed.
- Launch scripts were checked with `bash -n`, and download URLs (for example the buildx binary) were checked to
  resolve before they went into user data.
- After each launch the session read the instance log early: after 8 minutes for the L wave (which caught the
  Postgres build failure), after about 14 minutes for the last spike.

## How bugs, OOMs and mistakes were caught and fixed

| What went wrong | How it was caught | Fix | What it cost |
|---|---|---|---|
| Concurrency helper opened a new connection on every call | Postgres's 8-thread QPS on S (432.7) came out below its single-client QPS (472.2) | Explicit per-thread clone | A rerun of S |
| AGE undirected patterns as OR joins (minutes per query) | Graph suite on S took over 5 and 10 minutes | Split into two directed patterns: 3–8 ms and 0.31 s | Local time |
| AGE loaded all properties as strings (khop2 scored 0) | Correctness check against ground truth | `load_as_agtype` and JSON-quoted values | Local time |
| ArcadeDB PageRank and WCC wrong (top-100 overlap 0.0; WCC 0) | Correctness check | Resolve RIDs through SQL; subtract other labels | Local time |
| Postgres M HNSW build: "No space left on device" (shared memory) | Queue log | `shm_size` 6 GB | A rerun of M |
| `queue.sh` reported success as failure | Postgres M "failed" yet all answers were correct | Fixed the last line | – |
| SurrealDB killed at 16 GB on M | Out-of-memory exit | Rerun at 24 GB (peak 16.73 GiB) | A rerun |
| The 128 GiB machine choice | The user asked whether it was justified | Measured extrapolation; 64 GiB box | Saved about half the L budget |
| Custom Postgres image failed to build on EC2 (buildx too old) | Log read 8 minutes after launch | Install buildx in user data; relaunch 2 setups | Minutes of instance time |
| AGE returned wrong answers fast at L after a timeout | Correctness scores (khop2 0.0, path 0.015) | Reproduced on Lmini; untimed warm-up | 3 relaunches |
| The first AGE fix rebuilt the graph copy after every timeout | A run spent about 2 hours rebuilding | Rebuild only if never built; tested on Lmini | About 2 instance-hours, 2 relaunches |
| AGE ran out of memory on shortest path and aborted the run | Run aborted before hybrid | Record `crashed` and continue; tested by killing the backend | 2 relaunches |
| Report mixed rows from different runs, showed "unsupported" for missing steps | Reading the L tables | `report.py` keeps each setup's latest run and shows status | – |
| Peak memory rows missing for embedded engines | Report gaps | Host wrote local time, container UTC; write UTC | – |
| LadybugDB out of memory at 16 GB on M | Exit 137 twice | Found a single bulk COPY held about 11 GB; 100k-row slices | Local time |
| LadybugDB "buffer pool is full" aborted a whole run | Run aborted | Harness records `failed` and continues | – |
| LadybugDB algorithm extension missing a library | Load error on macOS, then Linux | Tried the PyPI library (ABI mismatch); recorded unsupported | A dead end |
| int8 memory predicted at about 7 GB | Measured 14.6 GiB | Measure own memory separately from page cache in later spikes | – |
| Wrong finish-time estimate for the int8 run | The instance's launch time | Corrected in the next message | – |
| Launch script not executable; `bc` missing; a pipeline's exit code lost; a bare `wait` that would block on a background upload loop | Smoke tests and review before launch | `chmod +x`, `awk`, write to a file first, wait on specific PIDs | Nothing |
| Two 4 GiB Qdrant runs killed (TurboQuant 4-bit, int8) | Recorded as `failed`, `exited oom=true` | None needed: a result | – |

Two kinds of number were flagged rather than trusted: the Postgres L 8-thread throughput (1,244 queries/s against 24
on one thread, a cache-order effect) and the ef=40 Qdrant row at L (117 ms, a cold-cache warm-up artifact).

## What worked well

- **Measuring the question that was asked.** "Do we need 128 GB?" became a run on 64 GiB, and the final spike ran in
  4 GiB containers with 2 CPUs and a cold cache, the shape we would deploy.
- **Exact ground truth for everything.** Several bugs (AGE strings, AGE's half-built cache, ArcadeDB's PageRank) would
  have produced fast, wrong numbers that looked like wins.
- **Out-of-memory as a result.** No swap and fixed caps turned failures into findings.
- **Cheap, disposable cloud runs.** Self-terminating instances, logs in S3 every minute, small spikes of 8 to 65
  minutes once the big run was done.
- **Small, reversible steps.** Each spike answered one question for under a dollar.
- **The user kept the agent honest,** and the agent said so when it was wrong ("No, there was no measured reason for
  128 GB").

## What worked less well

- **Estimates were often off.** Memory for int8 (7 GB predicted, 14.6 GiB measured), the int8 finish time, and the
  running cost total. Measurements fixed each one, but only after the fact.
- **The first AGE fix cost about 2 hours of instance time** because it was not tested against the slow path it
  triggered.
- **Cost tracking from the AWS API is lossy** for terminated instances; a cost-allocation tag report or the bill
  would be the right source.
- **Some proposed tests were never run** (Lambda, the on-disk HNSW variant, DuckDB analytics at L, the reasoned
  layer). They are listed as follow-ups rather than glossed over.
- **Web reading was unreliable** for one article; downloading it directly worked.
- **Long background runs meant waiting.** The L wave took most of a day; the agent used the time to fix the harness
  and test on Lmini.

## Sources

- Transcript extracts p1 to p7 (user prompts, subagent prompts, tool calls, compaction summaries).
- `bench/RESEARCH.md`, `bench/aws/*.sh`, `bench/queue.sh`, `bench/run.py`, `bench/report.py`, `bench/common.py`.
- `data/bench/results.jsonl`, `data/bench/qptest.jsonl`; saved findings (`bd remember` keys listed above).
