# 15. Costs, timeline and lessons

The whole study cost **about $22–23.5 in AWS compute**, estimated from instance-hours rather than read from a bill
(see "Why the totals differ" below), plus **about $1.70 a month** for roughly 75 GB of test data we kept on S3. Everything at
S and M ran on a laptop at no extra cost. It took six calendar days, with work on four of them.

All times are local (UTC−8). The session transcript records UTC, so a few saved notes carry the next day's date for
evening work (for example, the M embedded-engine results are stamped 2026-12-19 in UTC but ran on the evening of
2026-12-18 local).

## Timeline

### 2026-12-16: data, plan, harness, S and M, sizing

- **15:55** First prompt: review what data we host and build a vector + graph benchmark from it.
- **15:57** Inventory: 663,708 claim vectors, 1.62M arXiv paper vectors, 6,814,752 OpenAlex paper vectors (27.9 GB),
  a 176M-edge citation set, a 1.82B-edge OpenAlex mirror. Proposed tiers S, M, L, XL.
- **16:10** Plan agreed: Docker with memory caps for S and M, EC2 for L. Three research subagents launched for versions
  and published baselines; a beads epic created.
- Export and ground truth: S in 6 s (+3.5 s), M in 606 s (+166 s).
- Adapters for Postgres (pgvector 1.0 + AGE 1.8, custom image), FalkorDB 6.4, ArcadeDB 26.12.1 and SurrealDB 4.1.
  AGE needed its undirected patterns split (minutes → milliseconds). **17:20** all four correct on S.
- **17:18–18:23** S reruns and M runs, queued one at a time. Postgres M hit a shared-memory limit (fixed with
  `shm_size`); the queue script misreported success as failure (fixed).
- **18:40** "please add qdrant to the test". **18:42** two-server combos requested. **19:18** M one-vs-two table.
- **19:41** L export done (1,884 s); Lmini built (18 s); adapters adapted for L-shaped data.
- **20:35** SurrealDB finished M at a 24 GB cap after running out of memory at 16 GB.
- **20:41–21:15** Lmini tests for all 7 setups; S regression. Proposal: 7 × r8g.4xlarge (128 GiB), $20–35, at most
  about $46.
- **21:18** "do we need 128Gb of memory? ... I would rather make the test on a constrained machine". **21:19** Config
  changed to r8g.2xlarge (64 GiB, 52 GB cap), at most about $23. Approval left pending overnight.

### 2026-12-17: the L tier on EC2

- **08:54** "sounds good, let's start, go ahead". 26 GB of L data uploaded to S3 in about 7 minutes.
- **09:01** 7 self-terminating r8g.2xlarge instances, one per setup.
- **09:10** Log check: both Postgres setups failed in seconds (compose needed a newer buildx). Fixed and relaunched.
- **~09:54** Qdrant alone finished: kNN 7.1 ms at recall 0.9989, hybrid 5.4 ms, 25 GiB peak, queryable after 42 min.
- **~10:50** AGE returned wrong graph answers at L. Reproduced on Lmini (a cancelled first variable-length query leaves
  AGE's graph copy half built). Fixed; **10:56** relaunched Postgres, Qdrant + Postgres, and Qdrant + FalkorDB (the
  latter to record graph and vector time separately).
- **~12:00** FalkorDB alone out of memory (55.79 GB peak against the 52 GB cap). **~12:37** ArcadeDB gave up on its
  vector index after the 2 h client timeout. SurrealDB later hit its 6 h run cap while building its index.
- **14:13** Cost check: about $14 so far. The first AGE fix rebuilt the graph copy after every timeout (220 s each);
  **14:14** fixed again and relaunched the two Postgres setups.
- **16:12–16:16** Postgres crashed when AGE ran out of memory on shortest path. Crash handling added and tested by
  killing the backend on Lmini; both Postgres setups relaunched.
- **16:44** "so far, what are the viable solutions?" Qdrant alone best; Qdrant + FalkorDB viable but 1.1 s hybrid from
  memory contention.
- **~20:58** Postgres alone finished (2.7 h index build, 41 ms kNN, topic-filter recall 0.21, AGE out of memory on
  shortest path, hybrid 287 ms). **20:59** Final L report; about $20; all instances terminated.

### 2026-12-18: quantization, licences, embedded engines

- **07:31** "add a qdrant int8 quantization run with falkordb". **07:33** launched one r8g.2xlarge.
- **08:59** Result: hybrid 58 ms (from 1,111 ms), kNN 4.0 ms, Qdrant peak 14.6 GiB; 1.4 h, about $0.70; total about $21.
- **10:38–11:01** Neo4j (not tested: GPLv3, and its vector index works like the int8 run), FalkorDB (cannot quantize;
  SSPLv1 / AGPLv3), whether a graph database is needed at all, how columnar engines work.
- **11:58** "add duckdb, lancedb and ladybugdb and run on M". Three adapters and an in-container harness.
- Afternoon: DuckDB, DuckDB int8 and LanceDB runs; LadybugDB ran out of memory twice until vectors were loaded in
  100k-row slices. **16:43** M embedded-engine report.

### 2026-12-19 and 2026-12-20

No work on the study.

### 2026-12-21: architecture spikes and the decision

- **11:14–11:42** Questions about a server-less DuckDB + LanceDB design: first-query time, what uses memory, how to
  distribute. Answered with free local measurements (cold start, LanceDB exact scan 0.3–0.4 s, a memory probe) and
  docs and licence checks.
- **11:53** "go ahead with the s3 test". M data (2.6 GB) uploaded; **12:00** one m7g.2xlarge launched; about 8 minutes;
  about $0.05. **12:10** reported: S3 is a fine source of truth but a slow live query path (first query about 3 s,
  then 165 ms, against 6.6 ms on local disk).
- **14:46** "what are our viable solutions and the tradeoffs": options A (files in containers), B (Lambda over S3),
  C (Qdrant server). Recommended A.
- **14:56** "let's launch option A at L on a small EC2, keep the test data in S3". **~15:00** one r7gd.2xlarge launched.
- **15:01–15:36** Write path: user-driven parsing all day; a claim must be searchable straight after its write.
  **15:23** "do you think the extra complexity pays back vs running small qdrant nodes?" Switched to Qdrant + Postgres
  plain tables. **15:37** Quantization options and Postgres memory controls.
- **15:43** Option A results: LanceDB IVF-PQ fits L in 4 GB (28 ms, recall 0.994); about 45 minutes, about $0.40;
  total about $22.50; about 75 GB now kept on S3.
- **15:49** "go ahead with the qdrant and postgres test at L". **16:01** one m7gd.4xlarge launched.
- **16:30** Partial results; **17:04** final: TurboQuant 2-bit in 4 GiB at 4.9 ms and recall 0.998; Postgres plain
  tables 2-hop 4.6 ms at 2.09 GiB peak; ingest read-your-writes 1.0. 61 minutes, about $0.95.
- **20:46** "qdrant + postgres and duckdb for the graph analysis sounds great ... scale to zero". Kubernetes notes;
  decision saved (`db-stack-decision`).
- **20:54** "I want to publish this benchmark ... first commit what we have". **20:55** commit `259be66` (73 files,
  code, results and logs; bulk data stays local). Then this write-up.

## Every paid AWS run

All in us-east-1, on-demand prices as looked up on the day, arm64 (Graviton) instances. Costs are the session's own
estimates; we have not reconciled them with the AWS bill.

| Date | Run | Machine | Disk | Duration | Cost (est.) | Running total as stated in the session |
|---|---|---|---|---|---|---|
| 12-17 | L benchmark: 7 setups, 16 launches in total (7 initial + 9 relaunches after fixes) | r8g.2xlarge, 8 vCPU, 64 GiB, $0.4713/h; container cap 52 GB | 300 GB gp3, 6000 IOPS, 500 MB/s | 09:01 to ~20:58; each instance capped at 7 h | about $20 | ~$14 at 14:13; ~$20 at 20:59 |
| 12-18 | Qdrant int8 + FalkorDB at L | r8g.2xlarge | 300 GB gp3 | 1.4 h | about $0.70 | ~$21 (later summaries: $21–22) |
| 12-21 | S3 spike at M (LanceDB and DuckDB read from S3 vs local gp3) | m7g.2xlarge, 8 vCPU, 32 GiB, about $0.33/h; queries capped at 2 CPU / 4 GB | 60 GB gp3 | about 8 min | about $0.05 | "$21–22 plus about $0.05" |
| 12-21 | Option A at L (LanceDB + DuckDB files, replica pull from S3) | r7gd.2xlarge, $0.5443/h; queries capped at 2 CPU and 16/8/4 GB | local NVMe | about 45 min | about $0.40 | ~$22.50 |
| 12-21 | Qdrant quantization variants + Postgres plain tables + ingest loop at L | m7gd.4xlarge, 16 vCPU, 64 GiB, $0.8543/h; queries capped at 2 CPU and 8/4 GiB | 950 GB local NVMe | 61 min | about $0.95 | ~$23.45 (first reported as "$24.40", an arithmetic slip) |
| | **Total compute** | | | | **about $22–23.5** | |

The L figure is an estimate from instance-hours: at $0.4713/h plus about $0.075/h for the disk, the session counted
about 26 instance-hours (about $14) by mid-afternoon; AWS no longer listed most terminated instances by the end, so
the final "about $20" could not be recomputed from the API. Our own reconstruction from result timestamps gives
roughly 37 instance-hours for the 16 launches, which is consistent with about $20, but it is approximate.

**Why the totals differ.** The per-run estimates add up to $22.1 if L was $20.0, or $23.4 using the upper end of the
"$21–22" that the summaries carried after the int8 run. The session's last progress report said $24.40, and the summary
written after it said $23.4–23.5. $22.50 + $0.95 is $23.45, so the $24.40 was an
arithmetic slip, corrected in the session. The remaining spread ($22.1 vs $23.45) comes from rounding the L and int8
runs; we quote "about $22–23.5" and have not checked it against the AWS bill.

### Approved caps against actual spend

| Approval | Cap stated before launch | Spent |
|---|---|---|
| L benchmark | at most about $23 (7 × 7 h × $0.4713/h) | about $20, including 9 relaunches |
| int8 run | about $1–2 | about $0.70 |
| S3 spike | "a few cents of S3 traffic" (then one instance, 60 min hard stop) | about $0.05 |
| Option A at L | about $0.50–1 (hard stop at 2 h, at most about $1.10) | about $0.40 |
| Qdrant + Postgres at L | about $1–1.50 (hard stop at 105 min, at most about $1.50) | about $0.95 |

Before the user questioned the machine size, the L plan was 7 × r8g.4xlarge (128 GiB, $0.943/h): likely $20–35 and at
most about $46.

### S3 storage kept

| Prefix (under the benchmark folder of an S3 bucket) | Size | Added |
|---|---|---|
| `bench/data/L` (L inputs) | about 26 GB | 12-17 |
| `bench/data/M` (M inputs) | 2.6 GB | 12-21 |
| `bench/s3test` (M Lance tables and DuckDB file) | about 10 GB | 12-21 |
| `bench/ltest` (L Lance table and graph.duckdb) | 35 GB | 12-21 |
| **Total** | **about 75 GB, about $1.70/month** | kept at the user's request until we decide |

Small extra items (code, logs, results jsonl) are negligible.

### What is not in these numbers

- The laptop runs for S and M (free).
- S3 request and transfer charges, which the session did not track (all traffic stayed in us-east-1).
- The cost of Claude Code itself, which we did not measure in the session.

## Lessons learned

### Technical

1. **Size from measurements, not habit.** We planned 128 GiB for 26 GB of data. Measured M peaks scaled by 10 said
   64 GiB was enough for most engines, and the final design runs L in two 4 GiB containers.
2. **Separate a process's own memory from page cache.** Docker's figure and cgroup `memory.peak` include file cache
   the kernel can reclaim. Qdrant int8's "14.6 GiB" and TurboQuant 2-bit's "4.0 GiB at a 4 GiB cap" looked alarming;
   the anonymous memory (2.5 GiB for 2-bit) is what has to fit.
3. **Quantization with originals on disk is the main memory lever for vectors.** 2-bit copies with rescoring held
   recall at 0.998–0.999. The cost moves to disk reads: wide queries (top-100, threshold search) got slower with int8
   (282 ms and 460 ms), and cold starts depend on storage speed.
4. **Filtered recall is its own problem.** On narrow filters every Qdrant variant dropped to 0.90–0.94, int8 included,
   and pgvector dropped to 0.21. Test the filters you use, at the selectivity you have.
5. **Two servers on one box contend for memory.** Qdrant + FalkorDB at L had a 1.1 s hybrid until Qdrant was
   quantized (58 ms). Measure the combination, not the parts.
6. **Graph extensions can fail in ways plain tables do not.** Apache AGE built a per-connection in-memory copy of the
   whole graph (220–239 s at L), gave fast wrong answers after a cancelled first query, and ran out of memory on
   shortest path. Plain edge tables with two B-tree indexes answered the same 2-hop queries correctly in 4.6 ms in
   4 GiB, and a client-side bidirectional search handled paths.
7. **Whole-graph algorithms are batch work.** DuckDB did PageRank in 0.37 s and WCC in 0.88 s at M on plain tables;
   keep them off the live store.
8. **Object storage is a source of truth, not a query path.** LanceDB straight from S3: about 3 s cold and 165 ms per
   query; from local disk: 6.6 ms. S3 keeps no cache across restarts.
9. **The write path decides the architecture.** The file-based design was competitive on reads at L (IVF-PQ in 4 GB,
   28 ms) but needed a single writer, a publish protocol and nightly compaction to give read-your-writes. A server
   with a `wait=true` upsert gave it for free.
10. **Index build time is a capacity limit.** ArcadeDB and SurrealDB never finished their L vector indexes on 8 vCPU
    within 2 h and 6 h; Postgres took 2.7 h. Qdrant built a 2-bit index in 534 s on 12–16 vCPUs.
11. **Correctness checks find bugs that latency hides.** AGE's string properties, its half-built cache and ArcadeDB's
    whole-graph PageRank all produced fast, wrong answers.
12. **Licences narrow the field early.** Checking them before testing (GPLv3, SSPL/AGPL, BSL) saved runs we would not
    have used.

### Process

1. **Let the questions drive.** Every change of direction came from a user question; the agent's job was to turn each
   one into a measurement and come back with a recommendation.
2. **Ask before spending, every time, with a cap.** Each paid run had a stated estimate and a hard stop; all came in
   under their cap. Background notifications were never treated as approval.
3. **Self-terminating cloud runs that stream their results.** Hard stops, terminate-on-shutdown, disks deleted on
   termination, logs and results copied to S3 every minute.
4. **Smoke-test locally, then check the log early.** A small L-shaped tier, slices of M for the spikes, `bash -n`, and
   a log check 8–14 minutes after launch caught failures before they cost much.
5. **Reproduce on a small tier before relaunching.** Every EC2 failure was reproduced on Lmini first. The one fix that
   skipped testing its slow path (rebuilding AGE's cache after every timeout) cost about 2 hours of instance time.
6. **Write findings down as they happen.** Results as JSON lines, findings with `bd remember`, tasks in beads. Six
   context compactions lost nothing that mattered, and the compaction summaries were not the only record.
7. **Mark estimates as estimates, and correct them in the open.** Several of ours were wrong (int8 memory, a finish
   time, the cost total); saying so kept the conclusions trustworthy.
8. **Small spikes beat big plans.** After the L run, each architecture question was answered by one instance for
   $0.05 to $0.95 in 8 to 61 minutes.
9. **Track cost from a source that does not forget.** Instance-hours from the EC2 API disappear after termination;
   use cost-allocation tags or the bill.
10. **Keep the evidence until the write-up is done.** We kept about 75 GB on S3 ($1.70/month) so that the spikes can be
    rerun while we publish.

## Sources

- Transcript extracts p1 to p7 (timestamps, user prompts, cost statements, launch commands and their output).
- `bench/aws/config.sh`, `launch.sh`, `userdata.sh`, `s3test.sh`, `ltest.sh`, `qptest.sh`, `watch.sh`, `pull.sh`.
- `data/bench/results.jsonl` (`at` timestamps of the L runs), `data/bench/s3test.jsonl`, `data/bench/ltest.jsonl`,
  `data/bench/qptest.jsonl`.
- Saved findings: `bd remember` keys `db-bench-sizing`, `db-bench-l-results`, `db-bench-l-int8`, `db-bench-s3test`,
  `db-bench-ltest`, `db-bench-qptest`, `db-stack-decision`.
