"""FalkorDB 6.4: one property graph holds everything; claim nodes carry the embedding (vecf32) and an
HNSW vector index, so vector, graph and hybrid workloads run on the same nodes.

Loading: UNWIND batches over the Python client (the bulk loader can't write vecf32 values).
Range indexes on gid for every label are created before edges so MATCH-by-gid during edge creation is indexed.
Vector index: efRuntime is an index option, not a query option -> fixed at EF_RUNTIME, no ef sweep.
Filtered kNN: no prefilter in FalkorDB -> oversampled post-filter (mode recorded).
Range: kNN with k = cap, then a distance cut (score is cosine distance).
"""
import math
import time

import numpy as np
from falkordb import FalkorDB
from redis.exceptions import ResponseError

from common import Timeout, filter_sql

PROFILE = "falkordb"
CONTAINER = "bench-falkordb"
PORT = 56379
GRAPH = "bench"
EF_RUNTIME = 100
BATCH_NODES, BATCH_VEC, BATCH_EDGES = 20000, 1000, 20000
ASKS = ("future", "limitation", "gap", "question", "problem")
ANSWERS = ("finding", "method", "model", "dataset")


class Engine:
    ef_fixed = EF_RUNTIME

    def __init__(self, tier):
        self.tier, self.db, self.g = tier, None, None
        self.timeout_ms = None
        self.claims_loaded = False
        self.VL = tier.vector_label  # claim (S/M) or paper (L)
        self.vec_ids = None
        self.filter_mode = "post-filter, k * 3 / selectivity candidates (cap 4096)"
        self.range_mode = "knn(cap) + distance cut"

    def wait_ready(self, timeout=60):
        t = time.time()
        while True:
            try:
                self.db = FalkorDB(host="localhost", port=PORT)
                self.db.connection.ping()
                break
            except Exception:
                if time.time() - t > timeout:
                    raise
                time.sleep(1)
        self.g = self.db.select_graph(GRAPH)

    def clone(self):
        e = Engine(self.tier)
        e.db = FalkorDB(host="localhost", port=PORT); e.g = e.db.select_graph(GRAPH)
        return e

    def close(self):
        try:
            self.db.connection.close()
        except Exception:
            pass

    def version(self):
        info = self.db.connection.execute_command("MODULE", "LIST")
        for m in info:
            d = {m[i].decode() if isinstance(m[i], bytes) else m[i]: m[i + 1] for i in range(0, len(m), 2)}
            if str(d.get("name", b"")).lower().find("graph") >= 0 or d.get("name") in (b"graph", "graph"):
                return f"falkordb module {d.get('ver')}"
        return "falkordb"

    def storage_bytes(self):
        return int(self.db.connection.info("memory")["used_memory"])

    def set_timeout(self, s):
        self.timeout_ms = int(s * 1000)

    def _q(self, q, params=None, timeout=None):
        try:
            return self.g.query(q, params, timeout=timeout or self.timeout_ms).result_set
        except ResponseError as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                raise Timeout()
            raise

    def _ro(self, q, params=None):
        try:
            return self.g.ro_query(q, params, timeout=self.timeout_ms).result_set
        except ResponseError as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                raise Timeout()
            raise

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        self._q(f"CREATE INDEX FOR (c:{self.VL}) ON (c.gid)")
        rows = meta.rows()
        for b in range(0, len(rows), BATCH_VEC):
            batch = [{"gid": i, "kind": k, "year": y, "paper": p, "v": V[j].tolist()}
                     for j, (i, k, y, p) in enumerate(rows[b:b + BATCH_VEC], start=b)]
            self._q(f"UNWIND $rows AS r CREATE (:{self.VL} {{gid: r.gid, kind: r.kind, year: r.year, paper: r.paper, "
                    "emb: vecf32(r.v)})", {"rows": batch}, timeout=0)
        self.claims_loaded = True
        self.vec_ids = meta.select("id")
        self.selectivity = {n: f["selectivity"] for n, f in self.tier.manifest["filters"].items()}

    def build_vector_index(self, m, ef_construction):
        self._q(f"CREATE VECTOR INDEX FOR (c:{self.VL}) ON (c.emb) OPTIONS {{dimension: 1024, similarityFunction: 'cosine', "
                f"M: {m}, efConstruction: {ef_construction}, efRuntime: {EF_RUNTIME}}}")
        self._wait_indexes()

    def _wait_indexes(self, timeout=7200):
        t = time.time()
        while time.time() - t < timeout:
            rows = self._q("CALL db.indexes() YIELD label, properties, status RETURN label, properties, status")
            if all(str(r[2]).upper() == "OPERATIONAL" for r in rows):
                return
            time.sleep(0.5)
        raise RuntimeError("indexes not operational")

    def set_ef(self, ef):
        pass  # fixed at index creation (efRuntime)

    def knn(self, q, k):
        r = self._ro(f"CALL db.idx.vector.queryNodes('{self.VL}', 'emb', $k, vecf32($q)) YIELD node, score "
                     "RETURN node.gid", {"k": k, "q": q.tolist()})
        return [x[0] for x in r]

    def knn_filter(self, q, k, name):
        cand = min(4096, math.ceil(k * 3 / max(self.selectivity[name], 1e-4)))
        r = self._ro(f"CALL db.idx.vector.queryNodes('{self.VL}', 'emb', $n, vecf32($q)) YIELD node AS c, score "
                     f"WHERE {filter_sql(self.tier.manifest['filters'][name], kind="c.kind", year="c.year")} RETURN c.gid ORDER BY score LIMIT $k", {"n": cand, "k": k, "q": q.tolist()})
        return [x[0] for x in r]

    def range(self, q, t, cap):
        r = self._ro(f"CALL db.idx.vector.queryNodes('{self.VL}', 'emb', $n, vecf32($q)) YIELD node, score "
                     "WHERE score <= $d RETURN node.gid", {"n": cap, "d": 1 - t, "q": q.tolist()})
        return [x[0] for x in r]

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        props = {"claim": ["kind", "year"], "paper": ["year"]}
        for label in tier.node_labels():
            preloaded = label == self.VL and self.claims_loaded
            if not preloaded:
                self._q(f"CREATE INDEX FOR (n:{label}) ON (n.gid)")
            cols = ["gid", *props.get(label, [])]
            df = tier.nodes(label).select(cols)
            if preloaded:  # nodes created with their vectors are skipped (all claims on S/M; the 6.8M papers on L)
                df = df.join(self.vec_ids, left_on="gid", right_on="id", how="anti")
            setp = ", ".join(f"{c}: r.{c}" for c in cols)
            for b in range(0, len(df), BATCH_NODES):  # slices, so an L tier never sits in RAM as Python objects
                self._q(f"UNWIND $rows AS r CREATE (:{label} {{{setp}}})", {"rows": df.slice(b, BATCH_NODES).to_dicts()}, timeout=0)
        self._wait_indexes()
        for name, (sl, dl) in tier.edge_types().items():
            df = tier.edges(name)
            has_sim = "sim" in df.columns
            df = df.select("src", "dst", *(["sim"] if has_sim else []))
            setp = " {sim: r[2]}" if has_sim else ""
            for b in range(0, len(df), BATCH_EDGES):
                self._q(f"UNWIND $rows AS r MATCH (a:{sl} {{gid: r[0]}}), (b:{dl} {{gid: r[1]}}) "
                        f"CREATE (a)-[:{name}{setp}]->(b)", {"rows": [list(x) for x in df.slice(b, BATCH_EDGES).rows()]}, timeout=0)
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values()),
                "claims_preloaded_with_vectors": self.claims_loaded}

    def build_graph_indexes(self):
        self._wait_indexes()  # gid range indexes are created before edge load

    def khop2(self, gid):
        return self._ro("MATCH (a:paper {gid: $g})-[:cites*1..2]->(b:paper) WHERE b.gid <> $g RETURN count(DISTINCT b)",
                        {"g": int(gid)})[0][0]

    def path(self, a, b, max_hops):
        r = self._ro(f"MATCH (a:paper {{gid: $a}}), (b:paper {{gid: $b}}) "
                     f"WITH shortestPath((a)-[:cites*..{int(max_hops)}]-(b)) AS p RETURN length(p)",
                     {"a": int(a), "b": int(b)})
        return r[0][0] if r and r[0][0] is not None else None

    def expand(self, gid):
        return self._ro("MATCH (c:claim {gid: $g})-[:similar_to]-(n:claim)<-[:has_claim]-(p:paper)-[:cites]->(q:paper) "
                        "RETURN count(DISTINCT q)", {"g": int(gid)})[0][0]

    def answered(self):
        return self._ro(f"MATCH (a:claim)-[:similar_to]-(b:claim) WHERE a.kind IN {list(ASKS)} "
                        f"AND b.kind IN {list(ANSWERS)} AND b.year > a.year RETURN count(*)")[0][0]

    def independent(self):
        return self._ro("MATCH (pa:paper)-[:has_claim]->(a:claim)-[s:similar_to]->(b:claim)<-[:has_claim]-(pb:paper) "
                        "WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND pa <> pb "
                        "AND NOT (pa)-[:cites]-(pb) AND NOT (pa)-[:refs]->(:work)<-[:refs]-(pb) RETURN count(*)")[0][0]

    def pagerank(self):
        r = self._ro("CALL algo.pageRank('paper', 'cites') YIELD node, score "
                     "RETURN node.gid ORDER BY score DESC LIMIT 100")
        return [x[0] for x in r]

    def wcc(self):
        label, edge = self.tier.wcc_on
        return self._ro(f"CALL algo.WCC({{nodeLabels: ['{label}'], relationshipTypes: ['{edge}']}}) "
                        "YIELD componentId RETURN count(DISTINCT componentId)")[0][0]

    # ------------------------------------------------------------ hybrid
    def citation_neighbourhood(self, gid):
        """Own paper of a claim plus every paper it cites or is cited by (for the two-server hybrid)."""
        own = "(px:paper {gid: $g})" if self.VL == "paper" else "(px:paper)-[:has_claim]->(:claim {gid: $g})"
        r = self._ro(f"MATCH {own} OPTIONAL MATCH (px)-[:cites]-(o:paper) "
                     "RETURN px.gid, collect(DISTINCT o.gid)", {"g": int(gid)})
        return [r[0][0], *r[0][1]] if r else []

    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        if self.VL == "paper":  # L: nearest papers that neither cite nor are cited by the query paper
            r = self._ro("MATCH (x:paper {gid: $g}) "
                         "CALL db.idx.vector.queryNodes('paper', 'emb', $pool, x.emb) YIELD node AS c, score "
                         "WHERE score <= $d AND c <> x AND NOT (x)-[:cites]-(c) "
                         "RETURN c.gid ORDER BY score LIMIT $k",
                         {"g": int(gid), "pool": pool, "d": 1 - min_sim, "k": k})
            return [x[0] for x in r]
        r = self._ro("MATCH (px:paper)-[:has_claim]->(x:claim {gid: $g}) "
                     "CALL db.idx.vector.queryNodes('claim', 'emb', $pool, x.emb) YIELD node AS c, score "
                     "WHERE score <= $d "
                     "MATCH (pc:paper)-[:has_claim]->(c) WHERE pc <> px AND NOT (px)-[:cites]-(pc) "
                     "RETURN c.gid ORDER BY score LIMIT $k",
                     {"g": int(gid), "pool": pool, "d": 1 - min_sim, "k": k})
        return [x[0] for x in r]
