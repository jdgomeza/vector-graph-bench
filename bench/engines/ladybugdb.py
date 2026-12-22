"""LadybugDB 0.23 (MIT fork of Kuzu), embedded, columnar on disk: vectors, graph and hybrid in one database.

    uv run --group bench python bench/run.py ladybugdb M --mem 16g     # runs inside the bench-embedded container

Claims (papers on L) are node rows with emb FLOAT[1024], copied straight from vectors.parquet (LOAD FROM);
the other node labels and every edge type are COPY'd from the tier's parquet files. Relationships are stored as
forward and backward CSR adjacency lists, so traversals are lookups rather than joins.
Vector index: the disk-based HNSW of the vector extension, cosine; mu=M (upper layer degree) and ml=2M (lower
layer degree) to match HNSW M=16, efc=ef_construction; efs swept per query. Filtered kNN: a projected graph per
filter (PROJECT_GRAPH with a node predicate) passed to QUERY_VECTOR_INDEX. Range: kNN(cap) + distance cut.
PageRank and WCC: the algo extension on a projected graph. Hybrid: one Cypher query for the excluded papers
(own + cited/citing through has_claim and cites), one vector query with k=pool, filtered in Cypher.
The buffer pool is 40% of the container cap. Vectors are COPY.d in 100k slices: one COPY of all of them left ~11 GB allocated and the index build then hit the 16 GB cap; queries time out through Connection.set_query_timeout.
"""
import ladybug as lb
import numpy as np

from common import Timeout, bench_cpus, dir_bytes, filter_sql, mem_budget, scratch

EMBEDDED = True
PROFILE, CONTAINER = "embedded", "bench-embedded"
IDX = "emb_idx"
COPY_ROWS = 100_000
CACHE_EMBEDDINGS = True  # vectors held in the buffer pool during the build (False: ~20x slower build)
ASKS = ["future", "limitation", "gap", "question", "problem"]
ANSWERS = ["finding", "method", "model", "dataset"]
NODE_PROPS = {"claim": [("kind", "STRING"), ("year", "INT64")], "paper": [("year", "INT64")]}
VEC_PROPS = [("kind", "STRING"), ("year", "INT64")]  # what vectors.parquet carries, and the filters need


class Engine:
    range_mode = "QUERY_VECTOR_INDEX(k=cap) + distance cut"

    def __init__(self, tier, ef=100):
        self.tier, self.ef, self.db, self.conn = tier, ef, None, None
        self.dir = scratch("ladybugdb")
        self.VL = tier.vector_label
        self.projected = set()
        self.timeout_ms = 0

    # ------------------------------------------------------------ plumbing
    def wait_ready(self):
        self.db = lb.Database(str(self.dir / "bench.lbdb"), buffer_pool_size=mem_budget(0.4), max_num_threads=bench_cpus())
        self.conn = lb.Connection(self.db, num_threads=bench_cpus())
        self.conn.execute("INSTALL vector")
        self.conn.execute("LOAD vector")

    def _algo(self):
        try:
            self.conn.execute("INSTALL algo")
            self.conn.execute("LOAD algo")
        except RuntimeError as e:  # 0.23, macOS and Linux: the server ships no libnetworkit, and networkit 11.2 from PyPI lacks symbols it needs
            raise NotImplementedError(f"algo extension did not load: {str(e).splitlines()[0][:160]}")

    def clone(self):
        e = Engine(self.tier, self.ef); e.db = self.db; e.conn = lb.Connection(self.db, num_threads=1)
        e.conn.execute("LOAD vector")
        return e

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def version(self):
        return f"ladybug {lb.__version__}"

    def storage_bytes(self):
        try:
            self.conn.execute("CHECKPOINT")
        except Exception:
            pass
        return dir_bytes(self.dir)

    def set_timeout(self, s):
        self.timeout_ms = int(s * 1000)
        self.conn.set_query_timeout(self.timeout_ms)

    def set_ef(self, ef):
        self.ef = ef

    def _q(self, cypher, params=None):
        try:
            r = self.conn.execute(cypher, params or {})
        except RuntimeError as e:
            if "interrupt" in str(e).lower() or "timeout" in str(e).lower():
                raise Timeout()
            raise
        return r.get_all()

    def _has_table(self, name):
        return any(r[1] == name for r in self._q("CALL show_tables() RETURN *"))

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        dim = V.shape[1]
        props = "".join(f", {c} {t}" for c, t in VEC_PROPS)
        self._q(f"CREATE NODE TABLE {self.VL}(gid INT64 PRIMARY KEY{props}, emb FLOAT[{dim}])")
        cols = ", ".join(["id", *(c for c, _ in VEC_PROPS)])
        # In slices: one COPY of every vector needs a buffer pool larger than the whole vector column.
        ids = meta["id"].to_numpy()
        for lo in range(0, len(ids), COPY_ROWS):
            a, b = int(ids[lo]), int(ids[min(lo + COPY_ROWS, len(ids)) - 1])
            self._q(f"COPY {self.VL} FROM (LOAD FROM '{self.tier.dir / 'vectors.parquet'}' "
                    f"WHERE id >= {a} AND id <= {b} RETURN {cols}, vec)")

    def build_vector_index(self, m, ef_construction):
        self._q(f"CALL CREATE_VECTOR_INDEX('{self.VL}', '{IDX}', 'emb', mu := {m}, ml := {2 * m}, metric := 'cosine', "
                f"efc := {ef_construction}, cache_embeddings := {str(CACHE_EMBEDDINGS).lower()})")

    def _vq(self, table, q, k, ret="node.gid"):
        return self._q(f"CALL QUERY_VECTOR_INDEX('{table}', '{IDX}', $q, {int(k)}, efs := {int(self.ef)}) "
                       f"RETURN {ret} ORDER BY distance", {"q": np.asarray(q, np.float32).tolist()})

    def knn(self, q, k):
        return [r[0] for r in self._vq(self.VL, q, k)]

    def knn_filter(self, q, k, name):
        g = f"f_{name}"
        if g not in self.projected:
            pred = filter_sql(self.tier.manifest["filters"][name], kind="n.kind", year="n.year")
            self._q(f"CALL PROJECT_GRAPH('{g}', {{'{self.VL}': \"{pred}\"}}, [])")
            self.projected.add(g)
        return [r[0] for r in self._vq(g, q, k)]

    def range(self, q, t, cap):
        return [r[0] for r in self._vq(self.VL, q, cap, "node.gid, distance") if r[1] <= 1 - t]

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        if self.VL == "paper":
            raise NotImplementedError("L tier: papers without vectors would need a second COPY; not written yet")
        for label in tier.node_labels():
            if label == self.VL and self._has_table(label):
                continue  # created with the vectors
            props = NODE_PROPS.get(label, [])
            self._q(f"CREATE NODE TABLE {label}(gid INT64 PRIMARY KEY{''.join(f', {c} {t}' for c, t in props)})")
            cols = ", ".join(["gid", *(c for c, _ in props)])
            self._q(f"COPY {label} FROM (LOAD FROM '{tier.dir / 'nodes' / f'{label}.parquet'}' RETURN {cols})")
        for name, (sl, dl) in tier.edge_types().items():
            sim = name == "similar_to"
            self._q(f"CREATE REL TABLE {name}(FROM {sl} TO {dl}{', sim FLOAT' if sim else ''})")
            self._q(f"COPY {name} FROM (LOAD FROM '{tier.dir / 'edges' / f'{name}.parquet'}' "
                    f"RETURN src, dst{', sim' if sim else ''})")
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values())}

    def build_graph_indexes(self):
        pass  # primary-key hash index on gid and CSR adjacency are built by COPY

    def khop2(self, gid):
        return self._q("MATCH (a:paper)-[:cites*1..2]->(b:paper) WHERE a.gid = $g AND b.gid <> $g "
                       "RETURN count(DISTINCT b.gid)", {"g": int(gid)})[0][0]

    def path(self, a, b, max_hops):
        r = self._q(f"MATCH (a:paper)-[e:cites* SHORTEST 1..{int(max_hops)}]-(b:paper) WHERE a.gid = $a AND b.gid = $b "
                    "RETURN length(e)", {"a": int(a), "b": int(b)})
        return r[0][0] if r else (0 if int(a) == int(b) else None)

    def expand(self, gid):
        return self._q("MATCH (c:claim)-[:similar_to]-(n:claim)<-[:has_claim]-(p:paper)-[:cites]->(q:paper) "
                       "WHERE c.gid = $g RETURN count(DISTINCT q.gid)", {"g": int(gid)})[0][0]

    def answered(self):
        return self._q("MATCH (a:claim)-[:similar_to]-(b:claim) WHERE list_contains($asks, a.kind) AND list_contains($answers, b.kind) "
                       "AND b.year > a.year RETURN count(*)", {"asks": ASKS, "answers": ANSWERS})[0][0]

    def independent(self):
        return self._q("MATCH (pa:paper)-[:has_claim]->(a:claim)-[s:similar_to]->(b:claim)<-[:has_claim]-(pb:paper) "
                       "WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND pa.gid <> pb.gid "
                       "AND NOT EXISTS { MATCH (pa)-[:cites]-(pb) } "
                       "AND NOT EXISTS { MATCH (pa)-[:refs]->(:work)<-[:refs]-(pb) } RETURN count(*)")[0][0]

    def _project(self, name, label, edge):
        self._algo()
        if name not in self.projected:
            self._q(f"CALL PROJECT_GRAPH('{name}', ['{label}'], ['{edge}'])")
            self.projected.add(name)

    def pagerank(self):
        self._project("g_pr", "paper", "cites")
        return [r[0] for r in self._q("CALL page_rank('g_pr', dampingFactor := 0.85, maxIterations := 20, tolerance := 0.0) "
                                      "RETURN node.gid, rank ORDER BY rank DESC LIMIT 100")]

    def wcc(self):
        label, edge = self.tier.wcc_on
        self._project("g_wcc", label, edge)
        return self._q("CALL weakly_connected_components('g_wcc', maxIterations := 10000) "
                       "RETURN count(DISTINCT group_id)")[0][0]

    # ------------------------------------------------------------ hybrid
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        if self.VL == "paper":  # L: the vector is the paper itself
            r = self._q("MATCH (p:paper) WHERE p.gid = $g OPTIONAL MATCH (p)-[:cites]-(x:paper) "
                        "WITH p, collect(x.gid) AS xs RETURN p.emb, list_concat(xs, [p.gid])", {"g": int(gid)})
        else:
            r = self._q("MATCH (p:paper)-[:has_claim]->(c:claim) WHERE c.gid = $g OPTIONAL MATCH (p)-[:cites]-(x:paper) "
                        "WITH c, p, collect(x.gid) AS xs RETURN c.emb, list_concat(xs, [p.gid])", {"g": int(gid)})
        if not r:
            return []
        emb, bad = r[0]
        own = "n.gid" if self.VL == "paper" else "pp.gid"
        tail = "" if self.VL == "paper" else "OPTIONAL MATCH (pp:paper)-[:has_claim]->(n) "
        rows = self._q(f"CALL QUERY_VECTOR_INDEX('{self.VL}', '{IDX}', $q, {int(pool)}, efs := {int(max(self.ef, pool))}) "
                       f"WITH node AS n, distance WHERE distance <= $dmax {tail}"
                       f"WITH n, distance, {own} AS pg WHERE pg IS NULL OR NOT list_contains($bad, pg) "
                       f"RETURN n.gid ORDER BY distance LIMIT {int(k)}",
                       {"q": emb, "dmax": 1 - min_sim, "bad": bad})
        return [x[0] for x in rows]
