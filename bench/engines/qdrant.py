"""Qdrant 1.20 (vectors only), gRPC client.

Vectors: one collection, cosine, HNSW m/ef_construct from the runner; payload kind (keyword), year (integer) and
paper (integer), all indexed before the HNSW build so Qdrant adds its filter-aware links. Points are uploaded
with indexing off (indexing_threshold=0); the index step turns it on and waits for status green with every
vector indexed. Filtered kNN, range (score_threshold) and the hybrid exclusion are native filters.
Graph: none -> unsupported. Hybrid: the citation lookup happens in the client (an adjacency dict built from the
tier's cites edges), then one Qdrant query by point id with must_not paper in {own, cited, citing}.
"""
import time

import httpx
import numpy as np
from qdrant_client import QdrantClient, models

from common import volume_bytes

PROFILE = "qdrant"
CONTAINER = "bench-qdrant"
COL = "claim"
REST, GRPC = 56333, 56334
UPLOAD_BATCH = 512


class Engine:
    def __init__(self, tier, ef=100):
        self.tier, self.ef, self.client, self.adj, self.paper_of = tier, ef, None, None, None
        self.client_adjacency = True
        self.range_mode = "query_points(score_threshold=t, limit=cap)"

    def _connect(self):
        return QdrantClient(host="localhost", port=REST, grpc_port=GRPC, prefer_grpc=True, timeout=600)

    def wait_ready(self, timeout=60):
        t = time.time()
        while True:
            try:
                httpx.get(f"http://localhost:{REST}/readyz", timeout=2).raise_for_status()
                self.client = self._connect(); self.client.get_collections(); return
            except Exception:
                if time.time() - t > timeout:
                    raise
                time.sleep(1)

    def clone(self):
        e = Engine(self.tier, self.ef); e.client = self._connect(); e.adj, e.paper_of = self.adj, self.paper_of
        return e

    def close(self):
        try:
            self.client.close()
        except Exception:
            pass

    def version(self):
        return f"qdrant {httpx.get(f'http://localhost:{REST}/').json()['version']}"

    def storage_bytes(self):
        return volume_bytes("docker_qdrant")

    def set_timeout(self, s):
        pass

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        self._create_collection(V.shape[1])
        for field, schema in [("kind", models.PayloadSchemaType.KEYWORD), ("year", models.PayloadSchemaType.INTEGER),
                              ("paper", models.PayloadSchemaType.INTEGER)]:
            self.client.create_payload_index(COL, field, field_schema=schema, wait=True)
        ids, kinds, years, papers = (meta[c].to_list() for c in ("id", "kind", "year", "paper"))
        payload = ({"kind": k, "year": y, "paper": p} for k, y, p in zip(kinds, years, papers))
        self.client.upload_collection(COL, vectors=V, payload=payload, ids=ids, batch_size=UPLOAD_BATCH, parallel=4,
                                      wait=True)
        if self.client_adjacency:  # alone, Qdrant keeps the citation links in the client for the hybrid query
            self.paper_of = dict(zip(ids, papers))
            self._build_adjacency()

    def _create_collection(self, dim):  # overridden by qdrant_int8.py
        self.client.create_collection(
            COL, vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE),
            optimizers_config=models.OptimizersConfigDiff(indexing_threshold=0))

    def _build_adjacency(self):
        # Both directions of cites as CSR arrays (int32): 176M edges on L fit in ~1.5 GB, a dict of sets would not.
        e = self.tier.edges("cites")
        src, dst = e["src"].to_numpy().astype(np.int32), e["dst"].to_numpy().astype(np.int32)
        n = int(max(src.max(), dst.max())) + 1
        self.adj = []
        for a, b in ((src, dst), (dst, src)):
            order = np.argsort(a, kind="stable")
            self.adj.append((np.concatenate([[0], np.cumsum(np.bincount(a, minlength=n))]), b[order]))
            del order

    def _linked(self, p):
        if p < 0:
            return []
        return [int(x) for ptr, idx in self.adj if p + 1 < len(ptr) for x in idx[ptr[p]:ptr[p + 1]]]

    def build_vector_index(self, m, ef_construction):
        n = self.client.count(COL, exact=True).count
        # Segments smaller than indexing_threshold (KB) keep a plain index, and the wait below would never end on a
        # small dataset (a few thousand vectors spread over several segments). Every published tier has >= 50k
        # vectors and ran with 10,000; smaller tiers index every segment.
        threshold = 10_000 if n >= 50_000 else 1
        self.client.update_collection(COL, hnsw_config=models.HnswConfigDiff(m=m, ef_construct=ef_construction),
                                      optimizers_config=models.OptimizersConfigDiff(indexing_threshold=threshold))
        time.sleep(1)
        while True:  # status can read green before the optimizer starts: also wait for every vector to be indexed
            info = self.client.get_collection(COL)
            if info.status == models.CollectionStatus.GREEN and (info.indexed_vectors_count or 0) >= n:
                return
            time.sleep(1)

    def set_ef(self, ef):
        self.ef = ef

    def _search_params(self):  # overridden by qdrant_int8.py
        return models.SearchParams(hnsw_ef=self.ef)

    def _search(self, q, k, flt=None, threshold=None):
        r = self.client.query_points(COL, query=q, limit=k, query_filter=flt, score_threshold=threshold,
                                     search_params=self._search_params(), with_payload=False)
        return [p.id for p in r.points]

    def knn(self, q, k):
        return self._search(np.asarray(q), k)

    def knn_filter(self, q, k, name):
        d = self.tier.manifest["filters"][name]
        must = ([models.FieldCondition(key="kind", match=models.MatchValue(value=d["kind"]))] if d.get("kind") is not None else []) + \
               ([models.FieldCondition(key="year", range=models.Range(gte=int(d["year_min"])))] if d.get("year_min") else [])
        return self._search(np.asarray(q), k, models.Filter(must=must))

    def range(self, q, t, cap):
        return self._search(np.asarray(q), cap, threshold=t)

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        raise NotImplementedError("Qdrant has no graph model")

    def build_graph_indexes(self):
        pass

    def khop2(self, gid):
        raise NotImplementedError("Qdrant has no graph model")

    path = expand = khop2

    def answered(self):
        raise NotImplementedError("Qdrant has no graph model")

    independent = pagerank = wcc = answered

    # ------------------------------------------------------------ hybrid
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        own = self.paper_of[int(gid)]
        return self.search_excluding(gid, [own, *self._linked(own)], k, min_sim)

    def search_excluding(self, gid, excl, k, min_sim):
        """Nearest claims to point `gid` (its stored vector) with sim >= min_sim whose paper is not in excl."""
        flt = models.Filter(must_not=[models.FieldCondition(key="paper", match=models.MatchAny(any=excl))])
        return self._search(int(gid), k, flt, threshold=min_sim)
