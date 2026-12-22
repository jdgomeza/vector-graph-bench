"""Two servers: Qdrant for vectors, a graph engine (FalkorDB or Postgres/AGE) for the graph.

    uv run --group bench python bench/run.py qdrant+falkordb S

Vector suite -> Qdrant; graph suite -> the graph engine, which loads claims without vectors; hybrid -> two round
trips per query: the graph engine returns the claim's own paper and its cited/citing papers, then Qdrant searches
from the claim's stored vector with must_not paper in that set. The runner samples both containers together, so
peak memory is the peak of their sum; storage is the sum of both volumes.
"""
import time


class Engine:
    def __init__(self, tier, vec_mod, graph_mod):
        self.tier = tier
        self.v, self.g = vec_mod.Engine(tier), graph_mod.Engine(tier)
        self.v.client_adjacency = False
        self.range_mode = getattr(self.v, "range_mode", "native")
        self.hybrid_mode = "graph lookup (own + cited/citing papers) then Qdrant query with must_not"
        self.split = {"graph": [], "vector": []}  # per-query time in each server, reported with the hybrid step
        for hook in ("warm_graph", "after_timeout", "is_crash", "recover_crash"):  # graph-engine hooks (Postgres/AGE), see run.graph_suite
            if hasattr(self.g, hook):
                setattr(self, hook, getattr(self.g, hook))

    def wait_ready(self):
        self.v.wait_ready(); self.g.wait_ready()

    def version(self):
        return f"{self.v.version()} + {self.g.version()}"

    def clone(self):  # only the vector side runs concurrently
        c = Engine.__new__(Engine); c.tier, c.v, c.g = self.tier, self.v.clone(), self.g
        return c

    def close(self):
        self.v.close()
        if hasattr(self, "range_mode"):  # the original, not a clone, owns the graph connection
            self.g.close()

    def storage_bytes(self):
        return sum(x or 0 for x in (self.v.storage_bytes(), self.g.storage_bytes()))

    def set_timeout(self, s):
        self.g.set_timeout(s)

    # vectors
    def load_vectors(self, meta, V): self.v.load_vectors(meta, V)
    def build_vector_index(self, **kw): self.v.build_vector_index(**kw)
    def set_ef(self, ef): self.v.set_ef(ef)
    def knn(self, q, k): return self.v.knn(q, k)
    def knn_filter(self, q, k, name): return self.v.knn_filter(q, k, name)
    def range(self, q, t, cap): return self.v.range(q, t, cap)

    # graph
    def load_graph(self, tier): return self.g.load_graph(tier)
    def build_graph_indexes(self): self.g.build_graph_indexes()
    def khop2(self, gid): return self.g.khop2(gid)
    def path(self, a, b, h): return self.g.path(a, b, h)
    def expand(self, gid): return self.g.expand(gid)
    def answered(self): return self.g.answered()
    def independent(self): return self.g.independent()
    def pagerank(self): return self.g.pagerank()
    def wcc(self): return self.g.wcc()

    # hybrid: two servers, two round trips
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        t0 = time.perf_counter(); excl = self.g.citation_neighbourhood(gid)
        t1 = time.perf_counter(); out = self.v.search_excluding(gid, excl, k, min_sim)
        self.split["graph"].append(t1 - t0); self.split["vector"].append(time.perf_counter() - t1)
        return out
