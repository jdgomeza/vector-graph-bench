"""Qdrant with int8 scalar quantization: same engine as qdrant.py, smaller memory footprint.

    uv run --group bench python bench/run.py qdrant_int8+falkordb L

Collection: original float32 vectors memory=cold (memory-mapped, read from disk on demand), int8 scalar copies
memory=pinned (always in RAM, quantile 0.99). Searches walk HNSW on the int8 copies, take OVERSAMPLING x limit
candidates and rescore them with the originals. Everything else (payload indexes, filters, range, hybrid) is
inherited from qdrant.py.
"""
from qdrant_client import models

from engines import qdrant

PROFILE, CONTAINER, COL = qdrant.PROFILE, qdrant.CONTAINER, qdrant.COL
OVERSAMPLING = 2.0


class Engine(qdrant.Engine):
    def clone(self):
        e = Engine(self.tier, self.ef); e.client = self._connect(); e.adj, e.paper_of = self.adj, self.paper_of
        e.client_adjacency = self.client_adjacency
        return e

    def version(self):
        return f"{super().version()} int8 (originals cold, rescore x{OVERSAMPLING:g})"

    def _create_collection(self, dim):
        self.client.create_collection(
            COL, vectors_config=models.VectorParams(size=dim, distance=models.Distance.COSINE, memory=models.Memory.COLD),
            quantization_config=models.ScalarQuantization(scalar=models.ScalarQuantizationConfig(
                type=models.ScalarType.INT8, quantile=0.99, memory=models.Memory.PINNED)),
            optimizers_config=models.OptimizersConfigDiff(indexing_threshold=0))

    def _search_params(self):
        return models.SearchParams(hnsw_ef=self.ef, quantization=models.QuantizationSearchParams(
            ignore=False, rescore=True, oversampling=OVERSAMPLING))
