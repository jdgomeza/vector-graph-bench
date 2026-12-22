"""Postgres 18 + pgvector 1.0 (vectors, hybrid) + Apache AGE 1.8 (graph, openCypher).

Vectors: claim_vec(id, kind, year, paper, emb vector(1024)), HNSW cosine, btree on (kind, year).
Graph: AGE graph 'g' loaded with load_labels_from_file / load_edges_from_file from CSV (AGE ids must be
positive, so AGE id = gid + 1), GIN index on vertex properties, btree on edge start_id/end_id.
Hybrid: pgvector candidates + a relational cites(src, dst) table (vectors can't live in agtype).
PageRank and WCC: AGE has none built in -> unsupported.
"""
import time

import numpy as np
import polars as pl
import psycopg
from pgvector.psycopg import register_vector

from common import Timeout, filter_sql

PROFILE = "postgres"
CONTAINER = "bench-postgres"
DSN = "host=localhost port=55432 user=postgres password=bench dbname=bench"
ASKS = ("future", "limitation", "gap", "question", "problem")
ANSWERS = ("finding", "method", "model", "dataset")


def _cypher_list(xs):
    return "[" + ", ".join(f"'{x}'" for x in xs) + "]"


class Engine:
    def __init__(self, tier, ef=100):
        self.tier, self.ef, self.conn = tier, ef, None
        self.range_mode = "knn(cap) + distance cut in MATERIALIZED CTE"

    # ------------------------------------------------------------ plumbing
    def wait_ready(self, timeout=120):
        t = time.time()
        while True:
            try:
                self.conn = psycopg.connect(DSN, autocommit=True)
                break
            except psycopg.OperationalError:
                if time.time() - t > timeout:
                    raise
                time.sleep(1)
        self.conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        self.conn.execute("CREATE EXTENSION IF NOT EXISTS age")
        self._session(self.conn)

    def _session(self, conn):
        register_vector(conn)
        conn.execute("LOAD 'age'")
        conn.execute("SET search_path = ag_catalog, public")
        conn.execute(f"SET hnsw.ef_search = {self.ef}")

    def clone(self):
        e = Engine(self.tier, self.ef)
        e.conn = psycopg.connect(DSN, autocommit=True)
        e._session(e.conn)
        return e

    def close(self):
        if self.conn:
            self.conn.close()

    def version(self):
        v = dict(self.conn.execute("SELECT extname, extversion FROM pg_extension").fetchall())
        pg = self.conn.execute("SHOW server_version").fetchone()[0]
        return f"pg{pg} vector{v.get('vector')} age{v.get('age')}"

    def storage_bytes(self):
        return self.conn.execute("SELECT pg_database_size('bench')").fetchone()[0]

    def set_timeout(self, s):
        self.timeout_s = s
        self.conn.execute(f"SET statement_timeout = '{int(s * 1000)}ms'")

    # AGE's variable-length match builds an in-memory copy of the whole graph in each connection on first use. If
    # that first query is cancelled (statement_timeout) the copy stays half built and later queries on the same
    # connection return wrong answers fast (reproduced on Lmini: 100% -> 0% correct). So: build it once, untimed,
    # before the timed graph queries. A cancel after it is built leaves it intact (also checked on Lmini), so a
    # timeout only needs a fresh connection if the copy was never built (rebuilding takes ~220 s on L).
    def warm_graph(self):
        self.conn.execute("SET statement_timeout = 0")
        self._cy("MATCH (a:paper) WITH a LIMIT 1 MATCH (a)-[:cites*1..2]->(b:paper) RETURN count(b)")
        self._warm = True
        self.set_timeout(getattr(self, "timeout_s", 0))

    def is_crash(self, e):
        return isinstance(e, psycopg.OperationalError)

    def recover_crash(self):  # a backend killed by the OOM killer restarts the whole server (crash recovery)
        try:
            self.conn.close()
        except Exception:
            pass
        self.wait_ready(timeout=1800)
        self._warm = False
        self.set_timeout(getattr(self, "timeout_s", 0))

    def after_timeout(self):
        if getattr(self, "_warm", False):
            return
        self.conn.close()
        self.conn = psycopg.connect(DSN, autocommit=True)
        self._session(self.conn)
        self.set_timeout(getattr(self, "timeout_s", 0))

    def _q(self, sql, params=None, conn=None):
        try:
            return (conn or self.conn).execute(sql, params).fetchall()
        except psycopg.errors.QueryCanceled:
            raise Timeout()

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        c = self.conn
        c.execute("DROP TABLE IF EXISTS claim_vec")
        c.execute("CREATE TABLE claim_vec (id bigint PRIMARY KEY, kind text, year int, paper bigint, emb vector(1024))")
        rows = meta.rows()
        with c.cursor().copy("COPY claim_vec (id, kind, year, paper, emb) FROM STDIN WITH (FORMAT BINARY)") as cp:
            cp.set_types(["bigint", "text", "int4", "bigint", "vector"])
            for (i, kind, year, paper), v in zip(rows, V):
                cp.write_row([i, kind, year, paper, v])
        c.execute("CREATE INDEX ON claim_vec (kind, year)")
        c.execute("VACUUM ANALYZE claim_vec")

    def build_vector_index(self, m, ef_construction):
        self.conn.execute(f"CREATE INDEX claim_vec_hnsw ON claim_vec USING hnsw (emb vector_cosine_ops) "
                          f"WITH (m = {m}, ef_construction = {ef_construction})")

    def set_ef(self, ef):
        self.ef = ef
        self.conn.execute(f"SET hnsw.ef_search = {ef}")

    def knn(self, q, k):
        return [r[0] for r in self.conn.execute("SELECT id FROM claim_vec ORDER BY emb <=> %s LIMIT %s", (q, k)).fetchall()]

    def knn_filter(self, q, k, name):
        return [r[0] for r in self.conn.execute(
            f"SELECT id FROM claim_vec WHERE {filter_sql(self.tier.manifest['filters'][name])} ORDER BY emb <=> %s LIMIT %s", (q, k)).fetchall()]

    def range(self, q, t, cap):
        # pgvector 1.0: distance filters belong outside a MATERIALIZED ORDER BY/LIMIT CTE.
        return [r[0] for r in self.conn.execute(
            "WITH c AS MATERIALIZED (SELECT id, emb <=> %s AS d FROM claim_vec ORDER BY emb <=> %s LIMIT %s) "
            "SELECT id FROM c WHERE d <= %s", (q, q, cap, 1 - t)).fetchall()]

    # ------------------------------------------------------------ graph (AGE)
    def _csvs(self):
        """Write AGE CSVs once per tier under data/bench/<tier>/age/ (mounted at /import/<tier>/age)."""
        out = self.tier.dir / "age"
        out.mkdir(exist_ok=True)
        props = {"claim": ["kind", "year"], "paper": ["year"]}
        for label in self.tier.node_labels():
            p = out / f"v_{label}.csv"
            if not p.exists():
                df = self.tier.nodes(label)
                # load_as_agtype parses each value as agtype: numbers stay numbers, strings need JSON quotes.
                df.select((pl.col("gid") + 1).alias("id"), "gid",
                          *[('"' + pl.col(c) + '"').alias(c) if df.schema[c] == pl.String else c
                            for c in props.get(label, [])]).write_csv(p)
        for name, (sl, dl) in self.tier.edge_types().items():
            p = out / f"e_{name}.csv"
            if not p.exists():
                df = self.tier.edges(name)
                cols = [(pl.col("src") + 1).alias("start_id"), pl.lit(sl).alias("start_vertex_type"),
                        (pl.col("dst") + 1).alias("end_id"), pl.lit(dl).alias("end_vertex_type")]
                if "sim" in df.columns:
                    cols.append("sim")
                df.select(cols).write_csv(p)
        return f"{self.tier.name}/age"  # relative to /tmp/age, where AGE 1.8 confines file loads

    def load_graph(self, tier):
        d = self._csvs()
        c = self.conn
        c.execute("SELECT drop_graph('bgraph', true)") if c.execute(
            "SELECT 1 FROM ag_catalog.ag_graph WHERE name = 'bgraph'").fetchone() else None
        c.execute("SELECT create_graph('bgraph')")
        for label in tier.node_labels():
            c.execute(f"SELECT create_vlabel('bgraph', '{label}')")
            c.execute(f"SELECT load_labels_from_file('bgraph', '{label}', '{d}/v_{label}.csv', true, true)")
        for name in tier.edge_types():
            c.execute(f"SELECT create_elabel('bgraph', '{name}')")
            c.execute(f"SELECT load_edges_from_file('bgraph', '{name}', '{d}/e_{name}.csv', true)")
        # Relational copy of cites for the hybrid query (the Postgres way to join vectors and edges).
        c.execute("DROP TABLE IF EXISTS pcites")
        c.execute("CREATE TABLE pcites (src bigint, dst bigint)")
        e = tier.edges("cites").select("src", "dst")
        with c.cursor().copy("COPY pcites (src, dst) FROM STDIN (FORMAT csv)") as cp:
            for b in range(0, len(e), 1_000_000):  # CSV chunks: 176M edges on L, one Python call per million
                cp.write(e.slice(b, 1_000_000).write_csv(include_header=False))
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values())}

    def build_graph_indexes(self):
        c = self.conn
        for label in self.tier.node_labels():
            c.execute(f'CREATE INDEX ON bgraph."{label}" USING gin (properties)')
            c.execute(f'CREATE INDEX ON bgraph."{label}" (id)')
        for name in self.tier.edge_types():
            c.execute(f'CREATE INDEX ON bgraph."{name}" (start_id)')
            c.execute(f'CREATE INDEX ON bgraph."{name}" (end_id)')
        c.execute("CREATE INDEX ON pcites (src, dst)")
        c.execute("CREATE INDEX ON pcites (dst, src)")
        c.execute("ANALYZE")

    def _cy(self, body, cols="(r agtype)"):
        rows = self._q(f"SELECT * FROM cypher('bgraph', $$ {body} $$) AS {cols}")
        return rows

    def khop2(self, gid):
        r = self._cy(f"MATCH (a:paper {{gid: {int(gid)}}})-[:cites*1..2]->(b:paper) WHERE b.gid <> {int(gid)} "
                     f"RETURN count(DISTINCT b)")
        return int(str(r[0][0]))

    def path(self, a, b, max_hops):
        r = self._q(
            "SELECT count(*), min(age_length(p)::text::int) FROM age_shortest_path('\"bgraph\"'::agtype, "
            f"(SELECT id::agtype FROM bgraph.paper WHERE properties @> '{{\"gid\": {int(a)}}}'::agtype), "
            f"(SELECT id::agtype FROM bgraph.paper WHERE properties @> '{{\"gid\": {int(b)}}}'::agtype), "
            f"'\"cites\"'::agtype, '\"any\"'::agtype, NULL, {int(max_hops)}::agtype) AS p")
        n, length = r[0]
        return None if not n else length

    # AGE turns an undirected edge pattern into an OR join condition, and the planner then nests loops over
    # every edge (3.6 billion rows for one S expand). Each undirected pattern is split into its two directions.
    def expand(self, gid):
        tail = "(n:claim)<-[:has_claim]-(p:paper)-[:cites]->(q:paper) RETURN q.gid"
        r = self._cy(f"MATCH (c:claim {{gid: {int(gid)}}})-[:similar_to]->{tail} UNION "
                     f"MATCH (c:claim {{gid: {int(gid)}}})<-[:similar_to]-{tail}")
        return len(r)

    def answered(self):
        where = (f"a.kind IN {_cypher_list(ASKS)} AND b.kind IN {_cypher_list(ANSWERS)} AND b.year > a.year "
                 f"RETURN count(*)")
        n1 = self._cy(f"MATCH (a:claim)-[:similar_to]->(b:claim) WHERE {where}")[0][0]
        n2 = self._cy(f"MATCH (a:claim)<-[:similar_to]-(b:claim) WHERE {where}")[0][0]
        return int(str(n1)) + int(str(n2))

    def independent(self):
        r = self._cy("MATCH (pa:paper)-[:has_claim]->(a:claim)-[s:similar_to]->(b:claim)<-[:has_claim]-(pb:paper) "
                     "WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND pa <> pb "
                     "AND NOT EXISTS((pa)-[:cites]->(pb)) AND NOT EXISTS((pb)-[:cites]->(pa)) "
                     "AND NOT EXISTS((pa)-[:refs]->(:work)<-[:refs]-(pb)) RETURN count(*)")
        return int(str(r[0][0]))

    def pagerank(self):
        raise NotImplementedError("AGE has no built-in PageRank")

    def wcc(self):
        raise NotImplementedError("AGE has no built-in WCC")

    # ------------------------------------------------------------ hybrid
    def citation_neighbourhood(self, gid):
        """Own paper of a claim plus every paper it cites or is cited by (for the two-server hybrid)."""
        own = (f"SELECT {int(gid)}::bigint AS p" if self.tier.vector_label == "paper" else  # L: the vector is the paper
               "SELECT (r::text)::bigint AS p FROM cypher('bgraph', $$ "
               f"MATCH (p:paper)-[:has_claim]->(:claim {{gid: {int(gid)}}}) RETURN p.gid $$) AS (r agtype)")
        rows = self._q(
            f"WITH px AS MATERIALIZED ({own}) "
            "SELECT p FROM px UNION SELECT x.dst FROM pcites x, px WHERE x.src = px.p "
            "UNION SELECT x.src FROM pcites x, px WHERE x.dst = px.p")
        return [r[0] for r in rows]

    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        rows = self._q(
            "WITH q AS MATERIALIZED (SELECT emb, paper FROM claim_vec WHERE id = %(id)s), "
            "knn AS MATERIALIZED (SELECT c.id, c.paper, c.emb <=> (SELECT emb FROM q) AS d FROM claim_vec c "
            "                     ORDER BY c.emb <=> (SELECT emb FROM q) LIMIT %(pool)s) "
            "SELECT knn.id FROM knn, q WHERE knn.d <= %(dmax)s AND knn.paper <> q.paper "
            "AND NOT EXISTS (SELECT 1 FROM pcites x WHERE (x.src = q.paper AND x.dst = knn.paper) "
            "                                     OR (x.src = knn.paper AND x.dst = q.paper)) "
            "ORDER BY knn.d LIMIT %(k)s",
            {"id": int(gid), "pool": pool, "dmax": 1 - min_sim, "k": k})
        return [r[0] for r in rows]
