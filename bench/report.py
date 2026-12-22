#!/usr/bin/env python3
"""Summarise data/bench/results.jsonl: latest row per (engine, tier, step, variant), as compact tables.

    uv run python bench/report.py            # all tiers
    uv run python bench/report.py S
"""
import json
import sys

from common import RESULTS, Tier


def latest():
    """Rows of each (engine, tier)'s most recent run only: a run that loads vectors starts with vector_load, so that
    step drops the rows of earlier runs (partial reruns such as --only graph or --only load,graph,hybrid keep the
    earlier rows they don't redo)."""
    groups = {}
    for line in RESULTS.read_text().splitlines():
        d = json.loads(line)
        groups.setdefault((d["engine"], d["tier"]), []).append(d)
    out = []
    for g in groups.values():
        rows = {}
        for d in sorted(g, key=lambda d: d.get("at", "")):  # stable: same-second rows keep file order
            if d["step"] == "vector_load" and d.get("workload") != "load":  # --only load,...: a partial rerun
                rows = {}
            rows[(d["step"], d.get("k"), d.get("ef"), d.get("filter"))] = d
        out += rows.values()
    return out


def status(rows):
    """'finished', or where the run stopped and why: out of memory (peak at the cap), a crashed step, or a time limit."""
    rows = sorted(rows, key=lambda d: d.get("at", ""))
    crashed = [d["step"] for d in rows if d.get("crashed")]
    peak = next((d for d in rows if d["step"] == "peak_memory"), None)
    done = [d["step"] for d in rows if d["step"] != "peak_memory"]
    if "hybrid" in done:
        return "finished" + (f" ({', '.join(crashed)}: server out of memory)" if crashed else "")
    last = done[-1] if done else "start"
    peaks = list((peak or {}).get("peak_by_container", {}).values()) or [(peak or {}).get("peak_bytes", 0)]
    if peak and max(peaks) >= 0.97 * peak["limit_bytes"] / len(peaks):  # each container has the same cap
        return f"out of memory after {last}"
    return f"time limit after {last}"


def fmt(v):
    if v is None:
        return "–"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def table(title, rows, cols):
    if not rows:
        return
    print(f"\n### {title}\n")
    print("| " + " | ".join(c for c, _ in cols) + " |")
    print("|" + "---|" * len(cols))
    for r in rows:
        print("| " + " | ".join(fmt(f(r)) for _, f in cols) + " |")


def main(tiers):
    rows = [r for r in latest() if not tiers or r["tier"] in tiers]
    by = {}
    for r in rows:
        by.setdefault((r["tier"], r["engine"]), {})[(r["step"], r.get("k"), r.get("ef"), r.get("filter"))] = r
    for tier in sorted({t for t, _ in by}):
        engines = sorted(e for t, e in by if t == tier)
        g = lambda e, *k: by[(tier, e)].get(k, {})  # noqa: E731
        print(f"\n## Tier {tier}")
        vec = []
        for e in engines:
            knn = {r.get("ef"): r for (s, k, ef, f), r in by[(tier, e)].items() if s == "knn" and k == 10}
            for ef, r in sorted(knn.items()):
                vec.append({"engine": e, "ef": ef, **r,
                            "load": g(e, "vector_load", None, None, None).get("seconds"),
                            "index": g(e, "vector_index", None, None, None).get("seconds")})
        table("kNN k=10", vec, [("engine", lambda r: r["engine"]), ("ef", lambda r: r["ef"]),
                                ("recall@10", lambda r: r.get("recall")), ("p50 ms", lambda r: r.get("p50_ms")),
                                ("p99 ms", lambda r: r.get("p99_ms")), ("QPS 1 client", lambda r: r.get("qps_1")),
                                ("load s", lambda r: r["load"]), ("index s", lambda r: r["index"])])
        other = []
        for e in engines:
            d = by[(tier, e)]
            k100 = next((r for (s, k, ef, f), r in d.items() if s == "knn" and k == 100), {})
            conc = next((r for (s, k, ef, f), r in d.items() if s == "knn_concurrent"), {})
            rng = next((r for (s, k, ef, f), r in d.items() if s == "range"), {})
            flt = {f: r for (s, k, ef, f), r in d.items() if s == "knn_filter"}
            other.append({"engine": e, "r100": k100.get("recall"), "qps8": conc.get("qps"),
                          **{f"f_{n}": ("unsupported", "") if flt.get(n, {}).get("unsupported") else
                             (flt.get(n, {}).get("recall"), flt.get(n, {}).get("p50_ms")) for n in Tier(tier).manifest["filters"]},
                          "range": ("unsupported", "") if rng.get("unsupported") else (rng.get("recall"), rng.get("p50_ms")), "mem": d.get(("peak_memory", None, None, None), {}).get("peak_bytes"),
                          "disk": d.get(("vector_storage", None, None, None), {}).get("bytes")})
        pair = lambda t: "–" if t == (None, None) else t[0] if t[0] == "unsupported" else f"{fmt(t[0])} / {fmt(t[1])} ms"  # noqa: E731
        fdefs = Tier(tier).manifest["filters"]
        table("Vector extras (recall / p50)", other, [
            ("engine", lambda r: r["engine"]), ("recall@100", lambda r: r["r100"]), ("QPS 8 threads", lambda r: r["qps8"]),
            *[(f"filter {n} ({fdefs[n]['selectivity']:.1%})", lambda r, n=n: pair(r[f"f_{n}"])) for n in fdefs],
            ("range ≥0.80", lambda r: pair(r["range"])),
            ("peak mem GiB", lambda r: r["mem"] and r["mem"] / 2**30), ("storage GiB", lambda r: r["disk"] and r["disk"] / 2**30)])
        gr = []
        for e in engines:
            d = by[(tier, e)]
            s = lambda name: d.get((name, None, None, None), {})  # noqa: E731
            per = lambda name: "unsupported" if s(name).get("unsupported") else "crashed (server out of memory)" if s(name).get("crashed") else (  # noqa: E731
                f"{fmt(s(name).get('correct'))} / {fmt(s(name).get('p50_ms'))} ms" + (f" ({s(name)['timeouts']} t/o)" if s(name).get("timeouts") else "")
                if s(name) else "–")
            glob = lambda name: "unsupported" if s(name).get("unsupported") else (  # noqa: E731
                "timeout" if s(name).get("timeout_s") else "failed (buffer pool full)" if "buffer pool" in s(name).get("failed", "") else
                f"failed ({s(name)['failed'][:40]})" if s(name).get("failed") else
                (f"{fmt(s(name).get('seconds'))} s" + ("" if s(name).get("correct", True) else " ✗")
                 + (f" (top100 {s(name)['top100_overlap']})" if "top100_overlap" in s(name) else "")) if s(name) else "–")
            gr.append({"engine": e, "load": s("graph_load").get("seconds"), "idx": s("graph_index").get("seconds"),
                       "khop2": per("khop2"), "path": per("path"), "expand": per("expand"),
                       "answered": glob("answered"), "independent": glob("independent"), "pagerank": glob("pagerank"),
                       "wcc": glob("wcc"), "hybrid": (lambda h: "unsupported" if h.get("unsupported") else
                                                      f"{fmt(h.get('recall'))} / {fmt(h.get('p50_ms'))} ms" if h else "–")(
                           d.get(("hybrid", None, None, None), {}))})
        table("Graph (correct / p50) and hybrid (recall / p50)", gr, [
            ("engine", lambda r: r["engine"]), ("load s", lambda r: r["load"]), ("index s", lambda r: r["idx"]),
            ("2-hop", lambda r: r["khop2"]), ("shortest path", lambda r: r["path"]), ("3-hop expand", lambda r: r["expand"]),
            ("answered (global)", lambda r: r["answered"]), ("independent (global)", lambda r: r["independent"]),
            ("PageRank", lambda r: r["pagerank"]), ("WCC", lambda r: r["wcc"]), ("hybrid", lambda r: r["hybrid"])])

        # One server doing vectors + graph vs Qdrant next to a graph server (engines/combo.py).
        both = [e for e in engines if "+" in e or e in ("falkordb", "postgres", "arcadedb", "surrealdb", "neo4j",
                                                          "duckdb", "duckdb_int8", "ladybugdb")]
        if any("+" in e for e in both):
            cmp = []
            for e in both:
                d = by[(tier, e)]
                s = lambda name: d.get((name, None, None, None), {})  # noqa: E731
                ready = sum(s(n).get("seconds") or 0 for n in ("vector_load", "vector_index", "graph_load", "graph_index"))
                h = s("hybrid")
                cmp.append({"engine": e, "servers": e.count("+") + 1, "ready": ready,
                            "mem": s("peak_memory").get("peak_bytes"), "anon": s("peak_anon").get("peak_anon_bytes"),
                            "disk": s("graph_storage").get("bytes"),
                            "h": (h.get("recall"), h.get("p50_ms"), h.get("p99_ms")), "trips": 2 if "+" in e else 1,
                            "split": f"{fmt(h['graph_p50_ms'])} / {fmt(h['vector_p50_ms'])}" if "graph_p50_ms" in h else "–",
                            "status": status(d.values())})
            table("One server vs two (vectors + graph)", cmp, [
                ("setup", lambda r: r["engine"]), ("servers", lambda r: r["servers"]), ("status", lambda r: r["status"]),
                ("load + index, all data s", lambda r: r["ready"]), ("peak mem GiB (sum)", lambda r: r["mem"] and r["mem"] / 2**30),
                ("own memory GiB (embedded)", lambda r: r["anon"] and r["anon"] / 2**30),
                ("storage GiB (sum)", lambda r: r["disk"] and r["disk"] / 2**30),
                ("hybrid recall", lambda r: r["h"][0]), ("hybrid p50 ms", lambda r: r["h"][1]), ("hybrid p99 ms", lambda r: r["h"][2]),
                ("p50 ms graph / Qdrant", lambda r: r["split"]), ("round trips / query", lambda r: r["trips"])])


if __name__ == "__main__":
    main(set(sys.argv[1:]))
