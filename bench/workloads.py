#!/usr/bin/env python3
"""Graph and hybrid workload definitions, with reference answers computed in DuckDB/numpy.

    uv run python bench/workloads.py S      # writes data/bench/S/gt_graph.json and gt_hybrid.parquet

Every engine adapter implements the same questions; the runner compares its answers with these.
All tiers share labels claim/paper/work and edge types similar_to (claim-claim, undirected, sim),
has_claim (paper->claim), cites (paper->paper), refs (paper->work).

  khop2      per seed paper: distinct papers reachable by 1..2 outgoing cites hops (seed excluded)
  path       per seed pair: shortest path length over cites, ignoring direction, at most MAX_HOPS (None if longer)
  expand     per query claim: distinct papers cited by the papers of the claim's similar_to neighbours
  answered   global: count of similar_to pairs (a open kind, b answer kind, b.year > a.year)
  independent global: finding pairs with sim >= 0.8 in different papers that neither cite each other
             nor share a reference
  pagerank   cites graph, damping 0.85, 20 iterations: top-100 papers (compared by overlap)
  wcc        similar_to graph over claims: component count and largest component size
  hybrid     per query claim: the 10 nearest claims (exact cosine, >= 0.65, other papers) whose paper
             neither cites nor is cited by the query claim's paper
"""
import json
import sys
from collections import deque

import duckdb
import numpy as np
import polars as pl

from common import DATA, Tier

ASKS = ("future", "limitation", "gap", "question", "problem")
ANSWERS = ("finding", "method", "model", "dataset")
MAX_HOPS = 6
N_EXPAND = N_HYBRID = 200
DAMPING, ITERS = 0.85, 20


def con_for(tier: Tier):
    con = duckdb.connect(config={"memory_limit": "8GB"})
    for p in (tier.dir / "nodes").glob("*.parquet"):
        con.execute(f"CREATE VIEW {p.stem} AS FROM read_parquet('{p}')")
    for p in (tier.dir / "edges").glob("*.parquet"):
        con.execute(f"CREATE VIEW {p.stem} AS FROM read_parquet('{p}')")
    return con


def khop2(con, seeds):
    con.execute("CREATE OR REPLACE TEMP TABLE s AS SELECT unnest(?::BIGINT[]) a", [list(map(int, seeds))])
    rows = con.execute("""
        SELECT s.a, count(DISTINCT x) FILTER (x <> s.a) FROM s
        LEFT JOIN (SELECT c1.src a, c1.dst x FROM cites c1
                   UNION ALL SELECT c1.src, c2.dst FROM cites c1 JOIN cites c2 ON c2.src = c1.dst) r ON r.a = s.a
        GROUP BY 1""").fetchall()
    d = dict(rows)
    return [int(d[int(a)]) for a in seeds]


def undirected_adj(con, table):
    e = con.execute(f"SELECT src, dst FROM {table}").fetchnumpy()
    adj = {}
    for a, b in zip(e["src"].tolist(), e["dst"].tolist()):
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    return adj


def bfs_len(adj, a, b, max_hops):
    if a == b:
        return 0
    seen, frontier = {a}, [a]
    for depth in range(1, max_hops + 1):
        nxt = []
        for u in frontier:
            for v in adj.get(u, ()):
                if v == b:
                    return depth
                if v not in seen:
                    seen.add(v); nxt.append(v)
        frontier = nxt
        if not frontier:
            return None
    return None


def expand(con, claims):
    con.execute("CREATE OR REPLACE TEMP TABLE q AS SELECT unnest(?::BIGINT[]) c", [list(map(int, claims))])
    rows = con.execute("""
        WITH nb AS (SELECT src c, dst n FROM similar_to UNION ALL SELECT dst, src FROM similar_to)
        SELECT q.c, count(DISTINCT ci.dst) FROM q
        LEFT JOIN nb ON nb.c = q.c
        LEFT JOIN has_claim h ON h.dst = nb.n
        LEFT JOIN cites ci ON ci.src = h.src
        GROUP BY 1""").fetchall()
    d = dict(rows)
    return [int(d[int(c)]) for c in claims]


def answered(con):
    return con.execute(f"""
        SELECT count(*) FROM (SELECT src a, dst b FROM similar_to UNION ALL SELECT dst, src FROM similar_to) e
        JOIN claim a ON a.gid = e.a JOIN claim b ON b.gid = e.b
        WHERE a.kind IN {ASKS} AND b.kind IN {ANSWERS} AND b.year > a.year""").fetchone()[0]


def independent(con):
    return con.execute("""
        WITH p AS (
            SELECT ha.src p1, hb.src p2 FROM similar_to s
            JOIN claim a ON a.gid = s.src JOIN claim b ON b.gid = s.dst
            JOIN has_claim ha ON ha.dst = s.src JOIN has_claim hb ON hb.dst = s.dst
            WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND ha.src <> hb.src)
        SELECT count(*) FROM p
        WHERE NOT EXISTS (FROM cites c WHERE (c.src = p.p1 AND c.dst = p.p2) OR (c.src = p.p2 AND c.dst = p.p1))
          AND NOT EXISTS (FROM refs r1 JOIN refs r2 ON r1.dst = r2.dst WHERE r1.src = p.p1 AND r2.src = p.p2)""").fetchone()[0]


def pagerank(con):
    """Power iteration over papers with the cites graph; dangling mass spread uniformly (the usual convention)."""
    ids = con.execute("SELECT gid FROM paper ORDER BY gid").fetchnumpy()["gid"]
    idx = {g: i for i, g in enumerate(ids.tolist())}
    e = con.execute("SELECT src, dst FROM cites").fetchnumpy()
    s = np.array([idx[x] for x in e["src"].tolist()]); d = np.array([idx[x] for x in e["dst"].tolist()])
    n = len(ids)
    out = np.bincount(s, minlength=n).astype(np.float64)
    r = np.full(n, 1.0 / n)
    for _ in range(ITERS):
        contrib = np.where(out[s] > 0, r[s] / out[s], 0.0)
        nr = np.zeros(n); np.add.at(nr, d, contrib)
        dangling = r[out == 0].sum()
        r = (1 - DAMPING) / n + DAMPING * (nr + dangling / n)
    top = np.argsort(-r)[:100]
    return [int(ids[i]) for i in top], [float(r[i]) for i in top]


def wcc(con):
    ids = con.execute("SELECT gid FROM claim ORDER BY gid").fetchnumpy()["gid"]
    parent = np.arange(len(ids))  # claim gids are 0..N-1

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]; x = parent[x]
        return x
    e = con.execute("SELECT src, dst FROM similar_to").fetchnumpy()
    for a, b in zip(e["src"].tolist(), e["dst"].tolist()):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    roots = np.array([find(i) for i in range(len(ids))])
    _, counts = np.unique(roots, return_counts=True)
    return {"components": int(len(counts)), "largest": int(counts.max()), "singletons": int((counts == 1).sum())}


def hybrid(con, tier, qids, k=10, min_sim=0.65, pool=200):
    """Exact answer: rank all claims by cosine, drop same paper / citing papers, keep the first k >= min_sim."""
    meta, V = tier.vectors()
    paper = meta.join(tier.nodes("paper").select(pl.col("key").alias("paper_key"), pl.col("gid").alias("pg")),
                      on="paper_key", how="left")["pg"].to_numpy()
    cites = con.execute("SELECT src, dst FROM cites").fetchnumpy()
    linked = {}
    for a, b in zip(cites["src"].tolist(), cites["dst"].tolist()):
        linked.setdefault(a, set()).add(b); linked.setdefault(b, set()).add(a)
    rows = []
    for qi, q in enumerate(qids):
        sims = V @ V[q]
        order = np.argsort(-sims)
        p = paper[q]; bad = linked.get(p, set())
        out = []
        for j in order[: pool * 50]:
            if sims[j] < min_sim or len(out) == k:
                break
            if paper[j] == p or paper[j] in bad:
                continue
            out.append(int(j))
        rows.append({"qid": qi, "id": int(q), "ids": out, "sims": [float(sims[j]) for j in out]})
    return rows


def main(name):
    tier = Tier(name)
    con = con_for(tier)
    seeds_k = tier.seeds("khop")["a"].to_list()
    pairs = tier.seeds("path").select("a", "b").rows()
    qids = tier.queries()
    adj = undirected_adj(con, "cites")
    gt = {
        "khop2": {"seeds": seeds_k, "counts": khop2(con, seeds_k)},
        "path": {"pairs": pairs, "max_hops": MAX_HOPS, "lengths": [bfs_len(adj, a, b, MAX_HOPS) for a, b in pairs]},
        "expand": {"claims": qids[:N_EXPAND].tolist(), "counts": expand(con, qids[:N_EXPAND])},
        "answered": answered(con),
        "independent": independent(con),
        "wcc": wcc(con),
    }
    gt["pagerank"] = dict(zip(("top100", "scores"), pagerank(con)))
    (tier.dir / "gt_graph.json").write_text(json.dumps(gt))
    pl.DataFrame(hybrid(con, tier, qids[:N_HYBRID])).write_parquet(tier.dir / "gt_hybrid.parquet")
    found = sum(x is not None for x in gt["path"]["lengths"])
    print(json.dumps({"tier": name, "khop2_mean": float(np.mean(gt["khop2"]["counts"])),
                      "paths_found": found, "path_len_hist": np.bincount([x for x in gt["path"]["lengths"] if x]).tolist(),
                      "expand_mean": float(np.mean(gt["expand"]["counts"])), "answered": gt["answered"],
                      "independent": gt["independent"], "wcc": gt["wcc"]}, indent=1))


if __name__ == "__main__":
    for t in sys.argv[1:] or ["S"]:
        main(t)
