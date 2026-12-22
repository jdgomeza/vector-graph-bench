"""DuckDB 2.0, embedded, no index: every workload is SQL over columnar tables (exact answers).

    uv run --group bench python bench/run.py duckdb M --mem 16g       # runs inside the bench-embedded container

Storage: one DuckDB database file. Vectors: claim_vec(id, kind, year, paper, vec FLOAT[1024]) copied from the
tier's vectors.parquet, sorted by id. kNN, filtered kNN and range are full scans ranked by array_inner_product
(unit vectors: inner product = cosine), so recall is 1.0 by construction and latency is a scan of every vector.
Graph: one table per node label and per edge type, sorted by src (row-group min/max lets point lookups skip most
of a table); undirected edge types also get a both-directions copy sorted by its first column. k-hop, expand,
answered, independent and the hybrid are single SQL statements; shortest path is a bidirectional BFS driven from
Python, one SQL lookup per level; PageRank (20 iterations) and WCC (min-label propagation) are SQL loops.
No statement timeout in DuckDB: a timer thread calls interrupt().
"""
import duckdb
import numpy as np

from common import Deadline, bench_cpus, dir_bytes, filter_sql, mem_budget, scratch

EMBEDDED = True
PROFILE, CONTAINER = "embedded", "bench-embedded"
ASKS = ("future", "limitation", "gap", "question", "problem")
ANSWERS = ("finding", "method", "model", "dataset")
DAMPING, ITERS = 0.85, 20


class Engine:
    ef_fixed = "exact"  # no index, nothing to sweep
    range_mode = "full scan, WHERE inner product >= t ORDER BY ... LIMIT cap"

    def __init__(self, tier):
        self.tier, self.con, self.timeout_s = tier, None, 0
        self.path_db = scratch(self.name()) / "bench.duckdb"
        self.VL = tier.vector_label

    def name(self):
        return "duckdb"

    # ------------------------------------------------------------ plumbing
    def wait_ready(self):
        self.con = duckdb.connect(str(self.path_db), config={"threads": bench_cpus(),
                                                             "memory_limit": f"{mem_budget(0.6) >> 20}MB",
                                                             "preserve_insertion_order": False})

    def clone(self):
        e = type(self)(self.tier); e.con = self.con.cursor(); e.__dict__.update(
            {k: v for k, v in self.__dict__.items() if k not in ("con",)})
        return e

    def close(self):
        try:
            self.con.close()
        except Exception:
            pass

    def version(self):
        return f"duckdb {duckdb.__version__}"

    def storage_bytes(self):
        self.con.execute("CHECKPOINT")
        return dir_bytes(self.path_db.parent)

    def set_timeout(self, s):
        self.timeout_s = s

    def set_ef(self, ef):
        pass

    def _q(self, sql, params=None):
        return Deadline(self.timeout_s, self.con.interrupt, duckdb.InterruptException).run(
            lambda: self.con.execute(sql, params or {}).fetchall())

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        src = self.tier.dir / "vectors.parquet"
        self.con.register("meta_df", meta.select("id", "paper").to_arrow())
        # Parquet has no fixed-size list type: cast back so array_inner_product applies.
        self.con.execute(f"""CREATE OR REPLACE TABLE {self.VL}_vec AS
            SELECT v.id, v.kind, v.year, m.paper, v.vec::FLOAT[{V.shape[1]}] AS vec
            FROM read_parquet('{src}') v JOIN meta_df m USING (id)""")
        self.con.unregister("meta_df")
        self.dim = V.shape[1]

    def build_vector_index(self, m, ef_construction):
        pass  # exact scans, no index

    def _qvec(self, q):
        return {"q": np.asarray(q, np.float32).tolist()}

    def knn(self, q, k):
        return [r[0] for r in self.con.execute(
            f"SELECT id FROM {self.VL}_vec ORDER BY array_inner_product(vec, $q::FLOAT[{self.dim}]) DESC LIMIT {int(k)}",
            self._qvec(q)).fetchall()]

    def knn_filter(self, q, k, name):
        w = filter_sql(self.tier.manifest["filters"][name])
        return [r[0] for r in self.con.execute(
            f"SELECT id FROM {self.VL}_vec WHERE {w} "
            f"ORDER BY array_inner_product(vec, $q::FLOAT[{self.dim}]) DESC LIMIT {int(k)}", self._qvec(q)).fetchall()]

    def range(self, q, t, cap):
        return [r[0] for r in self.con.execute(
            f"SELECT id FROM (SELECT id, array_inner_product(vec, $q::FLOAT[{self.dim}]) s FROM {self.VL}_vec) "
            f"WHERE s >= {float(t)} ORDER BY s DESC LIMIT {int(cap)}", self._qvec(q)).fetchall()]

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        props = {"claim": ["kind", "year"], "paper": ["year"]}
        for label in tier.node_labels():
            cols = ", ".join(["gid", *props.get(label, [])])
            self.con.execute(f"CREATE OR REPLACE TABLE {label} AS SELECT {cols} "
                             f"FROM read_parquet('{tier.dir / 'nodes' / f'{label}.parquet'}') ORDER BY gid")
        for name in tier.edge_types():
            p = tier.dir / "edges" / f"{name}.parquet"
            has_sim = "sim" in duckdb.sql(f"DESCRIBE SELECT * FROM read_parquet('{p}')").fetchnumpy()["column_name"]
            cols = "src, dst" + (", sim" if has_sim else "")
            self.con.execute(f"CREATE OR REPLACE TABLE {name} AS SELECT {cols} FROM read_parquet('{p}') ORDER BY src")
        # Both directions, sorted by the first column: neighbour lookups for undirected patterns and BFS.
        for name in ("cites", "similar_to"):
            if name in tier.edge_types():
                extra = ", sim" if name == "similar_to" else ""
                self.con.execute(f"CREATE OR REPLACE TABLE {name}_u AS SELECT a, b{extra} FROM ("
                                 f"SELECT src a, dst b{extra} FROM {name} UNION ALL SELECT dst, src{extra} FROM {name}) ORDER BY a")
        if "has_claim" in tier.edge_types():  # claim -> its paper
            self.con.execute("CREATE OR REPLACE TABLE claim_paper AS SELECT dst claim, src paper FROM has_claim ORDER BY dst")
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values())}

    def build_graph_indexes(self):
        self.con.execute("CHECKPOINT")

    def khop2(self, gid):
        return self._q("""
            WITH h1 AS (SELECT dst FROM cites WHERE src = $g)
            SELECT count(DISTINCT x) FROM (SELECT dst x FROM h1 UNION ALL
                                          SELECT c.dst FROM cites c SEMI JOIN h1 ON c.src = h1.dst)
            WHERE x <> $g""", {"g": int(gid)})[0][0]

    def _neighbours(self, frontier):
        return [r[0] for r in self.con.execute(
            "SELECT DISTINCT b FROM cites_u SEMI JOIN (SELECT unnest($f::BIGINT[]) f) ON a = f", {"f": frontier}).fetchall()]

    def path(self, a, b, max_hops):
        return Deadline(self.timeout_s, self.con.interrupt, duckdb.InterruptException).run(self._bfs, int(a), int(b), max_hops)

    def _bfs(self, a, b, max_hops):
        """Bidirectional BFS: expand the smaller frontier one level per SQL lookup until the two sides meet."""
        if a == b:
            return 0
        dist, front, depth = [{a: 0}, {b: 0}], [[a], [b]], [0, 0]
        while depth[0] + depth[1] < max_hops:
            side = 0 if len(front[0]) <= len(front[1]) else 1
            other = dist[1 - side]
            nb = self._neighbours(front[side])
            hits = [other[v] for v in nb if v in other]
            if hits:
                return depth[side] + 1 + min(hits)
            depth[side] += 1
            front[side] = [v for v in nb if v not in dist[side]]
            dist[side].update((v, depth[side]) for v in front[side])
            if not front[side]:
                return None
        return None

    def expand(self, gid):
        return self._q("""
            SELECT count(DISTINCT ci.dst) FROM similar_to_u s
            JOIN claim_paper cp ON cp.claim = s.b JOIN cites ci ON ci.src = cp.paper
            WHERE s.a = $g""", {"g": int(gid)})[0][0]

    def answered(self):
        return self._q(f"""
            SELECT count(*) FROM similar_to_u e JOIN claim a ON a.gid = e.a JOIN claim b ON b.gid = e.b
            WHERE a.kind IN {ASKS} AND b.kind IN {ANSWERS} AND b.year > a.year""")[0][0]

    def independent(self):
        return self._q("""
            WITH p AS (
                SELECT ha.paper p1, hb.paper p2 FROM similar_to s
                JOIN claim a ON a.gid = s.src JOIN claim b ON b.gid = s.dst
                JOIN claim_paper ha ON ha.claim = s.src JOIN claim_paper hb ON hb.claim = s.dst
                WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND ha.paper <> hb.paper)
            SELECT count(*) FROM p
            WHERE NOT EXISTS (FROM cites_u c WHERE c.a = p.p1 AND c.b = p.p2)
              AND NOT EXISTS (FROM refs r1 JOIN refs r2 ON r1.dst = r2.dst WHERE r1.src = p.p1 AND r2.src = p.p2)""")[0][0]

    def pagerank(self):
        return Deadline(self.timeout_s, self.con.interrupt, duckdb.InterruptException).run(self._pagerank)

    def _pagerank(self):
        c = self.con
        n = c.execute("SELECT count(*) FROM paper").fetchone()[0]
        c.execute("CREATE OR REPLACE TEMP TABLE od AS SELECT src, count(*)::DOUBLE d FROM cites GROUP BY src")
        c.execute(f"CREATE OR REPLACE TEMP TABLE pr AS SELECT gid, 1.0 / {n} r FROM paper")
        for _ in range(ITERS):
            dangling = c.execute("SELECT coalesce(sum(r), 0) FROM pr ANTI JOIN od ON od.src = pr.gid").fetchone()[0]
            c.execute(f"""CREATE OR REPLACE TEMP TABLE pr AS
                SELECT p.gid, {(1 - DAMPING) / n} + {DAMPING} * (coalesce(s.x, 0) + {dangling / n}) r FROM paper p
                LEFT JOIN (SELECT ci.dst, sum(pr.r / od.d) x FROM cites ci JOIN pr ON pr.gid = ci.src
                           JOIN od ON od.src = ci.src GROUP BY ci.dst) s ON s.dst = p.gid""")
        return [r[0] for r in c.execute("SELECT gid FROM pr ORDER BY r DESC LIMIT 100").fetchall()]

    def wcc(self):
        return Deadline(self.timeout_s, self.con.interrupt, duckdb.InterruptException).run(self._wcc)

    def _wcc(self):
        """Min-label propagation with pointer jumping (label of my label), until no label changes."""
        label, edge = self.tier.wcc_on
        c = self.con
        c.execute(f"CREATE OR REPLACE TEMP TABLE lbl AS SELECT gid, gid l FROM {label}")
        for _ in range(10_000):
            c.execute(f"""CREATE OR REPLACE TEMP TABLE lbl2 AS
                WITH m AS (SELECT x.gid, least(x.l, coalesce(min(y.l), x.l)) l FROM lbl x
                           LEFT JOIN {edge}_u e ON e.a = x.gid LEFT JOIN lbl y ON y.gid = e.b GROUP BY x.gid, x.l)
                SELECT m.gid, least(m.l, j.l) l FROM m JOIN m j ON j.gid = m.l""")
            changed = c.execute("SELECT count(*) FROM lbl JOIN lbl2 USING (gid) WHERE lbl.l <> lbl2.l").fetchone()[0]
            c.execute("CREATE OR REPLACE TEMP TABLE lbl AS FROM lbl2")
            if not changed:
                break
        return c.execute("SELECT count(DISTINCT l) FROM lbl").fetchone()[0]

    # ------------------------------------------------------------ hybrid
    BAD = "bad AS (SELECT b p FROM cites_u WHERE a = (SELECT paper FROM q) UNION SELECT paper FROM q)"

    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        """Exact: rank every vector against the query's own vector, drop own/cited/citing papers, keep >= min_sim."""
        return [r[0] for r in self._q(f"""
            WITH q AS (SELECT id, vec, paper FROM {self.VL}_vec WHERE id = $id), {self.BAD}
            SELECT c.id FROM (SELECT c.id, c.paper, array_inner_product(c.vec, (SELECT vec FROM q)) s FROM {self.VL}_vec c) c
            WHERE c.s >= {float(min_sim)} AND c.paper NOT IN (SELECT p FROM bad) AND c.id <> $id
            ORDER BY c.s DESC LIMIT {int(k)}""", {"id": int(gid)})]
