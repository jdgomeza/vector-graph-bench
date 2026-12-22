"""LanceDB 0.42 (Lance columnar files on disk), embedded, vectors only.

    uv run --group bench python bench/run.py lancedb M --mem 16g       # runs inside the bench-embedded container

Table claim(id, kind, year, paper, vector FLOAT[1024]) written from the tier's vectors in 50k-row batches.
Index: IVF_HNSW_SQ (HNSW graphs per IVF partition over int8 scalar-quantized vectors), cosine, m=16,
ef_construction=128, one partition per PARTITION_ROWS vectors; every query probes all partitions and rescores
REFINE x k candidates against the float32 vectors (refine_factor), like Qdrant int8's x2 oversampling.
Scalar indexes on id (BTREE), kind (BITMAP), year and paper (BTREE) serve prefilters and the hybrid lookups.
Range: native distance_range. Graph: none -> unsupported. Hybrid: citation links held in the client as CSR arrays
(as Qdrant alone), then one prefiltered query with paper NOT IN {own, cited, citing}.
"""
import math
import os

os.environ.setdefault("LANCE_LOG", "error")  # one deprecation warning per query otherwise
import lancedb  # noqa: E402
import numpy as np  # noqa: E402
import pyarrow as pa  # noqa: E402

from common import dir_bytes, filter_sql, scratch  # noqa: E402
from engines.qdrant import Engine as _Qdrant  # noqa: E402

EMBEDDED = True
PROFILE, CONTAINER = "embedded", "bench-embedded"
TABLE = "claim"
BATCH = 50_000
PARTITION_ROWS = 250_000
REFINE = 2


class Engine:
    range_mode = "distance_range(upper_bound=1-t), limit cap"

    def __init__(self, tier, ef=100):
        self.tier, self.ef, self.db, self.tbl = tier, ef, None, None
        self.dir = scratch("lancedb")
        self.adj = self.paper_of = None
        self.nprobes = 1

    _build_adjacency = _Qdrant._build_adjacency
    _linked = _Qdrant._linked

    def wait_ready(self):
        self.db = lancedb.connect(str(self.dir))
        if TABLE in self.db.table_names():
            self.tbl = self.db.open_table(TABLE)

    def clone(self):
        e = Engine(self.tier, self.ef); e.wait_ready()
        e.adj, e.paper_of, e.nprobes = self.adj, self.paper_of, self.nprobes
        return e

    def close(self):
        pass

    def version(self):
        return f"lancedb {lancedb.__version__} IVF_HNSW_SQ refine x{REFINE}"

    def storage_bytes(self):
        return dir_bytes(self.dir)

    def set_timeout(self, s):
        pass

    def set_ef(self, ef):
        self.ef = ef

    # ------------------------------------------------------------ vectors
    def load_vectors(self, meta, V):
        dim = V.shape[1]
        schema = pa.schema([("id", pa.int64()), ("kind", pa.string()), ("year", pa.int32()), ("paper", pa.int64()),
                            ("vector", pa.list_(pa.float32(), dim))])

        def batches():
            for b in range(0, len(V), BATCH):
                m = meta.slice(b, BATCH)
                vec = pa.FixedSizeListArray.from_arrays(pa.array(np.ascontiguousarray(V[b:b + BATCH]).ravel()), dim)
                yield pa.RecordBatch.from_arrays([pa.array(m["id"].to_numpy()), pa.array(m["kind"].to_list(), pa.string()),
                                                  pa.array(m["year"].to_numpy(), pa.int32()), pa.array(m["paper"].to_numpy()),
                                                  vec], schema=schema)
        self.tbl = self.db.create_table(TABLE, data=pa.RecordBatchReader.from_batches(schema, batches()), mode="overwrite")
        self.paper_of = dict(zip(meta["id"].to_list(), meta["paper"].to_list()))

    def build_vector_index(self, m, ef_construction):
        n = self.tbl.count_rows()
        self.nprobes = max(1, math.ceil(n / PARTITION_ROWS))
        self.tbl.create_index(metric="cosine", vector_column_name="vector", index_type="IVF_HNSW_SQ",
                              num_partitions=self.nprobes, m=m, ef_construction=ef_construction)
        self.tbl.create_scalar_index("id", index_type="BTREE")
        self.tbl.create_scalar_index("kind", index_type="BITMAP")
        self.tbl.create_scalar_index("year", index_type="BTREE")
        self.tbl.create_scalar_index("paper", index_type="BTREE")

    def _search(self, q, k, where=None):
        s = (self.tbl.search(np.asarray(q, np.float32), vector_column_name="vector").distance_type("cosine")
             .nprobes(self.nprobes).ef(max(self.ef, k * REFINE)).refine_factor(REFINE).limit(k).select(["id"]))
        if where:
            s = s.where(where, prefilter=True)
        return s

    def knn(self, q, k):
        return self._search(q, k).to_arrow()["id"].to_pylist()

    def knn_filter(self, q, k, name):
        return self._search(q, k, filter_sql(self.tier.manifest["filters"][name])).to_arrow()["id"].to_pylist()

    def range(self, q, t, cap):
        return self._search(q, cap).distance_range(upper_bound=1 - t).to_arrow()["id"].to_pylist()

    # ------------------------------------------------------------ graph
    def load_graph(self, tier):
        raise NotImplementedError("LanceDB has no graph model")

    def build_graph_indexes(self):
        pass

    def khop2(self, gid):
        raise NotImplementedError("LanceDB has no graph model")

    path = expand = khop2

    def answered(self):
        raise NotImplementedError("LanceDB has no graph model")

    independent = pagerank = wcc = answered

    # ------------------------------------------------------------ hybrid
    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        if self.adj is None:
            self._build_adjacency()
        own = self.paper_of[int(gid)]
        excl = ", ".join(str(int(p)) for p in {own, *self._linked(own)})
        q = self.tbl.search().where(f"id = {int(gid)}").select(["vector"]).limit(1).to_arrow()["vector"][0].as_py()
        return (self._search(q, k, f"paper NOT IN ({excl})").distance_range(upper_bound=1 - min_sim)
                .to_arrow()["id"].to_pylist())
