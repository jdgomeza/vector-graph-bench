"""Shared harness pieces: datasets, scoring, timing, container stats, result lines.

Every adapter run writes one JSON line per measured step to data/bench/results.jsonl, or to the file in
BENCH_RESULTS (relative to the repository root), which keeps smoke runs out of the published results:
  {engine, version, tier, workload, step, seconds, ..., mem_limit, peak_mem_bytes, host}
"""
import json
import os
import platform
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "bench"
RESULTS = ROOT / os.environ.get("BENCH_RESULTS", "data/bench/results.jsonl")
TIE_EPS = 1e-4


@dataclass
class Tier:
    name: str
    dir: Path = field(init=False)

    def __post_init__(self):
        self.dir = DATA / self.name
        self.manifest = json.loads((self.dir / "manifest.json").read_text())

    @property
    def vector_label(self):
        """Node label that carries the vectors: claims on S/M, papers on L."""
        return self.manifest.get("vector_label", "claim")

    @property
    def wcc_on(self):
        """(label, edge type) of the WCC workload: similar_to over claims on S/M, cites over papers on L."""
        return tuple(self.manifest.get("wcc_on", ("claim", "similar_to")))

    def vectors(self, with_vec=True):
        """Metadata frame plus a read-only memory map of the vectors (float32, row = id order of the frame).
        The map is cached once as vectors.f32.npy, streamed row group by row group: an L tier's 28 GB of vectors
        never sit in RAM, the OS pages them in as engines read them."""
        import pyarrow.parquet as pq
        src = self.dir / "vectors.parquet"
        meta = pl.read_parquet(src, columns=[c for c in pq.read_schema(src).names if c != "vec"])
        if not with_vec:
            return meta, None
        npy = self.dir / "vectors.f32.npy"
        if not npy.exists():
            f = pq.ParquetFile(src)
            tmp = npy.with_suffix(".tmp.npy")
            out = np.lib.format.open_memmap(tmp, mode="w+", dtype=np.float32, shape=(f.metadata.num_rows, self.manifest["dim"]))
            at = 0
            for rg in range(f.num_row_groups):
                col = f.read_row_group(rg, columns=["vec"]).column(0).combine_chunks()
                block = np.asarray(col.flatten(), np.float32).reshape(-1, self.manifest["dim"])
                out[at:at + len(block)] = block; at += len(block)
            out.flush(); del out
            tmp.rename(npy)
        return meta, np.load(npy, mmap_mode="r")

    def queries(self):
        return pl.read_parquet(self.dir / "queries.parquet")["id"].to_numpy()

    def gt_knn(self):
        g = pl.read_parquet(self.dir / "gt_knn.parquet").sort("qid")
        return g["ids"].to_numpy(), g["sims"].to_numpy()

    def gt_filter(self, name):
        g = pl.read_parquet(self.dir / "gt_filter.parquet").filter(pl.col("filter") == name).sort("qid")
        return g["ids"].to_numpy(), g["sims"].to_numpy()

    def gt_range(self, t):
        return pl.read_parquet(self.dir / "gt_range.parquet").filter(pl.col("t") == t).sort("qid")

    def nodes(self, label):
        return pl.read_parquet(self.dir / "nodes" / f"{label}.parquet")

    def edges(self, name):
        return pl.read_parquet(self.dir / "edges" / f"{name}.parquet")

    def node_labels(self):
        return [p.stem for p in sorted((self.dir / "nodes").glob("*.parquet"))]

    def edge_types(self):
        return {k: (v["from"], v["to"]) for k, v in self.manifest["graph"]["edges"].items()}

    def seeds(self, kind):
        return pl.read_parquet(self.dir / "seeds.parquet").filter(pl.col("kind") == kind)


def filter_sql(d, kind="kind", year="year", quote="'"):
    """A tier filter ({kind, year_min}) as a boolean expression; column names and quoting per engine."""
    parts = ([f"{kind} = {quote}{d['kind']}{quote}"] if d.get("kind") is not None else []) + \
            ([f"{year} >= {int(d['year_min'])}"] if d.get("year_min") else [])
    return " AND ".join(parts)


def recall_at_k(V, qvecs, returned, gt_sims, k):
    """Tie-tolerant recall: a returned id is a hit when its true cosine to the query is at least the
    k-th exact cosine (minus TIE_EPS). Duplicate claim texts share a vector, so id matching alone
    would punish engines for picking a different but equally near duplicate."""
    hits = 0
    for q, ids, gs in zip(qvecs, returned, gt_sims):
        ids = [i for i in ids[:k] if i is not None and i >= 0]
        if not ids:
            continue
        true = V[np.asarray(ids)] @ q
        hits += min(k, int((true >= gs[k - 1] - TIE_EPS).sum()))
    return hits / (k * len(qvecs))


def range_scores(returned, gt):
    """Precision/recall of threshold search against the exact id sets."""
    tp = fp = fn = 0
    for ids, exact in zip(returned, gt["ids"].to_list()):
        a, b = set(ids), set(exact or [])
        tp += len(a & b); fp += len(a - b); fn += len(b - a)
    return {"precision": tp / max(1, tp + fp), "recall": tp / max(1, tp + fn)}


def latency_stats(lat_s):
    a = np.asarray(lat_s) * 1000
    return {"p50_ms": round(float(np.percentile(a, 50)), 3), "p95_ms": round(float(np.percentile(a, 95)), 3),
            "p99_ms": round(float(np.percentile(a, 99)), 3), "mean_ms": round(float(a.mean()), 3)}


def timed(fn, *a, **kw):
    t = time.perf_counter()
    out = fn(*a, **kw)
    return out, time.perf_counter() - t


def run_queries(fn, items, warmup=50):
    """Sequential latency: returns results and per-query seconds (after warmup on the first items)."""
    for it in items[:warmup]:
        fn(it)
    res, lat = [], []
    for it in items:
        t = time.perf_counter()
        res.append(fn(it))
        lat.append(time.perf_counter() - t)
    return res, lat


def run_concurrent(fn, items, threads=8, seconds=None):
    """Throughput with a thread pool (clients hold their own connections inside fn if needed)."""
    from concurrent.futures import ThreadPoolExecutor
    t = time.perf_counter()
    with ThreadPoolExecutor(threads) as ex:
        list(ex.map(fn, items))
    dt = time.perf_counter() - t
    return {"threads": threads, "qps": round(len(items) / dt, 1)}


class ContainerStats:
    """Samples `docker stats` for one or more containers in the background. `peak` is the peak of their summed
    memory (one sample covers all containers), `peaks` the per-container peaks, `limit` the summed limits."""

    def __init__(self, containers, every=1.0):
        self.containers = [containers] if isinstance(containers, str) else list(containers)
        self.every, self.peak, self.peaks, self.limit, self._stop = every, 0, {}, None, threading.Event()

    def _parse(self, s):
        units = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40, "kB": 1e3, "MB": 1e6, "GB": 1e9}
        s = s.strip()
        for u in sorted(units, key=len, reverse=True):
            if s.endswith(u):
                return int(float(s[: -len(u)]) * units[u])
        return int(float(s))

    def _loop(self):
        while not self._stop.is_set():
            try:
                out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}", *self.containers],
                                     capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
                total, limit = 0, 0
                for line in out:
                    name, mem = line.split("|")
                    used, lim = (self._parse(x) for x in mem.split(" / "))
                    self.peaks[name] = max(self.peaks.get(name, 0), used)
                    total += used; limit += lim
                if len(out) == len(self.containers):
                    self.peak, self.limit = max(self.peak, total), limit
            except Exception:
                pass
            self._stop.wait(self.every)

    def __enter__(self):
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._t.join()


def volume_bytes(volume):
    """Size of a named Docker volume, read by a throwaway container (engine images may have no `du`).
    Never creates the volume: `docker run -v name:...` would, and compose then refuses to remove it."""
    if subprocess.run(["docker", "volume", "inspect", volume], capture_output=True).returncode != 0:
        return None
    out = subprocess.run(["docker", "run", "--rm", "-v", f"{volume}:/v:ro", "--entrypoint", "du",
                          "ghcr.io/astral-sh/uv:python3.13-trixie-slim", "-sb", "/v"],
                         capture_output=True, text=True).stdout
    return int(out.split()[0]) if out.strip() else None


def record(**row):
    row.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
    row.setdefault("host", os.environ.get("BENCH_HOST", f"{platform.system().lower()} {platform.machine()}"))  # no hostname: it can identify a person
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    with RESULTS.open("a") as f:
        f.write(json.dumps(row) + "\n")
    print(json.dumps(row), flush=True)


class Timeout(Exception):
    """An adapter raises this when the engine cancels a query at the configured timeout."""


# ------------------------------------------------------------ embedded engines (run inside bench-embedded)
def scratch(name):
    """Engine data directory: the container's embedded-data volume (/scratch), or BENCH_SCRATCH elsewhere."""
    p = Path(os.environ.get("BENCH_SCRATCH", "/scratch")) / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def mem_budget(fraction):
    """A fraction of the container cap (BENCH_MEM, e.g. '16g') in bytes, for an engine's buffer pool."""
    s = os.environ.get("BENCH_MEM", "12g").lower()
    n = float(s[:-1]) * {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30}[s[-1]] if s[-1] in "kmg" else float(s)
    return int(n * fraction)


def bench_cpus():
    return int(float(os.environ.get("BENCH_CPUS", "8")))


def dir_bytes(path):
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


class Deadline:
    """Run fn under a wall-clock limit: interrupt() is called from a timer thread when it expires, and the
    engine's interrupted-query exception becomes Timeout. For embedded engines that have no statement timeout."""

    def __init__(self, seconds, interrupt, interrupted_exc):
        self.seconds, self.interrupt, self.exc = seconds, interrupt, interrupted_exc

    def run(self, fn, *a, **kw):
        if not self.seconds:
            return fn(*a, **kw)
        fired = threading.Event()

        def fire():
            fired.set(); self.interrupt()
        t = threading.Timer(self.seconds, fire); t.start()
        try:
            return fn(*a, **kw)
        except self.exc:
            if fired.is_set():
                raise Timeout()
            raise
        finally:
            t.cancel()
