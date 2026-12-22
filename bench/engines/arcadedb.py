"""ArcadeDB 26.12: multi-model; claims are vertices carrying the embedding, LSM_VECTOR (JVector) index on it.

Transport: HTTP API (/api/v1/command) with a keep-alive client; SQL for vector search (vector.neighbors with
per-query efSearch, `where` prefilter and `maxDistance` range), openCypher for loading and graph queries.
Schema is declared up front (types, LONG gid with unique index, ARRAY_OF_FLOATS emb) so loads are typed.
PageRank: algo.pagerank has no label / edge-type filter, so it runs over the whole graph -> compared on papers
only, and flagged as not like-for-like. A Graph Analytical View is built before PageRank/WCC (vendor guidance).
"""
import time

import httpx

from common import Timeout, filter_sql

PROFILE = "arcadedb"
CONTAINER = "bench-arcadedb"
URL = "http://localhost:52480"
AUTH = ("root", "benchbench")
DB = "bench"
BATCH_VEC, BATCH_NODES, BATCH_EDGES = 500, 10000, 10000
ASKS = ("future", "limitation", "gap", "question", "problem")
ANSWERS = ("finding", "method", "model", "dataset")


class Engine:
    def __init__(self, tier):
        self.tier, self.ef, self.http, self.timeout_s = tier, 100, None, None
        self.claims_loaded = False
        self.VL = tier.vector_label  # claim (S/M) or paper (L)
        self.vec_ids = None
        self.filter_mode = "native prefilter (vector.neighbors where)"
        self.range_mode = "vector.neighbors(k=cap, maxDistance)"

    def _client(self):
        return httpx.Client(base_url=URL, auth=AUTH, timeout=httpx.Timeout(None, connect=10))

    def wait_ready(self, timeout=180):
        self.http = self._client()
        t = time.time()
        while True:
            try:
                if self.http.get("/api/v1/ready").status_code in (200, 204):
                    break
            except httpx.HTTPError:
                pass
            if time.time() - t > timeout:
                raise RuntimeError("arcadedb not ready")
            time.sleep(1)
        r = self.http.post("/api/v1/server", json={"command": f"create database {DB}"})
        if r.status_code not in (200, 409):
            raise RuntimeError(r.text)

    def clone(self):
        e = Engine(self.tier); e.http = self._client(); e.ef = self.ef
        return e

    def close(self):
        if self.http:
            self.http.close()

    def version(self):
        r = self.http.get("/api/v1/server", params={"mode": "basic"}).json()
        return f"arcadedb {r.get('version', '?')}"

    def storage_bytes(self):
        from common import volume_bytes
        return volume_bytes("docker_arcadedb")

    def set_timeout(self, s):
        self.timeout_s = s

    def _cmd(self, lang, command, params=None, timeout=None):
        body = {"language": lang, "command": command}
        if params:
            body["params"] = params
        to = timeout if timeout is not None else self.timeout_s
        try:
            r = self.http.post(f"/api/v1/command/{DB}", json=body, timeout=to)
        except httpx.TimeoutException:
            raise Timeout()
        if r.status_code != 200:
            if "timeout" in r.text.lower():
                raise Timeout()
            raise RuntimeError(f"{r.status_code}: {r.text[:500]}")
        return r.json()["result"]

    def sql(self, c, p=None, timeout=None):
        return self._cmd("sql", c, p, timeout)

    def cypher(self, c, p=None, timeout=None):
        return self._cmd("cypher", c, p, timeout)

    # ------------------------------------------------------------ schema
    def _schema(self):
        if getattr(self, "_schema_done", False):
            return
        vec_props = {"kind": "STRING", "year": "INTEGER", "paper": "LONG", "emb": "ARRAY_OF_FLOATS"}
        types = {"claim": vec_props, "paper": {"year": "INTEGER"}, "work": {}, "entity": {}}
        types[self.VL] = vec_props
        for label, props in types.items():
            if label not in self.tier.node_labels():
                continue
            self.sql(f"CREATE VERTEX TYPE {label} IF NOT EXISTS")
            self.sql(f"CREATE PROPERTY {label}.gid IF NOT EXISTS LONG")
            for p, t in props.items():
                self.sql(f"CREATE PROPERTY {label}.{p} IF NOT EXISTS {t}")
            self.sql(f"CREATE INDEX IF NOT EXISTS ON {label} (gid) UNIQUE")
        for name in self.tier.edge_types():
            self.sql(f"CREATE EDGE TYPE {name} IF NOT EXISTS")
        if "similar_to" in self.tier.edge_types():  # S/M only
            self.sql("CREATE PROPERTY similar_to.sim IF NOT EXISTS FLOAT")
        self._schema_done = True

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        self._schema()
        rows = meta.rows()
        for b in range(0, len(rows), BATCH_VEC):
            batch = [{"gid": i, "kind": k, "year": y, "paper": p, "emb": V[j].tolist()}
                     for j, (i, k, y, p) in enumerate(rows[b:b + BATCH_VEC], start=b)]
            self.cypher(f"UNWIND $rows AS r CREATE (:{self.VL} {{gid: r.gid, kind: r.kind, year: r.year, paper: r.paper, emb: r.emb}})",
                        {"rows": batch}, timeout=600)
        self.claims_loaded = True
        self.vec_ids = meta.select("id")

    def build_vector_index(self, m, ef_construction):
        # JVector names: maxConnections ~ M, beamWidth ~ ef_construction.
        self.sql(f"CREATE INDEX ON {self.VL} (emb) LSM_VECTOR METADATA {{dimensions: 1024, similarity: 'COSINE', "
                 f"maxConnections: {m}, beamWidth: {ef_construction}}}", timeout=7200)
        # The graph is built on first touch: force it now so build time is not charged to the first query.
        self.sql(f"SELECT vector.neighbors('{self.VL}[emb]', :q, 1) AS r", {"q": [1.0] + [0.0] * 1023}, timeout=7200)

    def set_ef(self, ef):
        self.ef = ef

    def _neighbors(self, q, k, extra=""):
        r = self.sql(f"SELECT gid FROM (SELECT expand(vector.neighbors('{self.VL}[emb]', :q, :k, {{efSearch: :ef{extra}}})))",
                     {"q": q.tolist(), "k": k, "ef": self.ef})
        return [x["gid"] for x in r]

    def knn(self, q, k):
        return self._neighbors(q, k)

    def knn_filter(self, q, k, name):
        return self._neighbors(q, k, f", where: \"{filter_sql(self.tier.manifest['filters'][name])}\"")

    def range(self, q, t, cap):
        return self._neighbors(q, cap, f", maxDistance: {1 - t}")

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        self._schema()
        props = {"claim": ["kind", "year"], "paper": ["year"]}
        for label in tier.node_labels():
            cols = ["gid", *props.get(label, [])]
            df = tier.nodes(label).select(cols)
            if label == self.VL and self.claims_loaded:  # created with their vectors (all claims on S/M; L's 6.8M papers)
                df = df.join(self.vec_ids, left_on="gid", right_on="id", how="anti")
            setp = ", ".join(f"{c}: r.{c}" for c in cols)
            for b in range(0, len(df), BATCH_NODES):  # slices, so an L tier never sits in RAM as Python objects
                self.cypher(f"UNWIND $rows AS r CREATE (:{label} {{{setp}}})", {"rows": df.slice(b, BATCH_NODES).to_dicts()}, timeout=600)
        for name, (sl, dl) in tier.edge_types().items():
            df = tier.edges(name)
            has_sim = "sim" in df.columns
            df = df.select("src", "dst", *(["sim"] if has_sim else []))
            setp = " {sim: r[2]}" if has_sim else ""
            for b in range(0, len(df), BATCH_EDGES):
                self.cypher(f"UNWIND $rows AS r MATCH (a:{sl} {{gid: r[0]}}), (b:{dl} {{gid: r[1]}}) "
                            f"CREATE (a)-[:{name}{setp}]->(b)", {"rows": [list(x) for x in df.slice(b, BATCH_EDGES).rows()]}, timeout=600)
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values()),
                "claims_preloaded_with_vectors": self.claims_loaded}

    def build_graph_indexes(self):
        pass  # gid unique indexes are part of the schema, created before the load

    def _one(self, rows):
        return list(rows[0].values())[0] if rows else None

    def khop2(self, gid):
        return self._one(self.cypher("MATCH (a:paper {gid: $g})-[:cites*1..2]->(b:paper) WHERE b.gid <> $g "
                                     "RETURN count(DISTINCT b) AS n", {"g": int(gid)}))

    def path(self, a, b, max_hops):
        r = self.cypher(f"MATCH p = shortestPath((a:paper {{gid: $a}})-[:cites*..{int(max_hops)}]-(b:paper {{gid: $b}})) "
                        f"RETURN length(p) AS n", {"a": int(a), "b": int(b)})
        return self._one(r)

    def expand(self, gid):
        return self._one(self.cypher("MATCH (c:claim {gid: $g})-[:similar_to]-(n:claim)<-[:has_claim]-(p:paper)"
                                     "-[:cites]->(q:paper) RETURN count(DISTINCT q) AS n", {"g": int(gid)}))

    def answered(self):
        return self._one(self.cypher(f"MATCH (a:claim)-[:similar_to]-(b:claim) WHERE a.kind IN {list(ASKS)} "
                                     f"AND b.kind IN {list(ANSWERS)} AND b.year > a.year RETURN count(*) AS n"))

    def independent(self):
        return self._one(self.cypher(
            "MATCH (pa:paper)-[:has_claim]->(a:claim)-[s:similar_to]->(b:claim)<-[:has_claim]-(pb:paper) "
            "WHERE s.sim >= 0.8 AND a.kind = 'finding' AND b.kind = 'finding' AND pa <> pb "
            "AND NOT (pa)-[:cites]-(pb) AND NOT (pa)-[:refs]->(:work)<-[:refs]-(pb) RETURN count(*) AS n"))

    def _view(self):
        if not getattr(self, "_view_done", False):
            try:
                self.cypher("CALL db.analyticalView.create('bench_view')", timeout=3600)
            except RuntimeError:
                pass  # if the procedure signature differs, algorithms fall back to the OLTP path
            self._view_done = True

    def pagerank(self):
        # algo.pagerank has no label/type filter: it ranks every vertex over every edge type, and yields record
        # ids. Take the top 20,000 vertices, resolve their types in one SQL call, keep the papers.
        self._view()
        top = self.cypher("CALL algo.pagerank({dampingFactor: 0.85, maxIterations: 20}) YIELD node, score "
                          "RETURN node, score ORDER BY score DESC LIMIT 20000")
        rids = [x["node"] for x in top]
        info = {x["rid"]: x for x in self.sql(f"SELECT @rid AS rid, @type AS t, gid FROM [{', '.join(rids)}]")}
        self.pagerank_note = "whole graph (no label/type filter); top-100 papers among the top 20,000 vertices"
        return [info[r]["gid"] for r in rids if info.get(r, {}).get("t") == "paper"][:100]

    def wcc(self):
        # algo.wcc(edge) covers every vertex; the WCC edge type joins one label only (similar_to: claims on S/M,
        # cites: papers on L), so every other vertex is a singleton: components = all components - other vertices.
        label, edge = self.tier.wcc_on
        self._view()
        total = self._one(self.cypher(f"CALL algo.wcc('{edge}') YIELD componentId RETURN count(DISTINCT componentId) AS n"))
        others = sum(v for k, v in self.tier.manifest["graph"]["nodes"].items() if k != label)
        return total - others

    # ------------------------------------------------------------ hybrid
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        # Vector step in SQL (per-query ef, distance cap), graph step in Cypher over the candidate gids.
        q = self.sql(f"SELECT emb, paper FROM {self.VL} WHERE gid = :g", {"g": int(gid)})[0]
        cand = self.sql(f"SELECT gid, distance FROM (SELECT expand(vector.neighbors('{self.VL}[emb]', :q, :k, "
                        f"{{efSearch: :ef, maxDistance: :d}})))", {"q": q["emb"], "k": pool, "ef": self.ef, "d": 1 - min_sim})
        if not cand:
            return []
        dist = {c["gid"]: c["distance"] for c in cand}
        if self.VL == "paper":  # L: candidates are papers themselves
            keep = self.cypher("MATCH (x:paper {gid: $g}) MATCH (c:paper) WHERE c.gid IN $c AND c <> x AND NOT (x)-[:cites]-(c) "
                               "RETURN c.gid AS gid", {"g": int(gid), "c": list(dist)})
        else:
            keep = self.cypher("MATCH (px:paper)-[:has_claim]->(x:claim {gid: $g}) "
                               "MATCH (pc:paper)-[:has_claim]->(c:claim) WHERE c.gid IN $c AND pc <> px AND NOT (px)-[:cites]-(pc) "
                               "RETURN c.gid AS gid", {"g": int(gid), "c": list(dist)})
        return sorted((x["gid"] for x in keep), key=lambda g: dist[g])[:k]
