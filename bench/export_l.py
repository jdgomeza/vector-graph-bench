#!/usr/bin/env python3
"""Tier L: 6.8M OpenAlex paper vectors + the 176M-edge citation graph, for EC2.

    uv run --group bench --group gt python bench/export_l.py        # writes data/bench/L/

Inputs (see README "Building L from public OpenAlex data"), overridable with environment variables:
  OA_VECTORS  directory of parquet files: id (OpenAlex W id), title_abstract FLOAT[1024] (unit length)
  OA_REFS     directory of parquet files (searched recursively): id (citing W id), refs LIST of cited W ids
  OA_WORKS    directory of OpenAlex works parquet files (*_part_*.parquet): id, year, primary_topic_id, refs

Same layout as export.py where it applies, with papers in place of claims:
  vectors.parquet   id (= paper gid), key (W id), kind (primary topic id), year, paper_key (= key), vec
  queries/gt_*      1,000 query papers; exact top-100 (top-200 kept for the hybrid answer), filters, range
  nodes/paper.parquet, edges/cites.parquet (src, dst gids; no keys, to keep 176M rows small)
  gt_graph.json     khop2, path, pagerank, wcc over cites;  gt_hybrid.parquet: nearest papers that neither
                    cite nor are cited by the query paper ("missing citation" candidates)
Memory-bounded: vectors are streamed file by file (never all 28 GB at once); exact search runs on the GPU
chunk by chunk with a running top-k.
"""
import json
import time
from pathlib import Path

import duckdb
import numpy as np
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import torch

import os

ROOT = Path(__file__).resolve().parent.parent
# BENCH_FILES=10 BENCH_TIER=Lmini: the first N vector files only (~5k papers each) and only their own reference
# lists, for testing the L code paths locally.
TIER = os.environ.get("BENCH_TIER", "L")
LIMIT = int(os.environ.get("BENCH_FILES", "0")) or None
OUT = ROOT / "data" / "bench" / TIER
VEC = Path(os.environ.get("OA_VECTORS", ROOT / "data" / "openalex" / "vectors"))
REFS = Path(os.environ.get("OA_REFS", ROOT / "data" / "openalex" / "refs"))
MIRROR = Path(os.environ.get("OA_WORKS", ROOT / "data" / "openalex" / "works"))  # OpenAlex works snapshot (Parquet)
DIM, SEED, NQ, KGT, KPOOL, KF = 1024, 42, 1000, 100, 200, 10
RANGE_T, RANGE_IDS_T = (0.65, 0.70, 0.80), 0.80
MAX_HOPS, NSEEDS, DAMPING, ITERS = 6, 200, 0.85, 20
DEV = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"


def log(m):
    print(f"[{time.strftime('%H:%M:%S')}] {m}", flush=True)


def con():
    return duckdb.connect(config={"memory_limit": "12GB", "threads": "8", "temp_directory": str(OUT / ".tmp")})


def main():
    t0 = time.time()
    (OUT / "nodes").mkdir(parents=True, exist_ok=True); (OUT / "edges").mkdir(exist_ok=True)
    files = sorted(VEC.glob("*.parquet"))[:LIMIT]
    c = con()

    # 1. ids in file order -> dense ids; metadata (year, primary topic) from the newest works-snapshot row.
    log(f"ids from {len(files)} vector files")
    c.execute(f"""CREATE TABLE vid AS SELECT (row_number() OVER () - 1)::BIGINT AS id, id AS key
                  FROM read_parquet({[str(f) for f in files]}, file_row_number = true)""")
    n = c.execute("SELECT count(*) FROM vid").fetchone()[0]
    log(f"{n:,} vectors; joining works metadata")
    c.execute(f"""CREATE TABLE meta AS SELECT v.id, v.key, m.primary_topic_id AS kind, m.year::INT AS year
                  FROM vid v LEFT JOIN (
                      SELECT id, primary_topic_id, year FROM read_parquet('{MIRROR}/*_part_*.parquet', filename = true)
                      WHERE id IN (SELECT key FROM vid)
                      QUALIFY row_number() OVER (PARTITION BY id ORDER BY filename DESC) = 1) m ON m.id = v.key
                  ORDER BY v.id""")
    top = c.execute("SELECT kind, count(*) FROM meta WHERE kind IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 1").fetchone()[0]
    filters = {"recent": {"kind": None, "year_min": 2025}, "topic": {"kind": top, "year_min": None},
               "topic_recent": {"kind": top, "year_min": 2025}}
    c.execute(f"COPY (SELECT id, key, kind, year FROM meta ORDER BY id) TO '{OUT}/.meta.parquet' (FORMAT parquet)")
    meta = pl.read_parquet(OUT / ".meta.parquet")
    kinds, years = meta["kind"].to_numpy(), meta["year"].fill_null(0).to_numpy()
    masks = {"recent": years >= 2025, "topic": kinds == top, "topic_recent": (kinds == top) & (years >= 2025)}

    # 2. queries: sample ids, fetch their vectors in one streaming pass.
    rng = np.random.default_rng(SEED)
    qids = np.sort(rng.choice(n, NQ, replace=False))
    Q = np.zeros((NQ, DIM), np.float32)
    want = {int(i): j for j, i in enumerate(qids)}
    base = 0
    for f in files:
        t = pq.read_table(f, columns=["title_abstract"])
        m = len(t)
        hit = [(i - base, want[i]) for i in range(base, base + m) if i in want] if any(base <= q < base + m for q in qids) else []
        if hit:
            arr = np.asarray(t.column(0).combine_chunks().flatten(), np.float32).reshape(m, DIM)
            for r, j in hit:
                Q[j] = arr[r]
        base += m
    Q /= np.linalg.norm(Q, axis=1, keepdims=True)

    # 3. stream: write vectors.parquet and run exact search chunk by chunk.
    log("streaming vectors + exact ground truth")
    Qt = torch.from_numpy(Q).to(DEV)
    best_s = torch.full((NQ, KPOOL), -2.0, device=DEV); best_i = torch.full((NQ, KPOOL), -1, dtype=torch.long, device=DEV)
    fbest = {k: (torch.full((NQ, KF), -2.0, device=DEV), torch.full((NQ, KF), -1, dtype=torch.long, device=DEV)) for k in masks}
    counts = {t: torch.zeros(NQ, dtype=torch.long, device=DEV) for t in RANGE_T}
    rids = [[] for _ in range(NQ)]
    schema = pa.schema([("id", pa.int64()), ("key", pa.string()), ("kind", pa.string()), ("year", pa.int32()),
                        ("paper_key", pa.string()), ("vec", pa.list_(pa.float32(), DIM))])
    w = pq.ParquetWriter(OUT / "vectors.parquet", schema, compression="zstd")
    base = 0
    for fi, f in enumerate(files):
        t = pq.read_table(f, columns=["title_abstract"])
        m = len(t)
        arr = np.asarray(t.column(0).combine_chunks().flatten(), np.float32).reshape(m, DIM)
        arr = arr / np.linalg.norm(arr, axis=1, keepdims=True)  # the Arrow-backed view is read-only
        sl = meta.slice(base, m)
        w.write_table(pa.table({"id": sl["id"].to_numpy(), "key": sl["key"].to_list(), "kind": sl["kind"].to_list(),
                                "year": sl["year"].to_numpy(), "paper_key": sl["key"].to_list(),
                                "vec": pa.FixedSizeListArray.from_arrays(pa.array(arr.ravel()), DIM)}, schema=schema))
        V = torch.from_numpy(arr).to(DEV)
        S = Qt @ V.T
        ids = torch.arange(base, base + m, device=DEV).expand(NQ, m)
        s, j = torch.topk(torch.cat([best_s, S], 1), KPOOL, dim=1)
        best_i = torch.gather(torch.cat([best_i, ids], 1), 1, j); best_s = s
        for k, mk in masks.items():
            mm = torch.from_numpy(mk[base:base + m]).to(DEV)
            fs, fi_ = fbest[k]
            s, j = torch.topk(torch.cat([fs, S.masked_fill(~mm, -2.0)], 1), KF, dim=1)
            fbest[k] = (s, torch.gather(torch.cat([fi_, ids], 1), 1, j))
        for tt in RANGE_T:
            counts[tt] += (S >= tt).sum(1)
        hit = (S >= RANGE_IDS_T).nonzero().cpu().numpy()
        for qi, col in hit:
            rids[qi].append(base + int(col))
        base += m
        if fi % 100 == 0:
            log(f"  {base:,}/{n:,}")
    w.close()

    pl.DataFrame({"qid": np.arange(NQ), "id": qids}).write_parquet(OUT / "queries.parquet")
    bs, bi = best_s.cpu().numpy(), best_i.cpu().numpy()
    pl.DataFrame({"qid": np.arange(NQ), "ids": bi[:, :KGT], "sims": bs[:, :KGT]}).write_parquet(OUT / "gt_knn.parquet")
    pl.DataFrame([{"qid": q, "filter": k, "ids": fbest[k][1][q].tolist(), "sims": fbest[k][0][q].tolist()}
                  for k in masks for q in range(NQ)]).write_parquet(OUT / "gt_filter.parquet")
    pl.DataFrame([{"qid": q, "t": tt, "n": int(counts[tt][q]), "ids": rids[q] if tt == RANGE_IDS_T else None}
                  for q in range(NQ) for tt in RANGE_T],
                 schema={"qid": pl.Int64, "t": pl.Float64, "n": pl.Int64, "ids": pl.List(pl.Int64)}).write_parquet(OUT / "gt_range.parquet")

    # 4. citation graph: papers with vectors keep their vector id as gid; other works follow.
    log("citation graph")
    only = "WHERE id IN (SELECT key FROM vid)" if LIMIT else ""
    c.execute(f"""CREATE TABLE e AS SELECT DISTINCT id AS s, unnest(refs) AS d FROM read_parquet('{REFS}/**/*.parquet') {only}""")
    c.execute("""CREATE TABLE other AS SELECT k AS key, (SELECT count(*) FROM vid) + row_number() OVER (ORDER BY k) - 1 AS gid
                 FROM (SELECT s AS k FROM e UNION SELECT d FROM e) u ANTI JOIN vid ON vid.key = u.k""")
    c.execute("CREATE TABLE gid AS SELECT key, id AS gid FROM vid UNION ALL SELECT key, gid FROM other")
    c.execute(f"""COPY (SELECT a.gid AS src, b.gid AS dst FROM e JOIN gid a ON a.key = e.s JOIN gid b ON b.key = e.d
                        WHERE a.gid <> b.gid ORDER BY 1, 2) TO '{OUT}/edges/cites.parquet' (FORMAT parquet)""")
    c.execute(f"""COPY (SELECT g.gid, g.key, m.year FROM gid g LEFT JOIN meta m ON m.key = g.key ORDER BY g.gid)
                  TO '{OUT}/nodes/paper.parquet' (FORMAT parquet)""")
    ne, nn = c.execute(f"SELECT count(*) FROM '{OUT}/edges/cites.parquet'").fetchone()[0], c.execute("SELECT count(*) FROM gid").fetchone()[0]
    log(f"{nn:,} paper nodes, {ne:,} cites edges")

    # 5. graph ground truth: DuckDB for k-hop, scipy for BFS/WCC, numpy for PageRank.
    import scipy.sparse as sp
    from scipy.sparse.csgraph import connected_components, dijkstra
    ed = c.execute(f"SELECT src, dst FROM '{OUT}/edges/cites.parquet'").fetchnumpy()
    src, dst = ed["src"], ed["dst"]
    A = sp.csr_matrix((np.ones(len(src), np.int8), (src, dst)), shape=(nn, nn))
    U = (A + A.T).tocsr()
    has_out = np.flatnonzero(np.diff(A.indptr) > 0)
    seeds = rng.choice(has_out, NSEEDS, replace=False); pb = rng.choice(has_out, NSEEDS, replace=False)
    pl.DataFrame({"kind": ["khop"] * NSEEDS + ["path"] * NSEEDS, "a": np.concatenate([seeds, seeds]),
                  "b": np.concatenate([np.full(NSEEDS, -1), pb])}).write_parquet(OUT / "seeds.parquet")
    khop = []
    for a in seeds:
        one = A.indices[A.indptr[a]:A.indptr[a + 1]]
        two = np.concatenate([A.indices[A.indptr[x]:A.indptr[x + 1]] for x in one]) if len(one) else np.array([], int)
        khop.append(int(len(np.setdiff1d(np.union1d(one, two), [a]))))
    lengths = []
    for a, b in zip(seeds, pb):
        d = dijkstra(U, unweighted=True, indices=int(a), limit=MAX_HOPS)[int(b)]
        lengths.append(None if np.isinf(d) else int(d))
    outdeg = np.diff(A.indptr).astype(np.float64)
    r = np.full(nn, 1.0 / nn)
    for _ in range(ITERS):
        contrib = np.where(outdeg[src] > 0, r[src] / np.maximum(outdeg[src], 1), 0.0)
        nr = np.bincount(dst, weights=contrib, minlength=nn)
        r = (1 - DAMPING) / nn + DAMPING * (nr + r[outdeg == 0].sum() / nn)
    top = np.argsort(-r)[:100]
    ncomp, lab = connected_components(U, directed=False)
    sizes = np.bincount(lab)
    gt = {"khop2": {"seeds": seeds.tolist(), "counts": khop},
          "path": {"pairs": [[int(a), int(b)] for a, b in zip(seeds, pb)], "max_hops": MAX_HOPS, "lengths": lengths},
          "pagerank": {"top100": top.tolist(), "scores": r[top].tolist()},
          "wcc": {"components": int(ncomp), "largest": int(sizes.max()), "singletons": int((sizes == 1).sum())}}
    (OUT / "gt_graph.json").write_text(json.dumps(gt))

    # 6. hybrid: nearest papers (>= 0.65) that neither cite nor are cited by the query paper.
    rows = []
    AT = A.T.tocsr()
    for q in range(min(NQ, 200)):
        p = int(qids[q])
        linked = set(A.indices[A.indptr[p]:A.indptr[p + 1]].tolist()) | set(AT.indices[AT.indptr[p]:AT.indptr[p + 1]].tolist())
        out = [int(i) for i, s in zip(bi[q], bs[q]) if s >= 0.65 and i != p and int(i) not in linked][:10]
        rows.append({"qid": q, "id": p, "ids": out, "sims": [float(s) for i, s in zip(bi[q], bs[q]) if int(i) in out]})
    pl.DataFrame(rows).write_parquet(OUT / "gt_hybrid.parquet")

    rr = pl.read_parquet(OUT / "gt_range.parquet")
    manifest = {"tier": TIER, "vector_label": "paper", "wcc_on": ["paper", "cites"], "created": time.strftime("%Y-%m-%d %H:%M"), "dim": DIM, "metric": "cosine (unit vectors)",
                "model": "Qwen3-Embedding-0.6B", "vectors": n, "queries": NQ, "seed": SEED, "node": "paper (OpenAlex work)",
                "filters": {k: {**filters[k], "selectivity": round(float(masks[k].mean()), 4)} for k in masks},
                "range_mean_hits": {str(t): float(rr.filter(pl.col("t") == t)["n"].mean()) for t in RANGE_T},
                "graph": {"nodes": {"paper": nn}, "edges": {"cites": {"from": "paper", "to": "paper", "n": ne}}},
                "seconds": round(time.time() - t0)}
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2))
    log(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()
