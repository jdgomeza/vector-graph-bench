"""SurrealDB 4.1 (SurrealKV): records addressed by id (claim:<gid>, paper:<gid>, ...), edges are relation
tables (INSERT RELATION), the embedding is a field of claim with an HNSW index.

Idioms used: KNN operator `emb <|k,ef|> $q` (ef per query), `vector::distance::knn()`, recursive traversal
`.{..2+collect}` and `.{..N+shortest=record}`, and edge tables queried directly for the global patterns.
No built-in PageRank / WCC -> unsupported. Timeouts: SurrealQL `TIMEOUT` clause.
"""
import time

from surrealdb import RecordID, Surreal

from common import Timeout, filter_sql

PROFILE = "surrealdb"
CONTAINER = "bench-surrealdb"
URL = "ws://localhost:58000/rpc"
BATCH_VEC, BATCH_NODES, BATCH_EDGES = 500, 10000, 10000
ASKS = ["future", "limitation", "gap", "question", "problem"]
ANSWERS = ["finding", "method", "model", "dataset"]


class Engine:
    def __init__(self, tier):
        self.tier, self.ef, self.db, self.timeout_s = tier, 100, None, 30
        self.claims_loaded = False
        self.VL = tier.vector_label  # claim (S/M) or paper (L)
        self.vec_ids = None
        self.filter_mode = "native (KNN operator + WHERE)"
        self.range_mode = "knn(cap) + distance cut"

    def _connect(self):
        db = Surreal(URL)
        db.signin({"username": "root", "password": "bench"})
        db.use("bench", "bench")
        return db

    def wait_ready(self, timeout=60):
        t = time.time()
        while True:
            try:
                self.db = self._connect(); break
            except Exception:
                if time.time() - t > timeout:
                    raise
                time.sleep(1)

    def clone(self):
        e = Engine(self.tier); e.db = self._connect(); e.ef = self.ef
        return e

    def close(self):
        try:
            self.db.close()
        except Exception:
            pass

    def version(self):
        return f"surrealdb {self.db.version()}"

    def storage_bytes(self):
        from common import volume_bytes
        return volume_bytes("docker_surrealdb")

    def set_timeout(self, s):
        self.timeout_s = s

    def _q(self, sql, vars=None, wait=-1):
        # The client gives up on a reply after 30 s by default: wait a little past the server-side TIMEOUT
        # for queries, and indefinitely (wait=None) for loads and index builds.
        if wait == -1:
            wait = self.timeout_s + 30
        try:
            with self.db.timeout(wait):
                return self.db.query(sql, vars).execute()
        except Exception as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                raise Timeout()
            raise

    def _last(self, sql, vars=None):
        return self._q(sql, vars)[-1]

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        rows = meta.rows()
        for b in range(0, len(rows), BATCH_VEC):
            batch = [{"id": i, "kind": k, "year": y, "emb": V[j].tolist(),
                      **({} if self.VL == "paper" else {"paper": RecordID("paper", p)})}
                     for j, (i, k, y, p) in enumerate(rows[b:b + BATCH_VEC], start=b)]
            self._q(f"INSERT INTO {self.VL} $rows RETURN NONE", {"rows": batch}, wait=None)
        self.claims_loaded = True
        self.vec_ids = meta.select("id")

    def build_vector_index(self, m, ef_construction):
        self._q(f"DEFINE INDEX {self.VL}_emb ON {self.VL} FIELDS emb HNSW DIMENSION 1024 DIST COSINE TYPE F32 "
                f"EFC {ef_construction} M {m}", wait=None)
        self._q(f"DEFINE INDEX {self.VL}_kind ON {self.VL} FIELDS kind, year", wait=None)

    def set_ef(self, ef):
        self.ef = ef

    def knn(self, q, k):
        return self._last(f"SELECT VALUE record::id(id) FROM {self.VL} WHERE emb <|{k},{max(self.ef, k)}|> $q", {"q": q.tolist()})

    def knn_filter(self, q, k, name):
        return self._last(f"SELECT VALUE record::id(id) FROM {self.VL} WHERE {filter_sql(self.tier.manifest['filters'][name])} AND emb <|{k},{max(self.ef, k)}|> $q",
                          {"q": q.tolist()})

    def range(self, q, t, cap):
        return self._last(f"SELECT VALUE i FROM (SELECT record::id(id) AS i, vector::distance::knn() AS d FROM {self.VL} "
                          f"WHERE emb <|{cap},{cap}|> $q) WHERE d <= $d", {"q": q.tolist(), "d": 1 - t})

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        props = {"claim": ["kind", "year"], "paper": ["year"]}
        claim_paper = None
        for label in tier.node_labels():
            df = tier.nodes(label).select("gid", *props.get(label, []))
            if label == self.VL and self.claims_loaded:  # created with their vectors (all claims on S/M; L's 6.8M papers)
                df = df.join(self.vec_ids, left_on="gid", right_on="id", how="anti")
            if label == "claim" and len(df):
                claim_paper = dict(tier.edges("has_claim").select("dst", "src").rows())
            for b in range(0, len(df), BATCH_NODES):  # slices, so an L tier never sits in RAM as Python objects
                batch = [{"id": r.pop("gid"), **r} for r in df.slice(b, BATCH_NODES).to_dicts()]
                if label == "claim":
                    for r in batch:
                        r["paper"] = RecordID("paper", claim_paper.get(r["id"], -1))
                self._q(f"INSERT INTO {label} $rows RETURN NONE", {"rows": batch}, wait=None)
        for name, (sl, dl) in tier.edge_types().items():
            df = tier.edges(name)
            has_sim = "sim" in df.columns
            df = df.select("src", "dst", *(["sim"] if has_sim else []))
            for b in range(0, len(df), BATCH_EDGES):
                batch = [{"in": RecordID(sl, r[0]), "out": RecordID(dl, r[1]), **({"sim": r[2]} if has_sim else {})}
                         for r in df.slice(b, BATCH_EDGES).rows()]
                self._q(f"INSERT RELATION INTO {name} $rows RETURN NONE", {"rows": batch}, wait=None)
        return {"nodes": sum(tier.manifest["graph"]["nodes"].values()),
                "edges": sum(v["n"] for v in tier.manifest["graph"]["edges"].values()),
                "claims_preloaded_with_vectors": self.claims_loaded}

    def build_graph_indexes(self):
        self._q("DEFINE INDEX IF NOT EXISTS sim_idx ON similar_to FIELDS sim", wait=None)

    def _to(self):
        return f"TIMEOUT {int(self.timeout_s)}s"

    def khop2(self, gid):
        g = int(gid)
        r = self._last(f"SELECT VALUE array::len(array::complement(array::distinct(array::flatten("
                       f"[->cites->paper, ->cites->paper->cites->paper])), [paper:{g}])) FROM ONLY paper:{g} {self._to()}")
        return r

    def path(self, a, b, max_hops):
        r = self._last(f"SELECT VALUE @.{{..{int(max_hops)}+shortest=paper:{int(b)}}}(<->cites<->paper) "
                       f"FROM ONLY paper:{int(a)} {self._to()}")
        # With no path, SurrealDB returns every explored path (a list of lists): count only a path ending at b.
        if not r or isinstance(r[0], list) or getattr(r[-1], "id", None) != int(b):
            return None
        return len(r)

    def expand(self, gid):
        g = int(gid)
        return self._last(f"SELECT VALUE array::len(array::distinct(array::flatten(array::union(->similar_to->claim, <-similar_to<-claim).paper->cites->paper))) "
                          f"FROM ONLY claim:{g} {self._to()}")

    def answered(self):
        a = self._last("SELECT VALUE count() FROM similar_to WHERE in.kind IN $asks AND out.kind IN $ans "
                       f"AND out.year > in.year GROUP ALL {self._to()}", {"asks": ASKS, "ans": ANSWERS})
        b = self._last("SELECT VALUE count() FROM similar_to WHERE out.kind IN $asks AND in.kind IN $ans "
                       f"AND in.year > out.year GROUP ALL {self._to()}", {"asks": ASKS, "ans": ANSWERS})
        return (a[0] if a else 0) + (b[0] if b else 0)

    def independent(self):
        r = self._last("SELECT VALUE count() FROM similar_to WHERE sim >= 0.8 AND in.kind = 'finding' "
                       "AND out.kind = 'finding' AND in.paper != out.paper "
                       "AND !(in.paper->cites->paper CONTAINS out.paper) AND !(out.paper->cites->paper CONTAINS in.paper) "
                       "AND array::len(array::intersect(in.paper->refs->work, out.paper->refs->work)) = 0 "
                       f"GROUP ALL {self._to()}")
        return r[0] if r else 0

    def pagerank(self):
        raise NotImplementedError("SurrealDB has no built-in PageRank")

    def wcc(self):
        raise NotImplementedError("SurrealDB has no built-in WCC")

    # ------------------------------------------------------------ hybrid
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        g = int(gid)
        if self.VL == "paper":  # L: nearest papers that neither cite nor are cited by the query paper
            rows = self._last(
                f"LET $x = (SELECT id, emb FROM ONLY paper:{g}); "
                f"SELECT i, d FROM (SELECT record::id(id) AS i, id AS p, vector::distance::knn() AS d FROM paper "
                f"  WHERE emb <|{pool},{max(self.ef, pool)}|> $x.emb) "
                f"WHERE d <= $dmax AND p != $x.id AND !($x.id->cites->paper CONTAINS p) "
                f"AND !(p->cites->paper CONTAINS $x.id) ORDER BY d LIMIT {k}",
                {"dmax": 1 - min_sim})
            return [r["i"] for r in rows]
        rows = self._last(
            f"LET $x = (SELECT emb, paper FROM ONLY claim:{g}); "
            f"SELECT i, d FROM (SELECT record::id(id) AS i, paper, vector::distance::knn() AS d FROM claim "
            f"  WHERE emb <|{pool},{max(self.ef, pool)}|> $x.emb) "
            f"WHERE d <= $dmax AND paper != $x.paper AND !($x.paper->cites->paper CONTAINS paper) "
            f"AND !(paper->cites->paper CONTAINS $x.paper) ORDER BY d LIMIT {k}",
            {"dmax": 1 - min_sim})
        return [r["i"] for r in rows]
