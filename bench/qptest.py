#!/usr/bin/env python3
"""Qdrant quantization + plain-SQL Postgres graph at L, as small containers (bench/aws/qptest.sh).

Qdrant 1.20 holds the 6.8M paper vectors (originals memory=cold on NVMe, the quantized copy pinned in RAM, HNSW
cached); each variant is one quantization config, applied with update_collection (Qdrant rebuilds the segments).
Postgres 18 holds the 176M cites as a plain table with two B-tree indexes, no extension. Each query run talks to
containers restarted with a memory cap after the page cache is dropped; container memory comes from its cgroup.

    python bench/qptest.py qload OUT            # query set under OUT; collection (first variant) + upload
    python bench/qptest.py pgload               # cites table, indexes, VACUUM ANALYZE
    python bench/qptest.py qindex VARIANT       # set the variant's quantization, build, wait until green
    python bench/qptest.py qquery VARIANT OUT   # kNN sweep, filters, hybrid (exclusions from Postgres), QPS
    python bench/qptest.py pgquery OUT          # 2-hop, neighbours, shortest path, 16-client QPS
    python bench/qptest.py ingest OUT           # upsert(wait) -> search -> edges in Postgres, 4 workers

QP_CAP_GB / QP_QD_CG / QP_PG_CG (cgroup dirs of the containers) and QP_LABEL tag the output lines.
"""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

COL = "paper"
QD = dict(host="localhost", port=6333, grpc_port=6334, prefer_grpc=True, timeout=1200)
PG = "host=localhost port=5432 user=postgres dbname=postgres"
N_Q = 100
DIM = 1024
SWEEP = [(100, 2.0), (100, 4.0), (200, 8.0)]   # (hnsw_ef, oversampling); rescore with the originals


def tier():
    from common import Tier
    return Tier(os.environ.get("QP_TIER", "L"))


def variant_config(name):
    from qdrant_client import models as m
    pinned = m.Memory.PINNED
    return {
        "tq4": m.TurboQuantization(turbo=m.TurboQuantQuantizationConfig(bits=m.TurboQuantBitSize.BITS4, memory=pinned)),
        "tq2": m.TurboQuantization(turbo=m.TurboQuantQuantizationConfig(bits=m.TurboQuantBitSize.BITS2, memory=pinned)),
        "bq2a": m.BinaryQuantization(binary=m.BinaryQuantizationConfig(
            encoding=m.BinaryQuantizationEncoding.TWO_BITS,
            query_encoding=m.BinaryQuantizationQueryEncoding.SCALAR8BITS, memory=pinned)),
        "int8": m.ScalarQuantization(scalar=m.ScalarQuantizationConfig(type=m.ScalarType.INT8, quantile=0.99,
                                                                        memory=pinned)),
    }[name]


def cgroup_mem(path):
    """Peak and current anon/file bytes of a container's cgroup (empty when not given or not Linux)."""
    if not path:
        return {}
    p = Path(path)
    out = {}
    try:
        out["peak_GB"] = round(int((p / "memory.peak").read_text()) / 2**30, 2)
        stat = dict(line.split() for line in (p / "memory.stat").read_text().splitlines())
        out["anon_GB"] = round(int(stat["anon"]) / 2**30, 2)
        out["file_GB"] = round(int(stat["file"]) / 2**30, 2)
    except OSError:
        pass
    return out


def emit(d):
    d.setdefault("label", os.environ.get("QP_LABEL", ""))
    if os.environ.get("QP_CAP_GB"):
        d.setdefault("cap_GB", float(os.environ["QP_CAP_GB"]))
    print(json.dumps(d), flush=True)


def lat_stats(prefix, lat_s, res):
    lat = np.array(lat_s) * 1000
    res[f"{prefix}p50_ms"] = round(float(np.median(lat)), 1)
    res[f"{prefix}p95_ms"] = round(float(np.percentile(lat, 95)), 1)


def recall(outs, gts, k=10):
    tot = sum(min(k, len(g)) for g in gts)
    return round(sum(len(set(o[:k]) & set(list(g)[:k])) for o, g in zip(outs, gts)) / max(1, tot), 4)


def qps(fn, items, threads, seconds):
    stop, n, lat = time.time() + seconds, [0], []
    lock = threading.Lock()

    def worker(w):
        i = w
        while time.time() < stop:
            t = time.perf_counter(); fn(items[i % len(items)]); d = time.perf_counter() - t
            with lock:
                n[0] += 1; lat.append(d)
            i += threads
    t0 = time.time()
    with ThreadPoolExecutor(threads) as ex:
        list(ex.map(worker, range(threads)))
    return n[0] / (time.time() - t0), lat


# ------------------------------------------------------------------ load
def qload(out):
    import duckdb
    import polars as pl
    import pyarrow.parquet as pq
    from qdrant_client import QdrantClient, models as m
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    t = tier()
    src = t.dir / "vectors.parquet"
    qids = t.queries()[:N_Q].tolist()
    gk = pl.read_parquet(t.dir / "gt_knn.parquet").sort("qid").head(N_Q)
    gf = pl.read_parquet(t.dir / "gt_filter.parquet").filter(pl.col("qid") < N_Q).sort("filter", "qid")
    gh = pl.read_parquet(t.dir / "gt_hybrid.parquet").sort("qid").head(N_Q)
    want = sorted(set(qids) | set(gh["id"].to_list()))
    rows = duckdb.sql(f"SELECT id, vec FROM read_parquet('{src}') WHERE id IN ({', '.join(map(str, want))})").fetchall()
    vec = {int(i): np.asarray(v, np.float32) for i, v in rows}
    gg = json.loads((t.dir / "gt_graph.json").read_text())
    np.savez(out / "qset.npz", q=np.stack([vec[i] for i in qids]), gt=np.stack(gk["ids"].to_numpy())[:, :10],
             h_id=gh["id"].to_numpy(), h_q=np.stack([vec[int(i)] for i in gh["id"].to_list()]))
    (out / "gt.json").write_text(json.dumps({
        "filters": {f: [list(map(int, ids))[:10] for ids in g["ids"].to_list()]
                    for (f,), g in gf.group_by("filter", maintain_order=True)},
        "hybrid": {str(i): list(map(int, ids)) for i, ids in zip(gh["id"].to_list(), gh["ids"].to_list())},
        "khop2": gg["khop2"], "path": gg["path"], "manifest_filters": t.manifest["filters"]}))

    c = QdrantClient(**QD)
    v0 = os.environ.get("QP_FIRST", "tq4")
    c.create_collection(COL, vectors_config=m.VectorParams(size=DIM, distance=m.Distance.COSINE, memory=m.Memory.COLD),
                        hnsw_config=m.HnswConfigDiff(m=16, ef_construct=128),
                        quantization_config=variant_config(v0),
                        optimizers_config=m.OptimizersConfigDiff(indexing_threshold=0))
    c.create_payload_index(COL, "kind", field_schema=m.PayloadSchemaType.KEYWORD, wait=True)
    c.create_payload_index(COL, "year", field_schema=m.PayloadSchemaType.INTEGER, wait=True)
    f = pq.ParquetFile(src)
    limit = int(os.environ.get("QP_ROWS", "0"))  # smoke test only

    def rows_iter():
        seen = 0
        for b in f.iter_batches(batch_size=20_000, columns=["id", "kind", "year", "vec"]):
            if limit and seen >= limit:
                return
            seen += b.num_rows
            V = b.column(3).flatten().to_numpy(zero_copy_only=False).reshape(-1, DIM)
            for i, k, y, v in zip(b.column(0).to_pylist(), b.column(1).to_pylist(), b.column(2).to_pylist(), V):
                yield i, {"kind": k, "year": y}, v
    t0 = time.perf_counter()
    it = rows_iter()
    batch = 50_000
    while True:  # upload_collection per 50k block: bounded memory, 4 upload processes
        block = [r for _, r in zip(range(batch), it)]
        if not block:
            break
        c.upload_collection(COL, ids=[r[0] for r in block], payload=[r[1] for r in block],
                            vectors=np.stack([r[2] for r in block]), batch_size=512, parallel=4, wait=True)
    emit({"step": "qdrant_upload", "variant": v0, "seconds": round(time.perf_counter() - t0, 1),
          "points": c.count(COL, exact=True).count})


def pgload():
    import psycopg
    import pyarrow.csv as pc
    import pyarrow.parquet as pq
    import io
    src = tier().dir / "edges" / "cites.parquet"
    with psycopg.connect(PG, autocommit=True) as con:
        con.execute("DROP TABLE IF EXISTS cites")
        con.execute("CREATE TABLE cites (src bigint NOT NULL, dst bigint NOT NULL)")
    f = pq.ParquetFile(src)
    groups = list(range(f.num_row_groups))
    limit = int(os.environ.get("QP_ROWS", "0"))
    if limit:
        groups = groups[:max(1, limit // max(1, f.metadata.row_group(0).num_rows))]
    t0 = time.perf_counter()

    def load(part):
        ff = pq.ParquetFile(src)
        with psycopg.connect(PG) as con, con.cursor() as cur:
            cur.execute("SET synchronous_commit = off")
            with cur.copy("COPY cites (src, dst) FROM STDIN (FORMAT csv)") as cp:
                for g in part:
                    buf = io.BytesIO()
                    pc.write_csv(ff.read_row_group(g, columns=["src", "dst"]), buf,
                                 pc.WriteOptions(include_header=False))
                    cp.write(buf.getvalue())
            con.commit()
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(load, [groups[i::4] for i in range(4)]))
    copy_s = time.perf_counter() - t0
    with psycopg.connect(PG, autocommit=True) as con:
        con.execute("SET maintenance_work_mem = '4GB'"); con.execute("SET max_parallel_maintenance_workers = 7")
        t = time.perf_counter()
        con.execute("CREATE INDEX cites_src ON cites (src, dst)")
        con.execute("CREATE INDEX cites_dst ON cites (dst, src)")
        idx_s = time.perf_counter() - t
        t = time.perf_counter(); con.execute("VACUUM (ANALYZE) cites"); vac_s = time.perf_counter() - t
        n = con.execute("SELECT count(*) FROM cites").fetchone()[0]
        sz = con.execute("SELECT pg_table_size('cites'), pg_indexes_size('cites')").fetchone()
    emit({"step": "pg_load", "rows": n, "copy_s": round(copy_s, 1), "index_s": round(idx_s, 1),
          "vacuum_s": round(vac_s, 1), "table_GB": round(sz[0] / 2**30, 2), "indexes_GB": round(sz[1] / 2**30, 2)})


def qindex(variant):
    from qdrant_client import QdrantClient, models as m
    c = QdrantClient(**QD)
    n = c.count(COL, exact=True).count
    t0 = time.perf_counter()
    if variant == os.environ.get("QP_FIRST", "tq4") and c.get_collection(COL).config.optimizer_config.indexing_threshold == 0:
        c.update_collection(COL, optimizers_config=m.OptimizersConfigDiff(indexing_threshold=10_000))
    else:
        c.update_collection(COL, quantization_config=variant_config(variant))
    seen_busy, green_run = False, 0
    while True:  # wait until the optimizer has started and finished, with every vector indexed
        time.sleep(3)
        info = c.get_collection(COL)
        busy = info.status != m.CollectionStatus.GREEN
        seen_busy |= busy
        green_run = 0 if busy else green_run + 1
        if (seen_busy or time.perf_counter() - t0 > 180) and green_run >= 3 and (info.indexed_vectors_count or 0) >= n:
            break
    emit({"step": "qdrant_index", "variant": variant, "seconds": round(time.perf_counter() - t0, 1), "points": n,
          "indexed": info.indexed_vectors_count})


# ------------------------------------------------------------------ queries
def qquery(variant, out):
    import psycopg
    from qdrant_client import QdrantClient, models as m
    qs = np.load(f"{out}/qset.npz"); gt = json.loads(Path(f"{out}/gt.json").read_text())
    Q, GT = qs["q"], qs["gt"]
    res = {"step": "qdrant_query", "variant": variant}
    c = QdrantClient(**QD)

    def search(q, ef, os_, flt=None, thr=None, k=10):
        r = c.query_points(COL, query=q, limit=k, query_filter=flt, score_threshold=thr, with_payload=False,
                           search_params=m.SearchParams(hnsw_ef=ef, quantization=m.QuantizationSearchParams(
                               rescore=True, oversampling=os_)))
        return [p.id for p in r.points]

    t = time.perf_counter(); f0 = search(Q[0], *SWEEP[0]); res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
    res["first_correct@10"] = recall([f0], GT[:1])
    for ef, os_ in SWEEP:
        lat, outs = [], []
        for q in Q[1:]:
            t = time.perf_counter(); outs.append(search(q, ef, os_)); lat.append(time.perf_counter() - t)
        key = f"ef{ef}os{os_:g}_"
        lat_stats(key, lat, res); res[f"{key}recall@10"] = recall(outs, GT[1:])
    for name, d in gt["manifest_filters"].items():
        must = ([m.FieldCondition(key="kind", match=m.MatchValue(value=d["kind"]))] if d.get("kind") else []) + \
               ([m.FieldCondition(key="year", range=m.Range(gte=int(d["year_min"])))] if d.get("year_min") else [])
        lat, outs = [], []
        for q in Q:
            t = time.perf_counter(); outs.append(search(q, 100, 4.0, m.Filter(must=must))); lat.append(time.perf_counter() - t)
        lat_stats(f"f_{name}_", lat, res); res[f"f_{name}_recall@10"] = recall(outs, gt["filters"][name])
    with psycopg.connect(PG) as pg:
        lat, outs, ids = [], [], [int(i) for i in qs["h_id"]]
        for i, p in enumerate(ids):
            t = time.perf_counter()
            excl = [p] + [r[0] for r in pg.execute(
                "SELECT dst FROM cites WHERE src = %s UNION SELECT src FROM cites WHERE dst = %s", (p, p)).fetchall()]
            outs.append(search(qs["h_q"][i], 100, 4.0, m.Filter(must_not=[m.HasIdCondition(has_id=excl)]), thr=0.65))
            lat.append(time.perf_counter() - t)
        lat_stats("hybrid_", lat, res)
        tp = sum(len(set(o) & set(gt["hybrid"][str(i)])) for o, i in zip(outs, ids))
        res["hybrid_recall"] = round(tp / max(1, sum(len(gt["hybrid"][str(i)]) for i in ids)), 4)
    rate, lat = qps(lambda q: search(q, *SWEEP[0]), list(Q), threads=8, seconds=10)
    res["qps_8clients"] = round(rate, 1); lat_stats("qps_", lat, res)
    res["qdrant_mem"] = cgroup_mem(os.environ.get("QP_QD_CG"))
    emit(res)


def bfs_len(cur, a, b, max_hops, cap=300_000):
    """Shortest undirected path length via bidirectional BFS, one SQL neighbour query per hop (None if > max)."""
    if a == b:
        return 0
    seen = [{a}, {b}]; front = [{a}, {b}]; depth = 0
    while depth < max_hops:
        s = 0 if len(front[0]) <= len(front[1]) else 1
        if len(front[s]) > cap:
            return "gave_up"
        arr = list(front[s])
        nb = {r[0] for r in cur.execute("SELECT dst FROM cites WHERE src = ANY(%s) UNION SELECT src FROM cites "
                                        "WHERE dst = ANY(%s)", (arr, arr)).fetchall()}
        depth += 1
        if nb & seen[1 - s]:
            return depth
        new = nb - seen[s]
        if not new:
            return None
        seen[s] |= new; front[s] = new
    return None


def pgquery(out):
    import psycopg
    gt = json.loads(Path(f"{out}/gt.json").read_text())
    res = {"step": "pg_query"}
    k2 = ("SELECT count(DISTINCT x) FROM (SELECT dst x FROM cites WHERE src = %(g)s UNION ALL "
          "SELECT c2.dst FROM cites c1 JOIN cites c2 ON c2.src = c1.dst WHERE c1.src = %(g)s) t WHERE x <> %(g)s")
    nbq = "SELECT dst FROM cites WHERE src = %(g)s UNION SELECT src FROM cites WHERE dst = %(g)s"
    seeds, counts = gt["khop2"]["seeds"][:N_Q], gt["khop2"]["counts"][:N_Q]
    with psycopg.connect(PG, autocommit=True) as con:
        t = time.perf_counter(); r0 = con.execute(k2, {"g": seeds[0]}).fetchone()[0]
        res["first_query_ms"] = round((time.perf_counter() - t) * 1000)
        lat, outs = [], [r0]
        for s in seeds[1:]:
            t = time.perf_counter(); outs.append(con.execute(k2, {"g": s}).fetchone()[0]); lat.append(time.perf_counter() - t)
        lat_stats("k2_", lat, res); res["k2_correct"] = round(sum(o == c for o, c in zip(outs, counts)) / len(counts), 4)
        lat = []
        for s in seeds:
            t = time.perf_counter(); con.execute(nbq, {"g": s}).fetchall(); lat.append(time.perf_counter() - t)
        lat_stats("nb_", lat, res)
        pairs, lens = gt["path"]["pairs"][:20], gt["path"]["lengths"][:20]
        lat, ok, gave = [], 0, 0
        with con.cursor() as cur:
            cur.execute("SET statement_timeout = '20s'")
            for (a, b), L in zip(pairs, lens):
                t = time.perf_counter()
                try:
                    got = bfs_len(cur, a, b, gt["path"]["max_hops"])
                except psycopg.errors.QueryCanceled:
                    got = "timeout"
                lat.append(time.perf_counter() - t)
                ok += int(got == L); gave += int(got in ("gave_up", "timeout"))
        lat_stats("path_", lat, res); res["path_correct"] = round(ok / len(pairs), 4); res["path_gave_up"] = gave
    conns = {}

    def k2c(s):
        tid = threading.get_ident()
        if tid not in conns:
            conns[tid] = psycopg.connect(PG, autocommit=True)
        return conns[tid].execute(k2, {"g": s}).fetchone()[0]
    rate, lat = qps(k2c, seeds, threads=16, seconds=15)
    for cn in conns.values():
        cn.close()
    res["k2_qps_16clients"] = round(rate, 1); lat_stats("k2_qps_", lat, res)
    res["pg_mem"] = cgroup_mem(os.environ.get("QP_PG_CG"))
    emit(res)


# ------------------------------------------------------------------ ingest
def ingest(out, n_items=2000, workers=4):
    """Simulated claim ingest. Items come in near-duplicate pairs handled by the same worker, in order: the second
    of each pair must find the first in its pre-insert search (a write is visible to the next search)."""
    import psycopg
    from qdrant_client import QdrantClient, models as m
    qs = np.load(f"{out}/qset.npz")
    base = np.concatenate([qs["q"], qs["h_q"]])
    rng = np.random.default_rng(7)
    with psycopg.connect(PG, autocommit=True) as con:
        con.execute("CREATE TABLE IF NOT EXISTS claims_new (id bigint PRIMARY KEY, created timestamptz DEFAULT now())")
        con.execute("CREATE TABLE IF NOT EXISTS similar_to (src bigint, dst bigint, sim real, PRIMARY KEY (src, dst))")
    items = []
    for p in range(n_items // 2):
        v = base[p % len(base)] + rng.normal(0, 0.02, DIM).astype(np.float32); v /= np.linalg.norm(v)
        w = v + rng.normal(0, 0.005, DIM).astype(np.float32); w /= np.linalg.norm(w)
        items.append([(100_000_000 + 2 * p, v), (100_000_000 + 2 * p + 1, w)])
    steps = {"search_before": [], "upsert": [], "pg": [], "search_after": []}
    found_pair, visible, lock = [0], [0], threading.Lock()
    sp = m.SearchParams(hnsw_ef=100, quantization=m.QuantizationSearchParams(rescore=True, oversampling=4.0))

    def work(pairs):
        c = QdrantClient(**QD); pg = psycopg.connect(PG)
        for pair in pairs:
            for j, (cid, v) in enumerate(pair):
                t = time.perf_counter()
                near = c.query_points(COL, query=v, limit=10, score_threshold=0.65, search_params=sp).points
                t1 = time.perf_counter()
                c.upsert(COL, points=[m.PointStruct(id=cid, vector=v.tolist(), payload={"kind": "new", "year": 2026})],
                         wait=True)
                t2 = time.perf_counter()
                with pg.transaction():
                    pg.execute("INSERT INTO claims_new (id) VALUES (%s) ON CONFLICT DO NOTHING", (cid,))
                    with pg.cursor() as cur:
                        cur.executemany("INSERT INTO similar_to VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                                        [(cid, int(p.id), float(p.score)) for p in near])
                t3 = time.perf_counter()
                again = c.query_points(COL, query=v, limit=1, search_params=sp).points
                t4 = time.perf_counter()
                with lock:
                    for k, d in zip(steps, (t1 - t, t2 - t1, t3 - t2, t4 - t3)):
                        steps[k].append(d)
                    visible[0] += int(bool(again) and again[0].id == cid)
                    if j == 1:
                        found_pair[0] += int(any(p.id == pair[0][0] for p in near))
        pg.close()
    t0 = time.perf_counter()
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(work, [items[i::workers] for i in range(workers)]))
    wall = time.perf_counter() - t0
    res = {"step": "ingest", "items": n_items, "workers": workers, "items_per_s": round(n_items / wall, 1),
           "visible_right_after_write": round(visible[0] / n_items, 4),
           "pair_found_by_next_search": round(found_pair[0] / (n_items // 2), 4)}
    for k, v in steps.items():
        lat_stats(f"{k}_", v, res)
    c = QdrantClient(**QD)
    res["qdrant_new_points"] = c.count(COL, count_filter=m.Filter(must=[m.FieldCondition(
        key="kind", match=m.MatchValue(value="new"))]), exact=True).count
    with psycopg.connect(PG) as con:
        res["pg_new_claims"] = con.execute("SELECT count(*) FROM claims_new").fetchone()[0]
        res["pg_new_edges"] = con.execute("SELECT count(*) FROM similar_to").fetchone()[0]
    res["qdrant_mem"] = cgroup_mem(os.environ.get("QP_QD_CG"))
    emit(res)


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    {"qload": qload, "pgload": pgload, "qindex": qindex, "qquery": qquery, "pgquery": pgquery,
     "ingest": ingest}[cmd](*args)
