"""DuckDB with an int8 copy of the vectors: scan the small copy, rescore the best candidates in float32.

Same engine as duckdb.py. The vector table also holds v8 TINYINT[dim] = round(vec * s) clipped to +-127, with
one global scale s = 127 / (99.9th percentile of |coordinate|) taken from a 20k-vector sample. Queries rank
every row by the int8 inner product (cast to FLOAT for the arithmetic), keep OVERSAMPLE x k candidates, and
rescore those in float32: DuckDB's top-N late materialization fetches vec only for the candidates, so a scan
reads ~1 KB per vector instead of 4 KB. Graph workloads are unchanged.
"""
import numpy as np

from engines import duckdb as base

EMBEDDED, PROFILE, CONTAINER = True, base.PROFILE, base.CONTAINER
OVERSAMPLE = 4


class Engine(base.Engine):
    ef_fixed = f"int8 x{OVERSAMPLE} rescore"
    range_mode = f"int8 scan keeps {OVERSAMPLE} x cap candidates, float32 rescore, cut at t"

    def name(self):
        return "duckdb_int8"

    def version(self):
        return f"{super().version()} int8 (x{OVERSAMPLE} rescore)"

    def load_vectors(self, meta, V):
        super().load_vectors(meta, V)
        rng = np.random.default_rng(0)
        sample = np.asarray(V[np.sort(rng.choice(len(V), min(20_000, len(V)), replace=False))])
        self.scale = float(127 / np.quantile(np.abs(sample), 0.999))
        self.con.execute(f"""ALTER TABLE {self.VL}_vec ADD COLUMN v8 TINYINT[{self.dim}]""")
        self.con.execute(f"""UPDATE {self.VL}_vec SET v8 =
            list_transform(vec, lambda x: greatest(-127, least(127, round(x * {self.scale})))::TINYINT)::TINYINT[{self.dim}]""")

    def _q8(self, q):
        return {"q8": np.clip(np.round(np.asarray(q, np.float32) * self.scale), -127, 127).astype(np.float32).tolist(),
                "q": np.asarray(q, np.float32).tolist()}

    def _two_stage(self, where, n_cand, k, cut=None):
        d = self.dim
        return (f"SELECT id FROM (SELECT id, array_inner_product(vec, $q::FLOAT[{d}]) s FROM ("
                f"  SELECT id, vec FROM {self.VL}_vec {where} "
                f"  ORDER BY array_inner_product(v8::FLOAT[{d}], $q8::FLOAT[{d}]) DESC LIMIT {int(n_cand)})) "
                f"{'' if cut is None else f'WHERE s >= {float(cut)} '}ORDER BY s DESC LIMIT {int(k)}")

    def knn(self, q, k):
        return [r[0] for r in self.con.execute(self._two_stage("", OVERSAMPLE * k, k), self._q8(q)).fetchall()]

    def knn_filter(self, q, k, name):
        w = "WHERE " + base.filter_sql(self.tier.manifest["filters"][name])
        return [r[0] for r in self.con.execute(self._two_stage(w, OVERSAMPLE * k, k), self._q8(q)).fetchall()]

    def range(self, q, t, cap):
        return [r[0] for r in self.con.execute(self._two_stage("", OVERSAMPLE * cap, cap, cut=t), self._q8(q)).fetchall()]

    def hybrid(self, gid, k=10, min_sim=0.65, pool=200):
        q = self.con.execute(f"SELECT vec FROM {self.VL}_vec WHERE id = $id", {"id": int(gid)}).fetchone()[0]
        where = (f"WHERE paper NOT IN (SELECT b FROM cites_u WHERE a = (SELECT paper FROM {self.VL}_vec WHERE id = {int(gid)})) "
                 f"AND paper <> (SELECT paper FROM {self.VL}_vec WHERE id = {int(gid)})")
        return [r[0] for r in self._q(self._two_stage(where, OVERSAMPLE * k, k, cut=min_sim), self._q8(q))]
