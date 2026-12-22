#!/usr/bin/env python3
"""Serverless-style test on M: LanceDB (vectors) + DuckDB (graph) read straight from S3 vs from a local EBS disk.

Runs on one EC2 instance in the bucket's region (bench/aws/s3test.sh). Each query mode is a fresh process
capped like a small container or Lambda (systemd-run: 2 CPUs, 4 GB) after the page cache is dropped, so the first
query pays for whatever the process has to fetch.

    python bench/s3test.py build OUT              # Lance tables + graph.duckdb + query set under OUT
    python bench/s3test.py query MODE ROOT QSET   # ROOT = s3://bucket/prefix or a local dir (QSET: the local build
                                                  # dir holding qset.npz); prints one JSON line

Vector tables (all cosine, same claims): claim_hnsw = the benchmark's IVF_HNSW_SQ (3 partitions, all probed);
claim_pq = IVF_PQ as in the AWS/Metagenomi post (sqrt(N) partitions, dim/16 sub-vectors) with refine;
b0..b3 = the claims split in 4 buckets, each IVF_HNSW_SQ, queried in parallel and merged (the post's map-reduce).
Graph: graph.duckdb holds cites (sorted by src), cites_u (both directions) and claim_paper.
"""
import json
import math
import os
import resource
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("LANCE_LOG", "error")
sys.path.insert(0, str(Path(__file__).resolve().parent))

N_Q = 50          # timed queries per mode, after the first
BUCKETS = 4
REGION = os.environ.get("AWS_REGION", "us-east-1")


def net_rx():
    """Bytes received on every non-loopback interface (the instance does nothing else while a mode runs)."""
    tot = 0
    for line in open("/proc/net/dev").read().splitlines()[2:]:
        name, rest = line.split(":", 1)
        if name.strip() != "lo":
            tot += int(rest.split()[0])
    return tot


def build(out):
    import duckdb
    import lancedb
    import numpy as np
    import polars as pl
    import pyarrow as pa
    from common import Tier
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    tier = Tier("M")
    meta, V = tier.vectors()
    meta = meta.join(tier.nodes("paper").select(pl.col("key").alias("paper_key"), pl.col("gid").alias("paper")),
                     on="paper_key", how="left").select("id", "kind", "year", pl.col("paper").fill_null(-1))
    dim, n = V.shape[1], len(V)
    schema = pa.schema([("id", pa.int64()), ("kind", pa.string()), ("year", pa.int32()), ("paper", pa.int64()),
                        ("vector", pa.list_(pa.float32(), dim))])

    def batches(lo, hi, step=50_000):
        for b in range(lo, hi, step):
            e = min(b + step, hi); m = meta.slice(b, e - b)
            vec = pa.FixedSizeListArray.from_arrays(pa.array(np.ascontiguousarray(V[b:e]).ravel()), dim)
            yield pa.RecordBatch.from_arrays([pa.array(m["id"].to_numpy()), pa.array(m["kind"].to_list(), pa.string()),
                                              pa.array(m["year"].to_numpy(), pa.int32()), pa.array(m["paper"].to_numpy()),
                                              vec], schema=schema)

    db = lancedb.connect(str(out / "lance"))
    log = {}

    def table(name, lo, hi, **index):
        t = time.perf_counter()
        tbl = db.create_table(name, data=pa.RecordBatchReader.from_batches(schema, batches(lo, hi)), mode="overwrite")
        tbl.create_index(metric="cosine", vector_column_name="vector", **index)
        tbl.create_scalar_index("paper", index_type="BTREE")
        tbl.create_scalar_index("id", index_type="BTREE")
        log[name] = round(time.perf_counter() - t, 1)

    table("claim_hnsw", 0, n, index_type="IVF_HNSW_SQ", num_partitions=math.ceil(n / 250_000), m=16, ef_construction=128)
    table("claim_pq", 0, n, index_type="IVF_PQ", num_partitions=int(math.sqrt(n)), num_sub_vectors=dim // 16)
    step = math.ceil(n / BUCKETS)
    for b in range(BUCKETS):
        table(f"b{b}", b * step, min(n, (b + 1) * step), index_type="IVF_HNSW_SQ", num_partitions=1, m=16,
              ef_construction=128)

    t = time.perf_counter()
    g = duckdb.connect(str(out / "graph.duckdb"))
    e = tier.dir / "edges"
    g.execute(f"CREATE TABLE cites AS SELECT src, dst FROM read_parquet('{e / 'cites.parquet'}') ORDER BY src")
    g.execute("CREATE TABLE cites_u AS SELECT a, b FROM (SELECT src a, dst b FROM cites UNION ALL "
              "SELECT dst, src FROM cites) ORDER BY a")
    g.execute(f"CREATE TABLE claim_paper AS SELECT dst claim, src paper FROM read_parquet('{e / 'has_claim.parquet'}') "
              "ORDER BY dst")
    g.execute("CHECKPOINT"); g.close()
    log["graph.duckdb"] = round(time.perf_counter() - t, 1)

    qids = tier.queries()[:N_Q + 1]
    gk = pl.read_parquet(tier.dir / "gt_knn.parquet").sort("qid")
    gh = pl.read_parquet(tier.dir / "gt_hybrid.parquet").sort("qid").head(N_Q + 1)
    gg = json.loads((tier.dir / "gt_graph.json").read_text())["khop2"]
    np.savez(out / "qset.npz", q=np.asarray(V[qids]), gt=np.stack(gk["ids"].to_numpy()[:N_Q + 1])[:, :10],
             h_id=gh["id"].to_numpy(), h_q=np.asarray(V[gh["id"].to_numpy()]),
             k2_seeds=np.array(gg["seeds"][:N_Q + 1]), k2_counts=np.array(gg["counts"][:N_Q + 1]))
    h_gt = {str(i): list(map(int, ids)) for i, ids in zip(gh["id"].to_list(), gh["ids"].to_list())}
    (out / "hybrid_gt.json").write_text(json.dumps(h_gt))
    sizes = {p.name: sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) for p in (out / "lance").iterdir()}
    sizes["graph.duckdb"] = (out / "graph.duckdb").stat().st_size
    print(json.dumps({"build_seconds": log, "bytes": sizes}))


def query(mode, root, qdir):
    import numpy as np
    s3 = root.startswith("s3://")
    qs = np.load(f"{qdir}/qset.npz")
    hgt = json.loads(Path(f"{qdir}/hybrid_gt.json").read_text())
    Q, GT = qs["q"], qs["gt"]
    res = {"mode": mode, "root": "s3" if s3 else "ebs", "label": os.environ.get("S3TEST_LABEL", "cold")}
    rx0, t0 = net_rx(), time.perf_counter()
    times = []

    def run(fn, items):
        out = []
        for it in items:
            t = time.perf_counter(); out.append(fn(it)); times.append(time.perf_counter() - t)
        return out

    def stats(prefix, lat):
        lat = np.array(lat) * 1000
        res[f"{prefix}p50_ms"] = round(float(np.median(lat)), 1)
        res[f"{prefix}p95_ms"] = round(float(np.percentile(lat, 95)), 1)

    if mode.startswith("lance"):
        t = time.perf_counter(); import lancedb; res["import_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        db = lancedb.connect(f"{root}/lance", storage_options={"region": REGION} if s3 else None)
        names = [f"b{b}" for b in range(BUCKETS)] if mode == "lance_fanout" else \
            ["claim_pq" if mode == "lance_pq" else "claim_hnsw"]
        tbls = [db.open_table(n) for n in names]
        res["open_ms"] = round((time.perf_counter() - t) * 1000)

        def one(tbl, q, nprobes=3, ef=100, refine=2):
            return (tbl.search(q, vector_column_name="vector").distance_type("cosine").nprobes(nprobes).ef(ef)
                    .refine_factor(refine).limit(10).select(["id"]).to_arrow())
        if mode == "lance_pq":
            def knn(q, nprobes=20, refine=10):
                return one(tbls[0], q, nprobes=nprobes, refine=refine)["id"].to_pylist()
        elif mode == "lance_fanout":
            pool = ThreadPoolExecutor(BUCKETS)

            def knn(q):
                parts = list(pool.map(lambda tb: one(tb, q, nprobes=1), tbls))
                rows = sorted((d, i) for p in parts for i, d in zip(p["id"].to_pylist(), p["_distance"].to_pylist()))
                return [i for _, i in rows[:10]]
        else:
            def knn(q):
                return one(tbls[0], q)["id"].to_pylist()
        t = time.perf_counter(); first = knn(Q[0]); res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
        res["first_query_rx_MB"] = round((net_rx() - rx0) / 2**20)
        times.clear(); out = run(knn, list(Q[1:]))
        stats("", times)
        res["recall@10"] = round(sum(len(set(o) & set(g)) for o, g in zip([first] + out, GT)) / (10 * len(GT)), 4)
        if mode == "lance_pq":  # more probes, and re-rank 50 x k against the full vectors: recall vs latency and reads
            rx1 = net_rx(); times.clear(); out = run(lambda q: knn(q, 40, 50), list(Q[1:])); stats("np40r50_", times)
            res["np40r50_rx_MB_per_query"] = round((net_rx() - rx1) / 2**20 / (len(Q) - 1), 2)
            res["np40r50_recall@10"] = round(sum(len(set(o) & set(g)) for o, g in zip(out, GT[1:])) / (10 * (len(GT) - 1)), 4)

    elif mode.startswith("duck") or mode == "hybrid":
        t = time.perf_counter(); import duckdb; res["import_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        con = duckdb.connect(config={"threads": 2})
        if s3:
            con.execute("LOAD httpfs")
            con.execute(f"CREATE SECRET (TYPE s3, PROVIDER credential_chain, REGION '{REGION}')")
        if mode == "duck_parquet":
            src = f"read_parquet('{root}/cites.parquet')"
        else:
            con.execute(f"ATTACH '{root}/graph.duckdb' AS g (READ_ONLY)"); src = "g.cites"
        res["open_ms"] = round((time.perf_counter() - t) * 1000)
        k2 = (f"WITH c AS (SELECT src, dst FROM {src}), h1 AS (SELECT dst FROM c WHERE src = $g) "
              "SELECT count(DISTINCT x) FROM (SELECT dst x FROM h1 UNION ALL SELECT c.dst FROM c SEMI JOIN h1 "
              "ON c.src = h1.dst) WHERE x <> $g")
        if mode != "hybrid":
            seeds, counts = qs["k2_seeds"], qs["k2_counts"]
            f = lambda g: con.execute(k2, {"g": int(g)}).fetchone()[0]  # noqa: E731
            t = time.perf_counter(); first = f(seeds[0]); res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
            res["first_query_rx_MB"] = round((net_rx() - rx0) / 2**20)
            times.clear(); out = run(f, list(seeds[1:])); stats("", times)
            res["correct"] = round(sum(int(o == c) for o, c in zip([first] + out, counts)) / len(counts), 4)
        else:
            import lancedb
            tbl = lancedb.connect(f"{root}/lance", storage_options={"region": REGION} if s3 else None).open_table(
                "claim_hnsw")

            def hybrid(i):
                cid = int(qs["h_id"][i])
                excl = [r[0] for r in con.execute(
                    "WITH p AS (SELECT paper FROM g.claim_paper WHERE claim = $c) "
                    "SELECT b FROM g.cites_u WHERE a = (SELECT paper FROM p) UNION SELECT paper FROM p",
                    {"c": cid}).fetchall()]
                return (tbl.search(qs["h_q"][i], vector_column_name="vector").distance_type("cosine").nprobes(3)
                        .ef(100).refine_factor(2).limit(10).select(["id"])
                        .where(f"paper NOT IN ({', '.join(map(str, excl))})", prefilter=True)
                        .distance_range(upper_bound=1 - 0.65).to_arrow()["id"].to_pylist())
            t = time.perf_counter(); first = hybrid(0); res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
            res["first_query_rx_MB"] = round((net_rx() - rx0) / 2**20)
            times.clear(); out = run(hybrid, range(1, len(qs["h_id"]))); stats("", times)
            ids = [str(int(i)) for i in qs["h_id"]]
            tp = sum(len(set(o) & set(hgt[i])) for o, i in zip([first] + out, ids))
            res["recall"] = round(tp / max(1, sum(len(hgt[i]) for i in ids)), 4)
    res["total_s"] = round(time.perf_counter() - t0, 2)
    res["rx_MB"] = round((net_rx() - rx0) / 2**20)
    res["max_rss_MB"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(json.dumps(res), flush=True)


if __name__ == "__main__":
    {"build": lambda: build(sys.argv[2]), "query": lambda: query(sys.argv[2], sys.argv[3].rstrip("/"), sys.argv[4])}[sys.argv[1]]()
