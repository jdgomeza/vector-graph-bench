#!/usr/bin/env python3
"""Run one engine on one tier: fresh container, load, index, query, score; one JSON line per step.

    uv run --group bench python bench/run.py postgres S                 # vector + graph + hybrid
    uv run --group bench python bench/run.py falkordb M --only vector --mem 16g
    uv run --group bench python bench/run.py postgres S --keep          # leave the container up afterwards

Fixed parameters for every engine (where the engine exposes them): HNSW M=16, ef_construction=128,
cosine; query ef swept over EFS; k=10 (and k=100 at the largest ef); 8 client threads for throughput;
range search = threshold 0.80 with at most RANGE_CAP results; graph queries time out after TIMEOUT_S.
Results append to data/bench/results.jsonl.
"""
import argparse
import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import polars as pl

sys.path.insert(0, str(Path(__file__).parent))
from common import (RESULTS, ROOT, ContainerStats, Tier, Timeout, latency_stats, range_scores, recall_at_k,  # noqa: E402
                    record, run_concurrent, run_queries)

COMPOSE = Path(__file__).parent / "docker" / "compose.yml"
EFS = (40, 100, 200)
INDEX = {"m": 16, "ef_construction": 128}
RANGE_T, RANGE_CAP = 0.80, 2048
THREADS = 8
TIMEOUT_S = 30
GLOBAL_TIMEOUT_S = 600


def compose(profiles, *args, mem="12g", cpus="8"):
    profiles = [profiles] if isinstance(profiles, str) else profiles
    env = {**os.environ, "MEM": mem, "CPUS": cpus}
    subprocess.run(["docker", "compose", "-f", str(COMPOSE), *[x for p in profiles for x in ("--profile", p)], *args],
                   check=True, env=env, stdout=subprocess.DEVNULL)
    if args[:1] == ("down",):  # also a volume that compose did not create (it skips those): every run starts empty
        for p in profiles:
            subprocess.run(["docker", "volume", "rm", "-f", f"docker_{p}"], capture_output=True)


def load_suite(eng, tier, base):
    """Load and index the vectors without querying them: lets graph and hybrid be rerun on their own (--only load,graph,hybrid)."""
    vector_suite(eng, tier, base, queries=False)


def vector_suite(eng, tier, base, queries=True):
    meta, V = tier.vectors()
    if tier.vector_label == "paper":  # L: the vectors are the papers
        meta = meta.select("id", "kind", "year", pl.col("id").alias("paper"))
    else:
        paper_gid = meta.join(tier.nodes("paper").select(pl.col("key").alias("paper_key"), pl.col("gid").alias("paper")),
                              on="paper_key", how="left")
        meta = paper_gid.select("id", "kind", "year", pl.col("paper").fill_null(-1))
    t = time.perf_counter(); eng.load_vectors(meta, V); record(**base, step="vector_load", seconds=round(time.perf_counter() - t, 2), n=len(V))
    t = time.perf_counter(); eng.build_vector_index(**INDEX); record(**base, step="vector_index", seconds=round(time.perf_counter() - t, 2), **INDEX,
                                                                     **({"ef_runtime_fixed": eng.ef_fixed} if getattr(eng, "ef_fixed", None) else {}))
    if not queries:
        return

    qids = tier.queries(); Q = V[qids]
    gt_ids, gt_sims = tier.gt_knn()
    efs = [eng.ef_fixed] if getattr(eng, "ef_fixed", None) else EFS  # some engines fix ef when the index is built
    for ef in efs:
        eng.set_ef(ef)
        res, lat = run_queries(lambda q: eng.knn(q, 10), list(Q))
        record(**base, step="knn", k=10, ef=ef, recall=round(recall_at_k(V, Q, res, gt_sims, 10), 4), **latency_stats(lat),
               qps_1=round(len(Q) / sum(lat), 1))
    eng.set_ef(max(efs))
    res, lat = run_queries(lambda q: eng.knn(q, 100), list(Q))
    record(**base, step="knn", k=100, ef=max(efs), recall=round(recall_at_k(V, Q, res, gt_sims, 100), 4), **latency_stats(lat))

    eng.set_ef(100)
    local = {}

    def worker(q):
        import threading
        tid = threading.get_ident()
        if tid not in local:  # one connection per client thread, opened once
            local[tid] = eng.clone()
        return local[tid].knn(q, 10)
    conc = run_concurrent(worker, list(Q) * 3, threads=THREADS)
    for h in local.values():
        h.close()
    record(**base, step="knn_concurrent", k=10, ef=100, **conc)

    for name in tier.manifest["filters"]:
        f_ids, f_sims = tier.gt_filter(name)
        try:
            res, lat = run_queries(lambda q: eng.knn_filter(q, 10, name), list(Q))
            record(**base, step="knn_filter", filter=name, k=10, ef=100,
                   selectivity=tier.manifest["filters"][name]["selectivity"],
                   recall=round(recall_at_k(V, Q, res, f_sims, 10), 4), **latency_stats(lat))
        except NotImplementedError as e:
            record(**base, step="knn_filter", filter=name, unsupported=str(e) or True)

    gt = tier.gt_range(RANGE_T)
    try:
        res, lat = run_queries(lambda q: eng.range(q, RANGE_T, RANGE_CAP), list(Q))
        record(**base, step="range", t=RANGE_T, cap=RANGE_CAP, **range_scores(res, gt), **latency_stats(lat),
               mode=getattr(eng, "range_mode", "native"))
    except NotImplementedError as e:
        record(**base, step="range", unsupported=str(e) or True)
    record(**base, step="vector_storage", bytes=eng.storage_bytes())


def timed_each(fn, items, recover=None):
    """recover() runs untimed after a timeout (Postgres/AGE: a cancelled query can leave a broken graph cache)."""
    out, lat, timeouts = [], [], 0
    for it in items:
        t = time.perf_counter()
        try:
            out.append(fn(it))
        except Timeout:
            out.append("timeout"); timeouts += 1
            lat.append(time.perf_counter() - t)
            if recover:
                recover()
            continue
        lat.append(time.perf_counter() - t)
    return out, lat, timeouts


def graph_suite(eng, tier, base):
    gt = json.loads((tier.dir / "gt_graph.json").read_text())
    try:
        t = time.perf_counter(); counts = eng.load_graph(tier)
    except NotImplementedError as e:  # vector-only engines
        record(**base, step="graph_load", unsupported=str(e) or True); return
    record(**base, step="graph_load", seconds=round(time.perf_counter() - t, 2), **(counts or {}))
    t = time.perf_counter(); eng.build_graph_indexes(); record(**base, step="graph_index", seconds=round(time.perf_counter() - t, 2))
    eng.set_timeout(TIMEOUT_S)
    if getattr(eng, "warm_graph", None):  # AGE builds an in-memory copy of the graph per connection, untimed here
        t = time.perf_counter(); eng.warm_graph(); record(**base, step="graph_warm", seconds=round(time.perf_counter() - t, 2))

    def per_item(step, fn, items, expected):
        try:
            out, lat, to = timed_each(fn, items, getattr(eng, "after_timeout", None))
        except NotImplementedError as e:
            record(**base, step=step, unsupported=str(e) or True); return
        except Exception as e:  # the server died mid-step (Postgres/AGE on L: out of memory); record it and go on
            if not getattr(eng, "is_crash", lambda _: False)(e):
                raise
            record(**base, step=step, crashed=str(e).splitlines()[0][:200])
            eng.recover_crash(); return
        ok = sum(o == e for o, e in zip(out, expected))
        record(**base, step=step, n=len(items), correct=round(ok / len(items), 4), timeouts=to, **latency_stats(lat))

    per_item("khop2", eng.khop2, gt["khop2"]["seeds"], gt["khop2"]["counts"])
    per_item("path", lambda ab: eng.path(ab[0], ab[1], gt["path"]["max_hops"]), gt["path"]["pairs"], gt["path"]["lengths"])
    if "expand" in gt:  # claim workloads exist only on tiers with claims (S, M)
        per_item("expand", eng.expand, gt["expand"]["claims"], gt["expand"]["counts"])

    eng.set_timeout(GLOBAL_TIMEOUT_S)
    for step, fn, check in [
        ("answered", eng.answered, lambda r: r == gt["answered"]),
        ("independent", eng.independent, lambda r: r == gt["independent"]),
        ("pagerank", eng.pagerank, lambda r: round(len(set(r[:100]) & set(gt["pagerank"]["top100"])) / 100, 3)),
        ("wcc", eng.wcc, lambda r: r == gt["wcc"]["components"]),
    ]:
        if step not in gt:
            continue
        t = time.perf_counter()
        try:
            r = fn()
            dt = time.perf_counter() - t
            c = check(r)
            record(**base, step=step, seconds=round(dt, 3),
                   **({"top100_overlap": c} if step == "pagerank" else {"correct": bool(c), "result": r if not isinstance(r, list) else None}))
        except NotImplementedError as e:
            record(**base, step=step, unsupported=str(e) or True)
        except Timeout:
            record(**base, step=step, timeout_s=GLOBAL_TIMEOUT_S)
        except RuntimeError as e:  # the engine gave up on the query (LadybugDB on M: buffer pool full); record it and go on
            record(**base, step=step, failed=str(e).splitlines()[0][:200])
    record(**base, step="graph_storage", bytes=eng.storage_bytes())


def hybrid_suite(eng, tier, base):
    gt = pl.read_parquet(tier.dir / "gt_hybrid.parquet")
    eng.set_ef(100)
    try:
        out, lat, to = timed_each(lambda c: eng.hybrid(c, k=10, min_sim=0.65, pool=200), gt["id"].to_list())
    except NotImplementedError as e:
        record(**base, step="hybrid", unsupported=str(e) or True); return
    tp = sum(len(set(o) & set(g)) for o, g in zip(out, gt["ids"].to_list()) if o != "timeout")
    n = sum(len(g) for g in gt["ids"].to_list())
    split = getattr(eng, "split", None)  # two servers: time spent in each round trip
    record(**base, step="hybrid", n=len(out), recall=round(tp / max(1, n), 4), timeouts=to, **latency_stats(lat),
           **({"mode": eng.hybrid_mode} if getattr(eng, "hybrid_mode", None) else {}),
           **({f"{k}_p50_ms": round(float(np.median(v)) * 1000, 3) for k, v in split.items() if v} if split else {}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("engine"); ap.add_argument("tier")
    ap.add_argument("--only", default="vector,graph,hybrid")
    ap.add_argument("--mem", default="12g"); ap.add_argument("--cpus", default="8")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)  # set by run_embedded, in the container
    a = ap.parse_args()
    # "qdrant+falkordb": two servers, vectors in the first, graph in the second (engines/combo.py).
    mods = [importlib.import_module(f"engines.{n}") for n in a.engine.split("+")]
    if any(getattr(m, "EMBEDDED", False) for m in mods):
        return run_embedded(a, mods) if not a.inside else run_suites(a, mods)
    tier = Tier(a.tier)
    profile = [m.PROFILE for m in mods]
    compose(profile, "down", "-v", mem=a.mem, cpus=a.cpus)
    compose(profile, "up", "-d", mem=a.mem, cpus=a.cpus)
    eng = mods[0].Engine(tier) if len(mods) == 1 else importlib.import_module("engines.combo").Engine(tier, *mods)
    eng.wait_ready()
    base = {"engine": a.engine, "version": eng.version(), "tier": a.tier, "mem_limit": a.mem, "cpus": a.cpus}
    with ContainerStats([m.CONTAINER for m in mods]) as stats:
        try:
            for suite in a.only.split(","):
                {"load": load_suite, "vector": vector_suite, "graph": graph_suite, "hybrid": hybrid_suite}[suite](eng, tier, {**base, "workload": suite})
        finally:
            record(**base, workload="all", step="peak_memory", peak_bytes=stats.peak, limit_bytes=stats.limit,
                   **({"peak_by_container": stats.peaks} if len(mods) > 1 else {}))
            eng.close()
            if not a.keep:
                compose(profile, "down", "-v", mem=a.mem, cpus=a.cpus)


EMBEDDED_CONTAINER = "bench-embedded"
UV = ["uv", "run", "--frozen", "--no-default-groups", "--group", "bench"]


def run_suites(a, mods):
    """In the container: the embedded engine runs in this process, so the whole runner lives under the cap."""
    tier = Tier(a.tier)
    eng = mods[0].Engine(tier)
    eng.wait_ready()
    base = {"engine": a.engine, "version": eng.version(), "tier": a.tier, "mem_limit": a.mem, "cpus": a.cpus}
    with CgroupAnon() as anon:
        try:
            for suite in a.only.split(","):
                {"load": load_suite, "vector": vector_suite, "graph": graph_suite, "hybrid": hybrid_suite}[suite](eng, tier, {**base, "workload": suite})
        finally:
            eng.close()
    record(**base, workload="all", step="peak_anon", peak_anon_bytes=anon.peak)


class CgroupAnon:
    """Peak anonymous memory of the container (cgroup v2 memory.stat 'anon'): the engine's and runner's own
    allocations, without the page cache that docker stats also counts (files read, written or memory-mapped)."""

    def __init__(self, every=0.5):
        import threading
        self.every, self.peak, self._stop = every, 0, threading.Event()

    def _loop(self):
        while not self._stop.is_set():
            try:
                for line in open("/sys/fs/cgroup/memory.stat"):
                    if line.startswith("anon "):
                        self.peak = max(self.peak, int(line.split()[1])); break
            except OSError:
                return
            self._stop.wait(self.every)

    def __enter__(self):
        import threading
        self._t = threading.Thread(target=self._loop, daemon=True); self._t.start()
        return self

    def __exit__(self, *exc):
        self._stop.set(); self._t.join()


def run_embedded(a, mods):
    """On the host: start the capped container, install the bench group into its venv volume (untimed), run this
    script inside it with --inside, and sample the container's memory from here. Peak memory therefore includes
    the runner itself (ground truth, the memory-mapped query vectors), which server engines don't pay for."""
    def down():
        compose("embedded", "down", mem=a.mem, cpus=a.cpus)  # no -v: keep the venv and uv cache volumes
        subprocess.run(["docker", "volume", "rm", "-f", "docker_embedded-data"], capture_output=True)
    down()
    compose("embedded", "up", "-d", mem=a.mem, cpus=a.cpus)
    subprocess.run(["docker", "exec", EMBEDDED_CONTAINER, "uv", "sync", "--frozen", "--no-default-groups", "--group", "bench",
                    "--no-install-project"], check=True, stdout=subprocess.DEVNULL)
    if not RESULTS.is_relative_to(ROOT):  # the container sees only the repository, mounted at /work
        sys.exit(f"BENCH_RESULTS must be inside the repository for embedded engines: {RESULTS}")
    inner = ["docker", "exec", "-e", f"BENCH_MEM={a.mem}", "-e", f"BENCH_CPUS={a.cpus}",
             "-e", f"BENCH_RESULTS={RESULTS.relative_to(ROOT)}", EMBEDDED_CONTAINER, *UV,
             "python", "bench/run.py", a.engine, a.tier, "--inside", "--only", a.only, "--mem", a.mem, "--cpus", a.cpus]
    with ContainerStats([EMBEDDED_CONTAINER]) as stats:
        rc = subprocess.run(inner).returncode
    last = [json.loads(x) for x in RESULTS.read_text().splitlines()[-200:]]
    mine = [r for r in last if r.get("engine") == a.engine and r.get("tier") == a.tier]
    base = {"engine": a.engine, "version": mine[-1]["version"] if mine else "?", "tier": a.tier, "mem_limit": a.mem, "cpus": a.cpus}
    record(**base, workload="all", step="peak_memory", peak_bytes=stats.peak, limit_bytes=stats.limit,
           at=time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),  # the container's clock is UTC: keep rows in order
           **({"exit_code": rc} if rc else {}))
    if not a.keep:
        down()


if __name__ == "__main__":
    main()
