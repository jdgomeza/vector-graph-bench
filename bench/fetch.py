"""Download published tiers from the Hugging Face Hub into data/bench/, ready for run.py.

    uv run --group data python bench/fetch.py S M          # text-free claim tiers (~0.3 GB and ~2.6 GB)
    uv run --group data python bench/fetch.py Lmini        # 50k-vector slice of L, for testing the L code paths
    uv run --group data python bench/fetch.py L            # ~28 GB; the vectors arrive in parts and are joined here
    uv run --group data python bench/fetch.py --claim-text # claim text for openly licensed papers (not needed to run)

The dataset id comes from BENCH_DATASET. Downloads resume: rerun the same command after an interruption.
"""
import argparse
import json
import os
import shutil
from pathlib import Path

import pyarrow.parquet as pq
from huggingface_hub import snapshot_download

DATA = Path(__file__).resolve().parent.parent / "data" / "bench"
DATASET = os.environ.get("BENCH_DATASET", "jdgomeza/vector-graph-bench")


def join_parts(tier_dir):
    """vectors/part-*.parquet -> vectors.parquet, row group by row group, then drop the parts."""
    parts = sorted((tier_dir / "vectors").glob("part-*.parquet"))
    tmp = tier_dir / "vectors.parquet.tmp"
    writer, rows = None, 0
    for p in parts:
        pf = pq.ParquetFile(p)
        for i in range(pf.num_row_groups):
            t = pf.read_row_group(i)
            if writer is None:
                writer = pq.ParquetWriter(tmp, t.schema, compression="zstd")
            writer.write_table(t)
            rows += t.num_rows
        print(f"  joined {p.name} ({rows:,} rows)", flush=True)
    writer.close()
    expected = json.loads((tier_dir / "manifest.json").read_text())["vectors"]
    if rows != expected:
        tmp.unlink()
        raise SystemExit(f"{tier_dir.name}: joined {rows:,} vectors, manifest says {expected:,}; parts kept for a retry")
    tmp.rename(tier_dir / "vectors.parquet")
    shutil.rmtree(tier_dir / "vectors")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("tiers", nargs="*")
    ap.add_argument("--claim-text", action="store_true")
    ap.add_argument("--dataset", default=DATASET)
    a = ap.parse_args()
    if not a.tiers and not a.claim_text:
        ap.error("name at least one tier (S, M, Lmini, L) or --claim-text")
    allow = [f"{t}/*" for t in a.tiers] + (["claim_text/*", "README.md", "LICENSE.md"] if a.claim_text else [])
    # vectors already joined: do not fetch the parts again
    ignore = [f"{t}/vectors/*" for t in a.tiers if (DATA / t / "vectors.parquet").exists()]
    print(f"downloading {', '.join(allow)} from {a.dataset} into {DATA}", flush=True)
    snapshot_download(a.dataset, repo_type="dataset", local_dir=DATA, allow_patterns=allow, ignore_patterns=ignore or None)
    for t in a.tiers:
        if (DATA / t / "vectors").is_dir():
            print(f"{t}: joining vector parts", flush=True)
            join_parts(DATA / t)
        print(f"{t}: ready in {DATA / t}")


if __name__ == "__main__":
    main()
