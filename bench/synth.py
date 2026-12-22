"""Synthetic source data in the `export.py --from` format, so the harness can run without our databases.

    uv run python bench/synth.py data/source/synthetic                    # 6,000 claims on 600 papers
    uv run python bench/synth.py data/source/synthetic --claims 60000 --papers 6000

Writes claims.parquet, papers.parquet, refs.parquet and paper_work.parquet. Vectors are 1024-d, unit length,
drawn around a few dozen random centres so nearest neighbours are not all ties; citations are random. The data
only exercises the code paths: its timings say nothing about real data. Below 50,000 vectors Qdrant indexes
differently from the published runs (see build_vector_index in bench/engines/qdrant.py).
"""
import argparse
from pathlib import Path

import numpy as np
import polars as pl

KINDS = ["finding", "gap", "method", "question", "limitation"]
KIND_P = [0.45, 0.05, 0.30, 0.10, 0.10]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("--claims", type=int, default=6_000)
    ap.add_argument("--papers", type=int, default=600)
    ap.add_argument("--dim", type=int, default=1024)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    rng = np.random.default_rng(a.seed)
    a.out.mkdir(parents=True, exist_ok=True)

    papers = pl.DataFrame({"key": [f"P{i}" for i in range(a.papers)],
                           "year": rng.integers(2015, 2026, a.papers).astype(np.int32)})
    centres = rng.normal(size=(max(a.claims // 100, 1), a.dim)).astype(np.float32)
    vecs = centres[rng.integers(0, len(centres), a.claims)] + 0.6 * rng.normal(size=(a.claims, a.dim)).astype(np.float32)
    vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
    owner = rng.integers(0, a.papers, a.claims)
    claims = pl.DataFrame({
        "key": [f"C{i}" for i in range(a.claims)],
        "paper_key": [f"P{i}" for i in owner],
        "kind": rng.choice(KINDS, a.claims, p=KIND_P),
        "year": papers["year"].to_numpy()[owner],
        "vec": list(vecs),
    })
    # Each paper is one work; references point at those works and at as many again outside the set.
    n_refs = a.papers * 7
    refs = pl.DataFrame({"paper_key": [f"P{i}" for i in rng.integers(0, a.papers, n_refs)],
                         "work": [f"W{i}" for i in rng.integers(0, int(a.papers * 2.5), n_refs)]})
    paper_work = pl.DataFrame({"paper_key": [f"P{i}" for i in range(a.papers)], "work": [f"W{i}" for i in range(a.papers)]})

    for name, df in [("claims", claims), ("papers", papers), ("refs", refs), ("paper_work", paper_work)]:
        df.write_parquet(a.out / f"{name}.parquet")
    print(f"{a.claims:,} claims on {a.papers:,} papers, {n_refs:,} references -> {a.out}")


if __name__ == "__main__":
    main()
