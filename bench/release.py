"""Make a publishable copy of tiers: text columns dropped, entities given opaque keys, big vector files split.

    uv run python bench/release.py OUT S M Lmini L               # from data/bench/
    uv run python bench/release.py OUT M --src other/data/bench --shard-gb 2

No engine reads the dropped columns (the adapters load gids, `kind`, `year`, vectors and edge endpoints), so a
tier rebuilt from the release gives the same results. What is dropped (see wiki/16-Data-Licences.md):
  nodes/claim.parquet     text            LLM-written claims, adapted from third-party abstracts
  nodes/paper.parquet     title, topics   titles; our own topic labels
  nodes/entity.parquet    key -> E<gid>   LLM-extracted entity names
  edges/mentions.parquet  dst_key -> E<dst>

A vectors.parquet larger than --shard-gb is written as vectors/part-NNNNN.parquet, whole row groups in order;
bench/fetch.py joins the parts back. Local caches (vectors.f32.npy, age/, hidden files) are left out. Ends with
every string column per file, to review before uploading.
"""
import argparse
import shutil
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

DROP = {"nodes/claim.parquet": {"text"}, "nodes/paper.parquet": {"title", "topics"}}
OPAQUE = {"nodes/entity.parquet": ("key", "gid"), "edges/mentions.parquet": ("dst_key", "dst")}


def files(tier_dir):
    for f in sorted(tier_dir.rglob("*")):
        rel = f.relative_to(tier_dir)
        if f.is_file() and f.suffix in (".parquet", ".json") and not any(p.startswith(".") or p == "age" for p in rel.parts):
            yield rel


def rewrite(src, dst, drop=(), opaque=None):
    """Row group by row group: memory stays at one row group."""
    pf = pq.ParquetFile(src)
    writer = None
    for i in range(pf.num_row_groups):
        t = pf.read_row_group(i)
        t = t.drop_columns([c for c in drop if c in t.column_names])
        if opaque:
            col, from_col = opaque
            keys = pc.binary_join_element_wise("E", pc.cast(t[from_col], pa.string()), "")
            t = t.set_column(t.column_names.index(col), col, keys.cast(t.schema.field(col).type))
        if writer is None:
            writer = pq.ParquetWriter(dst, t.schema, compression="zstd")
        writer.write_table(t)
    if writer is None:  # no row groups: keep the schema
        pq.write_table(pf.schema_arrow.empty_table(), dst, compression="zstd")
    else:
        writer.close()


def shard(src, out_dir, shard_bytes):
    pf = pq.ParquetFile(src)
    out_dir.mkdir(parents=True, exist_ok=True)
    part, size, writer = 0, 0, None
    for i in range(pf.num_row_groups):
        if writer is None:
            writer = pq.ParquetWriter(out_dir / f"part-{part:05d}.parquet", pf.schema_arrow, compression="zstd")
        writer.write_table(pf.read_row_group(i))
        size += pf.metadata.row_group(i).total_byte_size
        if size >= shard_bytes:
            writer.close()
            part, size, writer = part + 1, 0, None
    if writer:
        writer.close()
        part += 1
    return part


def string_columns(path):
    schema = pq.read_schema(path)
    return [f.name for f in schema if pa.types.is_string(f.type) or pa.types.is_large_string(f.type)]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("tiers", nargs="+")
    ap.add_argument("--src", type=Path, default=Path(__file__).resolve().parent.parent / "data" / "bench")
    ap.add_argument("--shard-gb", type=float, default=1.0)
    a = ap.parse_args()
    shard_bytes = int(a.shard_gb * 1e9)
    for tier in a.tiers:
        src_dir, out_dir = a.src / tier, a.out / tier
        if not (src_dir / "manifest.json").exists():
            raise SystemExit(f"no tier at {src_dir}")
        for rel in files(src_dir):
            src, dst = src_dir / rel, out_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            key = rel.as_posix()
            if key == "vectors.parquet" and src.stat().st_size > shard_bytes:
                n = shard(src, out_dir / "vectors", shard_bytes)
                print(f"{tier}/{key}: {n} parts")
            elif key in DROP or key in OPAQUE:
                rewrite(src, dst, DROP.get(key, ()), OPAQUE.get(key))
                print(f"{tier}/{key}: rewritten")
            else:
                shutil.copy2(src, dst)
    print("\nstring columns left (check that none holds text you cannot publish):")
    for tier in a.tiers:
        for f in sorted((a.out / tier).rglob("*.parquet")):
            if f.parent.name == "vectors" and f.name != "part-00000.parquet":
                continue
            cols = string_columns(f)
            if cols:
                print(f"  {f.relative_to(a.out)}: {', '.join(cols)}")


if __name__ == "__main__":
    main()
