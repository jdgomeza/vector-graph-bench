#!/usr/bin/env python3
"""Canonical, engine-agnostic benchmark datasets with exact ground truth.

    uv run --group bench --group gt python bench/export.py MYTIER --from path/to/source/   # your own data
    uv run --group bench --group gt python bench/export.py S M     # our tiers (needs our private source databases)

A source directory holds four parquet files (see source_parquet and README "Bring your own data"):
  claims.parquet      key, paper_key, kind, year, vec FLOAT[1024] (unit length) [, text]
  papers.parquet      key, year [, title]
  refs.parquet        paper_key, work: every outgoing reference of a paper, as an external work id
  paper_work.parquet  paper_key, work: the paper's own external ids, so a reference to one of your papers
                      becomes a cites edge
Our S was one topic's claim graph (56k claims, 12k papers); our M the whole claim store (679k claims, 139k papers)
with OpenAlex citations.

Writes data/bench/<tier>/:
  vectors.parquet    id (= claim gid), key, vec FLOAT[1024] (unit length), kind, year, paper_key
  queries.parquet    qid, id: 1,000 indexed claims used as queries (the real workload: "claims like this one")
  gt_knn.parquet     qid, ids[100], sims[100]: exact top-100 by cosine, self included
  gt_filter.parquet  qid, filter, ids[10], sims[10]: exact top-10 under each FILTERS predicate
  gt_range.parquet   qid, t, n, ids: every vector with cosine >= t
  nodes/<label>.parquet  gid (unique across labels) + key + properties
  edges/<type>.parquet   src, dst (gids), src_key, dst_key [+ sim]
  seeds.parquet      kind, a, b: start papers for k-hop, paper pairs for shortest path
  manifest.json      counts, parameters, timings

Recall should be scored with a tie tolerance (a hit is any returned id whose true cosine is >= the k-th
ground-truth cosine minus 1e-4): identical claim texts share a vector, so ids alone are ambiguous.
"""
import json
import sys
import time
from pathlib import Path

import duckdb
import numpy as np
import polars as pl
import torch

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "bench"
DIM = 1024
SEED = 42
N_QUERIES = 1000
N_SEEDS = 200
K_GT = 100
K_FILTER = 10
RANGE_T = (0.65, 0.70, 0.80)
RANGE_IDS_T = 0.80  # id lists only at this threshold; counts at all of RANGE_T
SIM_K, SIM_MIN = 10, 0.65  # similar_to edges, the same rule our application uses
FILTER_DEFS = {  # name -> {kind, year_min}; adapters build their own predicate from the manifest
    "finding": {"kind": "finding", "year_min": None},
    "gap": {"kind": "gap", "year_min": None},
    "gap_2024": {"kind": "gap", "year_min": 2024},
}


def filter_expr(d):
    e = pl.col("kind") == d["kind"]
    return e & (pl.col("year") >= d["year_min"]) if d.get("year_min") else e


FILTERS = {n: filter_expr(d) for n, d in FILTER_DEFS.items()}
DEV = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def to_matrix(s: pl.Series) -> np.ndarray:
    m = s.cast(pl.Array(pl.Float32, DIM)).to_numpy().astype(np.float32, copy=False)
    m /= np.linalg.norm(m, axis=1, keepdims=True)
    return np.ascontiguousarray(m)


def mat_series(name, m):
    return pl.Series(name, m, dtype=pl.Array(pl.Float32, m.shape[1]))


# ---------------------------------------------------------------- tier sources
# Each returns claims (key, paper_key, kind, year, text, vec), papers (key, title, year),
# refs (paper_key, work) = every outgoing reference as an OpenAlex work id, paper_work (paper_key, work) =
# the paper's own OpenAlex ids (so a reference to one of our papers becomes a cites edge),
# and extra node/edge frames keyed by string.

def source_parquet(src):
    """Your own data: the four frames from parquet files in one directory (see the module docstring)."""
    src = Path(src)
    claims = pl.read_parquet(src / "claims.parquet")
    if "text" not in claims.columns:
        claims = claims.with_columns(pl.lit(None, pl.String).alias("text"))
    claims = claims.select("key", "paper_key", "kind", pl.col("year").cast(pl.Int32), "text", "vec")
    papers = pl.read_parquet(src / "papers.parquet")
    papers = papers.select("key", *(["title"] if "title" in papers.columns else []), pl.col("year").cast(pl.Int32))
    refs = pl.read_parquet(src / "refs.parquet").select("paper_key", "work")
    paper_work = pl.read_parquet(src / "paper_work.parquet").select("paper_key", "work")
    return claims, papers, refs, paper_work, {}, {}


# Our own tiers: these two read databases that are not part of this repository.
def source_s():
    con = duckdb.connect()
    con.execute(f"ATTACH '{ROOT}/data/topics/electrochemistry/graph.duckdb' AS g (READ_ONLY)")
    claims = _rows(con, f"""
        SELECT c.id key, c.paper_id paper_key, c.type kind, c.year::INT AS year, c.text, v.vec
        FROM g.claim c JOIN read_parquet('{ROOT}/data/topics/electrochemistry/node_vectors.parquet') v
        ON v.node_id = c.id""")
    papers = _rows(con, "SELECT id key, title, year::INT AS year FROM g.paper")
    refs = _rows(con, "SELECT paper_id paper_key, ref work FROM g.paper_ref")
    paper_work = _rows(con, "SELECT paper_id paper_key, work FROM g.paper_work")
    return claims, papers, refs, paper_work, {}, {}


def source_m():
    con = duckdb.connect(config={"memory_limit": "12GB"})
    con.execute(f"ATTACH '{ROOT}/arxiv.duckdb' AS a (READ_ONLY)")
    claims = _rows(con, f"""
        SELECT c.node_id key, c.paper_id paper_key, c.kind, t.year::INT AS year, c.text, v.vec
        FROM a.claims c
        JOIN read_parquet('{ROOT}/data/extraction/claim_vectors.parquet') v USING (text)
        JOIN (SELECT paper_id, any_value(year) AS year FROM a.topic_papers GROUP BY 1) t USING (paper_id)""")
    papers = _rows(con, """
        SELECT paper_id key, any_value(title) title, any_value(year)::INT AS year, string_agg(DISTINCT topic, ',' ORDER BY topic) topics
        FROM a.topic_papers WHERE paper_id IN (SELECT paper_id FROM a.claims) GROUP BY 1""")
    log("reading OpenAlex reference lists for the claim papers")
    con.execute("CREATE TEMP TABLE p AS SELECT DISTINCT paper_id key, replace(paper_id, 'openalex:', '') w FROM a.claims")
    # A work can appear in several update partitions: keep the newest row (file names sort by date).
    refs = _rows(con, f"""
        SELECT p.key paper_key, unnest(m.refs) work FROM (
            SELECT id, refs FROM read_parquet('{ROOT}/data/openalex/works/*_part_*.parquet', filename = true)
            WHERE id IN (SELECT w FROM p)
            QUALIFY row_number() OVER (PARTITION BY id ORDER BY filename DESC) = 1) m
        JOIN p ON p.w = m.id""")
    paper_work = _rows(con, "SELECT key paper_key, w work FROM p")
    links = _rows(con, "SELECT rel, from_node src_key, to_node dst_key, basis FROM a.claim_links")
    ents = _rows(con, """SELECT DISTINCT e.paper_id paper_key, e.entity FROM a.paper_entities e
                         WHERE e.paper_id IN (SELECT key FROM p)""")
    extra_nodes = {"entity": ents.select(pl.col("entity").alias("key")).unique().sort("key")}
    extra_edges = {
        "responds_to": ("claim", "claim", links.filter(pl.col("rel") == "responds_to").drop("rel")),
        "produced_by": ("claim", "claim", links.filter(pl.col("rel") == "produced_by").drop("rel")),
        "mentions": ("paper", "entity", ents.rename({"paper_key": "src_key", "entity": "dst_key"})),
    }
    return claims, papers, refs, paper_work, extra_nodes, extra_edges


def _rows(con, sql):
    """DuckDB -> Polars without pyarrow: via a temporary Parquet file."""
    tmp = OUT / f".tmp_{time.monotonic_ns()}.parquet"
    con.execute(f"COPY ({sql}) TO '{tmp}' (FORMAT parquet)")
    df = pl.read_parquet(tmp)
    tmp.unlink()
    return df


# ---------------------------------------------------------------- exact kNN on the GPU

def knn_ground_truth(V, qids, filters):
    Vt = torch.from_numpy(V).to(DEV)
    Q = Vt[torch.from_numpy(qids).to(DEV)]
    knn_ids, knn_sims, frows, rrows = [], [], [], []
    masks = {name: torch.from_numpy(m).to(DEV) for name, m in filters.items()}
    for b in range(0, len(qids), 250):
        S = Q[b:b + 250] @ Vt.T
        s, i = torch.topk(S, K_GT, dim=1)
        knn_ids.append(i.cpu().numpy()); knn_sims.append(s.cpu().numpy())
        for name, m in masks.items():
            s, i = torch.topk(S.masked_fill(~m, -2.0), K_FILTER, dim=1)
            for r in range(len(s)):
                frows.append({"qid": b + r, "filter": name, "ids": i[r].tolist(), "sims": s[r].tolist()})
        counts = {t: (S >= t).sum(1).cpu().numpy() for t in RANGE_T}
        hit = (S >= RANGE_IDS_T).cpu().numpy()
        for r in range(len(S)):
            for t in RANGE_T:
                rrows.append({"qid": b + r, "t": t, "n": int(counts[t][r]),
                              "ids": np.flatnonzero(hit[r]).tolist() if t == RANGE_IDS_T else None})
    return np.concatenate(knn_ids), np.concatenate(knn_sims), frows, rrows


def similar_edges(V, paper_idx):
    """Our application's rule: each claim's SIM_K nearest claims in other papers with cosine >= SIM_MIN, undirected."""
    Vt = torch.from_numpy(V).to(DEV)
    P = torch.from_numpy(paper_idx).to(DEV)
    src, dst, sim = [], [], []
    for b in range(0, len(V), 2048):
        S = Vt[b:b + 2048] @ Vt.T
        S.masked_fill_(P[b:b + 2048, None] == P[None, :], -1.0)
        s, i = torch.topk(S, SIM_K, dim=1)
        s, i = s.cpu().numpy(), i.cpu().numpy()
        keep = s >= SIM_MIN
        src.append(np.repeat(np.arange(b, b + len(s)), SIM_K)[keep.ravel()]); dst.append(i[keep]); sim.append(s[keep])
        if b % (2048 * 50) == 0:
            log(f"  similar_to {b:,}/{len(V):,}")
    src, dst, sim = np.concatenate(src), np.concatenate(dst), np.concatenate(sim)
    return (pl.DataFrame({"src": np.minimum(src, dst), "dst": np.maximum(src, dst), "sim": sim})
            .group_by("src", "dst").agg(pl.col("sim").max().round(4)).sort("src", "dst"))


# ---------------------------------------------------------------- assembly

def export(tier, src=None):
    t0 = time.time()
    out = OUT / tier
    (out / "nodes").mkdir(parents=True, exist_ok=True)
    (out / "edges").mkdir(parents=True, exist_ok=True)
    claims, papers, refs, paper_work, extra_nodes, extra_edges = (
        source_parquet(src) if src else {"S": source_s, "M": source_m}[tier]())
    log(f"{tier}: {len(claims):,} claims, {len(papers):,} papers, {len(refs):,} references")

    claims = claims.sort("key").with_row_index("gid").with_columns(pl.col("gid").cast(pl.Int64))
    V = to_matrix(claims["vec"])
    claims = claims.drop("vec")
    vectors = claims.select(pl.col("gid").alias("id"), "key", "kind", "year", "paper_key")
    pl.concat([vectors, pl.DataFrame([mat_series("vec", V)])], how="horizontal").write_parquet(out / "vectors.parquet")

    # Node gids: claims 0..N-1 (= vector ids), then papers, then the rest.
    nodes = {"claim": claims.rename({"gid": "gid"})}
    papers = papers.sort("key")
    gid = len(claims)
    nodes["paper"] = papers.with_columns(pl.int_range(gid, gid + len(papers), dtype=pl.Int64).alias("gid"))
    gid += len(papers)
    in_set = paper_work.join(nodes["paper"].select(pl.col("key").alias("paper_key")), on="paper_key", how="semi")
    cites = (refs.join(in_set.rename({"paper_key": "dst_key"}), on="work")
             .select(pl.col("paper_key").alias("src_key"), "dst_key")
             .filter(pl.col("src_key") != pl.col("dst_key")).unique())
    ext = refs.join(in_set, on="work", how="anti")
    works = ext.select(pl.col("work").alias("key")).unique().sort("key")
    nodes["work"] = works.with_columns(pl.int_range(gid, gid + len(works), dtype=pl.Int64).alias("gid"))
    gid += len(works)
    for label, df in extra_nodes.items():
        nodes[label] = df.with_columns(pl.int_range(gid, gid + len(df), dtype=pl.Int64).alias("gid"))
        gid += len(df)

    log(f"similar_to edges (exact, {DEV})")
    paper_idx = claims.join(nodes["paper"].select(pl.col("key").alias("paper_key"), pl.col("gid").alias("pg")),
                            on="paper_key", how="left").sort("gid")["pg"].fill_null(-1).to_numpy()
    sim = similar_edges(V, paper_idx)
    keys = claims["key"]
    edges = {
        "similar_to": ("claim", "claim", sim.with_columns(src_key=keys.gather(sim["src"]), dst_key=keys.gather(sim["dst"]))),
        "has_claim": ("paper", "claim", claims.select(pl.col("paper_key").alias("src_key"), pl.col("key").alias("dst_key"))),
        "cites": ("paper", "paper", cites),
        "refs": ("paper", "work", ext.select(pl.col("paper_key").alias("src_key"), pl.col("work").alias("dst_key")).unique()),
        **extra_edges,
    }
    counts = {"nodes": {}, "edges": {}}
    for label, df in nodes.items():
        df.select("gid", pl.exclude("gid")).write_parquet(out / "nodes" / f"{label}.parquet")
        counts["nodes"][label] = len(df)
    for name, (sl, dl, df) in edges.items():
        if "src" not in df.columns:
            sm = nodes[sl].select(pl.col("key").alias("src_key"), pl.col("gid").alias("src"))
            dm = nodes[dl].select(pl.col("key").alias("dst_key"), pl.col("gid").alias("dst"))
            n0 = len(df)
            df = df.join(sm, on="src_key").join(dm, on="dst_key")
            if len(df) != n0:
                log(f"  {name}: dropped {n0 - len(df):,} edges with an endpoint outside the graph")
        df.select("src", "dst", "src_key", "dst_key", pl.exclude("src", "dst", "src_key", "dst_key")) \
          .sort("src", "dst").write_parquet(out / "edges" / f"{name}.parquet")
        counts["edges"][name] = {"from": sl, "to": dl, "n": len(df)}
    log(f"graph: {sum(counts['nodes'].values()):,} nodes, {sum(e['n'] for e in counts['edges'].values()):,} edges")

    # Queries and exact vector ground truth.
    rng = np.random.default_rng(SEED)
    qids = np.sort(rng.choice(len(V), N_QUERIES, replace=False))
    pl.DataFrame({"qid": np.arange(N_QUERIES), "id": qids}).write_parquet(out / "queries.parquet")
    fmask = {name: vectors.select(pred.alias("m"))["m"].to_numpy() for name, pred in FILTERS.items()}
    log("vector ground truth")
    ids, sims, frows, rrows = knn_ground_truth(V, qids, fmask)
    pl.DataFrame({"qid": np.arange(N_QUERIES), "ids": ids, "sims": sims}).write_parquet(out / "gt_knn.parquet")
    pl.DataFrame(frows).write_parquet(out / "gt_filter.parquet")
    pl.DataFrame(rrows, schema={"qid": pl.Int64, "t": pl.Float64, "n": pl.Int64, "ids": pl.List(pl.Int64)}) \
      .write_parquet(out / "gt_range.parquet")

    # Graph seeds: papers with outgoing cites for k-hop; random paper pairs for shortest path.
    cited = pl.read_parquet(out / "edges" / "cites.parquet")["src"].unique().sort().to_numpy()
    a = rng.choice(cited, N_SEEDS, replace=False)
    b = rng.choice(cited, N_SEEDS, replace=False)
    pl.DataFrame({"kind": ["khop"] * N_SEEDS + ["path"] * N_SEEDS,
                  "a": np.concatenate([a, a]), "b": np.concatenate([np.full(N_SEEDS, -1), b])}) \
      .write_parquet(out / "seeds.parquet")

    rr = pl.DataFrame(rrows)
    manifest = {
        "tier": tier, "created": time.strftime("%Y-%m-%d %H:%M"), "dim": DIM, "metric": "cosine (unit vectors)",
        "model": "Qwen3-Embedding-0.6B", "vectors": len(V), "queries": N_QUERIES, "seed": SEED,
        "filters": {n: {**FILTER_DEFS[n], "selectivity": round(float(m.mean()), 4)} for n, m in fmask.items()},
        "range_mean_hits": {str(t): float(rr.filter(pl.col("t") == t)["n"].mean()) for t in RANGE_T},
        "similar_to": {"k": SIM_K, "min_sim": SIM_MIN, "same_paper": "excluded", "directed": False},
        "graph": counts, "seconds": round(time.time() - t0),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    log(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    args = sys.argv[1:] or ["S"]
    if "--from" in args:
        i = args.index("--from")
        export(args[0], args[i + 1])
    else:
        for t in args:
            export(t)
