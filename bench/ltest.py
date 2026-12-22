#!/usr/bin/env python3
"""Option A at L: LanceDB (6.8M paper vectors) + DuckDB (176M cites) as files a small container pulls and queries.

Runs on one EC2 instance with a local NVMe disk (bench/aws/ltest.sh). Each query run is a fresh process capped like
a small container (systemd-run: 2 CPUs, MemoryMax 16/8/4 GB) after the page cache is dropped.

    python bench/ltest.py build OUT          # vec_hnsw (IVF_HNSW_SQ) + graph.duckdb + query set under OUT
    python bench/ltest.py build_pq OUT       # vec_pq (IVF_PQ, sqrt(N) partitions, dim/16 sub-vectors), as the AWS post
    python bench/ltest.py query MODE ROOT QDIR   # MODE: hnsw | pq | duck | hybrid; ROOT holds lance/ and graph.duckdb

LTEST_CACHE_GB sets LanceDB's index cache (default 6 GB) so it fits the container; LTEST_LABEL tags the line.
Vector ids are paper gids, so the graph and the vectors share ids (hybrid: nearest papers >= 0.65 that neither
cite nor are cited by the query paper).
"""
import json
import math
import os
import resource
import sys
import time
from pathlib import Path

os.environ.setdefault("LANCE_LOG", "error")
sys.path.insert(0, str(Path(__file__).resolve().parent))

N_Q = 50
DIM = 1024


def io_read():
    """Bytes this process read from storage (page-cache hits excluded)."""
    try:
        for line in open("/proc/self/io"):
            if line.startswith("read_bytes:"):
                return int(line.split()[1])
    except OSError:  # not Linux (local smoke test)
        pass
    return 0


def _reader(src):
    import pyarrow as pa
    import pyarrow.parquet as pq
    schema = pa.schema([("id", pa.int64()), ("kind", pa.string()), ("year", pa.int32()),
                        ("vector", pa.list_(pa.float32(), DIM))])
    f = pq.ParquetFile(src)
    limit = int(os.environ.get("LTEST_ROWS", "0"))  # smoke test only

    def gen():
        seen = 0
        for b in f.iter_batches(batch_size=50_000, columns=["id", "kind", "year", "vec"]):
            if limit and seen >= limit:
                return
            seen += b.num_rows
            yield pa.RecordBatch.from_arrays([b.column(0), b.column(1), b.column(2), b.column(3)], schema=schema)
    return pa.RecordBatchReader.from_batches(schema, gen()), (min(limit, f.metadata.num_rows) if limit else f.metadata.num_rows)


def _table(out, name, **index):
    import lancedb
    from common import Tier
    reader, n = _reader(Tier(os.environ.get("LTEST_TIER", "L")).dir / "vectors.parquet")
    db = lancedb.connect(str(Path(out) / "lance"))
    t = time.perf_counter()
    tbl = db.create_table(name, data=reader, mode="overwrite")
    write_s = time.perf_counter() - t
    t = time.perf_counter()
    tbl.create_index(metric="cosine", vector_column_name="vector", **{k: (v(n) if callable(v) else v) for k, v in index.items()})
    idx_s = time.perf_counter() - t
    t = time.perf_counter()
    tbl.create_scalar_index("id", index_type="BTREE")
    sc_s = time.perf_counter() - t
    d = Path(out) / "lance" / f"{name}.lance"
    size = lambda p: sum(f.stat().st_size for f in p.rglob("*") if f.is_file())  # noqa: E731
    return {"step": f"build_{name}", "rows": n, "write_s": round(write_s, 1), "index_s": round(idx_s, 1),
            "scalar_s": round(sc_s, 1), "table_GB": round(size(d) / 2**30, 2),
            "vector_index_GB": round(sum(size(p) for p in (d / "_indices").iterdir()
                                         if p.is_dir()) / 2**30, 2)}


def build(out):
    import duckdb
    import numpy as np
    import polars as pl
    from common import Tier
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    tier = Tier(os.environ.get("LTEST_TIER", "L"))
    print(json.dumps(_table(out, "vec_hnsw", index_type="IVF_HNSW_SQ", num_partitions=lambda n: math.ceil(n / 250_000),
                            m=16, ef_construction=128)), flush=True)

    t = time.perf_counter()
    (out / "tmp").mkdir(exist_ok=True)
    g = duckdb.connect(str(out / "graph.duckdb"), config={"memory_limit": "40GB", "temp_directory": str(out / "tmp")})
    e = tier.dir / "edges" / "cites.parquet"
    g.execute(f"CREATE TABLE cites AS SELECT src, dst FROM read_parquet('{e}') ORDER BY src")
    g.execute("CREATE TABLE cites_u AS SELECT a, b FROM (SELECT src a, dst b FROM cites UNION ALL "
              "SELECT dst, src FROM cites) ORDER BY a")
    g.execute("CHECKPOINT"); g.close()
    print(json.dumps({"step": "build_graph", "seconds": round(time.perf_counter() - t, 1),
                      "graph_GB": round((out / "graph.duckdb").stat().st_size / 2**30, 2)}), flush=True)

    qids = tier.queries()[:N_Q + 1].tolist()
    gk = pl.read_parquet(tier.dir / "gt_knn.parquet").sort("qid").head(N_Q + 1)
    gh = pl.read_parquet(tier.dir / "gt_hybrid.parquet").sort("qid").head(N_Q + 1)
    gg = json.loads((tier.dir / "gt_graph.json").read_text())["khop2"]
    want = sorted(set(qids) | set(gh["id"].to_list()))
    rows = duckdb.sql(f"SELECT id, vec FROM read_parquet('{tier.dir / 'vectors.parquet'}') "
                      f"WHERE id IN ({', '.join(map(str, want))})").fetchall()
    vec = {int(i): np.asarray(v, np.float32) for i, v in rows}
    np.savez(out / "qset.npz", q=np.stack([vec[i] for i in qids]), gt=np.stack(gk["ids"].to_numpy())[:, :10],
             h_id=gh["id"].to_numpy(), h_q=np.stack([vec[int(i)] for i in gh["id"].to_list()]),
             k2_seeds=np.array(gg["seeds"][:N_Q + 1]), k2_counts=np.array(gg["counts"][:N_Q + 1]))
    (out / "hybrid_gt.json").write_text(json.dumps({str(i): list(map(int, ids)) for i, ids in
                                                    zip(gh["id"].to_list(), gh["ids"].to_list())}))


def build_pq(out):
    print(json.dumps(_table(out, "vec_pq", index_type="IVF_PQ", num_partitions=lambda n: int(math.sqrt(n)),
                            num_sub_vectors=DIM // 16)), flush=True)


def query(mode, root, qdir):
    import numpy as np
    qs = np.load(f"{qdir}/qset.npz")
    hgt = json.loads(Path(f"{qdir}/hybrid_gt.json").read_text())
    Q, GT = qs["q"], qs["gt"]
    cache_gb = float(os.environ.get("LTEST_CACHE_GB", "6"))
    res = {"mode": mode, "label": os.environ.get("LTEST_LABEL", "cold"), "cache_GB": cache_gb}
    io0, t0 = io_read(), time.perf_counter()

    def timed(fn, items):
        lat, out = [], []
        for it in items:
            t = time.perf_counter(); out.append(fn(it)); lat.append(time.perf_counter() - t)
        return out, np.array(lat) * 1000

    def put(prefix, lat, io_before):
        res[f"{prefix}p50_ms"] = round(float(np.median(lat)), 1)
        res[f"{prefix}p95_ms"] = round(float(np.percentile(lat, 95)), 1)
        res[f"{prefix}read_MB_per_q"] = round((io_read() - io_before) / 2**20 / len(lat), 2)

    def first(fn, arg):
        t = time.perf_counter(); r = fn(arg)
        res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
        res["first_read_MB"] = round((io_read() - io0) / 2**20)
        return r

    def recall(outs, gts):
        return round(sum(len(set(o) & set(g)) for o, g in zip(outs, gts)) / (10 * len(gts)), 4)

    tbl = con = None
    if mode in ("hnsw", "pq", "hybrid"):
        t = time.perf_counter(); import lancedb; res["import_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        db = lancedb.connect(f"{root}/lance", session=lancedb.Session(index_cache_size_bytes=int(cache_gb * 2**30)))
        tbl = db.open_table("vec_pq" if mode == "pq" else "vec_hnsw")
        res["open_ms"] = round((time.perf_counter() - t) * 1000)
    if mode in ("duck", "hybrid"):
        t = time.perf_counter(); import duckdb; res["duck_import_ms"] = round((time.perf_counter() - t) * 1000)
        t = time.perf_counter()
        con = duckdb.connect(config={"threads": 2})
        con.execute(f"ATTACH '{root}/graph.duckdb' AS g (READ_ONLY)")
        res["duck_open_ms"] = round((time.perf_counter() - t) * 1000)

    def knn(q, nprobes, refine, ef=100):
        return (tbl.search(q, vector_column_name="vector").distance_type("cosine").nprobes(nprobes).ef(ef)
                .refine_factor(refine).limit(10).select(["id"]).to_arrow()["id"].to_pylist())

    if mode in ("hnsw", "pq"):
        sweep = [(5, 2), (10, 2), (20, 2)] if mode == "hnsw" else [(50, 10), (100, 50)]
        f0 = first(lambda q: knn(q, *sweep[1 if mode == "hnsw" else 0]), Q[0])
        for np_, rf in sweep:
            io1 = io_read()
            out, lat = timed(lambda q: knn(q, np_, rf), list(Q[1:]))
            put(f"np{np_}r{rf}_", lat, io1)
            res[f"np{np_}r{rf}_recall@10"] = recall(out, GT[1:])
        res["first_correct@10"] = recall([f0], GT[:1])
    elif mode == "duck":
        k2 = ("WITH h1 AS (SELECT dst FROM g.cites WHERE src = $g) "
              "SELECT count(DISTINCT x) FROM (SELECT dst x FROM h1 UNION ALL SELECT c.dst FROM g.cites c SEMI JOIN h1 "
              "ON c.src = h1.dst) WHERE x <> $g")
        f = lambda s: con.execute(k2, {"g": int(s)}).fetchone()[0]  # noqa: E731
        seeds, counts = qs["k2_seeds"], qs["k2_counts"]
        f0 = first(f, seeds[0]); io1 = io_read()
        out, lat = timed(f, list(seeds[1:])); put("", lat, io1)
        res["correct"] = round(sum(int(o == c) for o, c in zip([f0] + out, counts)) / len(counts), 4)
    else:
        ids = [int(i) for i in qs["h_id"]]

        def hybrid(i):
            p = ids[i]
            excl = [p] + [r[0] for r in con.execute("SELECT b FROM g.cites_u WHERE a = $p", {"p": p}).fetchall()]
            return (tbl.search(qs["h_q"][i], vector_column_name="vector").distance_type("cosine").nprobes(10).ef(100)
                    .refine_factor(2).limit(10).select(["id"]).where(f"id NOT IN ({', '.join(map(str, excl))})",
                                                                     prefilter=True)
                    .distance_range(upper_bound=1 - 0.65).to_arrow()["id"].to_pylist())
        f0 = first(hybrid, 0); io1 = io_read()
        out, lat = timed(hybrid, range(1, len(ids))); put("", lat, io1)
        tp = sum(len(set(o) & set(hgt[str(i)])) for o, i in zip([f0] + out, ids))
        res["recall"] = round(tp / max(1, sum(len(hgt[str(i)]) for i in ids)), 4)
    res["total_s"] = round(time.perf_counter() - t0, 2)
    res["read_MB"] = round((io_read() - io0) / 2**20)
    res["max_rss_MB"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    print(json.dumps(res), flush=True)


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "build":
        build(sys.argv[2])
    elif cmd == "build_pq":
        build_pq(sys.argv[2])
    else:
        query(sys.argv[2], sys.argv[3].rstrip("/"), sys.argv[4])
