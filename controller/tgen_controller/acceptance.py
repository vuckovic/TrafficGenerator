# SPDX-License-Identifier: MIT
"""The spec's acceptance criteria AC1-AC6 (§2) evaluated on one BGP run (P7a, doc 12).

Every BGP report gets `report.acceptance`: one row per criterion with PASS / FAIL / INFO and
the evidence. INFO means the run cannot show it (e.g. AC2 without full-load traffic). The
Acceptance preset (60 x 10k, paced announce, 10-minute steady with full-load traffic at the
AC2 rate) is meant to show all six in one report.
"""
from __future__ import annotations

from .clock import ac5
from .traffic import AC2_L2_MBPS, AC3_CPU_PCT

AC4_ROUTERS, AC4_PREFIXES = 60, 600_000
AC6_API_P95_MS, AC6_WS_DELAY_MS, AC6_CMNODE01_RSS_MB = 500.0, 2000.0, 11.2 * 1024


def _row(ac: str, what: str, passed, detail: str) -> dict:
    return {"ac": ac, "name": what, "passed": passed, "detail": detail}


def _gate(rep: dict, name: str):
    return next((g for g in rep.get("gate", []) if g["name"] == name), None)


def acceptance(rep: dict, meta: dict, results: list[dict], health_max: dict, controller_node: str = "CMNODE01") -> list[dict]:
    rows = []
    load = rep.get("load")
    cluster = meta.get("cluster_nodes") or sorted({r.get("node") for r in results if r.get("node")})
    # AC1: every node runs routers and/or traffic
    work: dict[str, list[str]] = {n: [] for n in cluster}
    for r in results:
        if r.get("routers"):
            work.setdefault(r.get("node"), []).append(f"{len(r['routers'])} routers")
    if load:
        for n in load.get("per_node", []):
            if n.get("sent"):
                work.setdefault(n["node"], []).append("sender")
        if load.get("sink_node") and (load.get("totals") or {}).get("received"):
            work.setdefault(load["sink_node"], []).append("sink")
    idle = [n for n, w in work.items() if not w]
    rows.append(_row("AC1", "every node takes part", not idle,
                     "; ".join(f"{n}: {', '.join(w) or 'nothing'}" for n, w in sorted(work.items()))))
    # AC2: from the full-load traffic
    if load:
        g = {x["name"]: x for x in load.get("gate", [])}
        thr, loss = g.get("AC2 throughput"), g.get("AC2 loss")
        ok = None if thr is None or thr["passed"] is None else bool(thr["passed"] and loss and loss["passed"])
        rows.append(_row("AC2", f">= {AC2_L2_MBPS:g} Mbit/s L2 for 10 min, loss < 0.1 %", ok,
                         f"{thr['detail'] if thr else '-'}; loss {loss['detail'] if loss else '-'}"))
    else:
        rows.append(_row("AC2", f">= {AC2_L2_MBPS:g} Mbit/s L2 for 10 min, loss < 0.1 %", None,
                         "no full-load traffic in this run"))
    # AC3: CPU p95 of every node (the routers' nodes from the live ticks, the sink from its result)
    cpu = dict(rep.get("cpu_node_p95") or {})
    if load:
        for n, v in (load.get("cpu_node_p95") or {}).items():
            cpu[n] = max(cpu.get(n) or 0, v or 0)
    top = max(cpu.items(), key=lambda kv: kv[1] or 0, default=(None, None))
    rows.append(_row("AC3", f"node CPU p95 <= {AC3_CPU_PCT:g} %", top[1] is not None and top[1] <= AC3_CPU_PCT,
                     ", ".join(f"{n} {v} %" for n, v in sorted(cpu.items())) or "no CPU samples"))
    # AC4: target scale established and measured, generator not the bottleneck
    s = rep.get("sessions") or {}
    routes = meta.get("total_prefixes") or 0
    est, miss, lag = (_gate(rep, "all sessions Established"), _gate(rep, "no missing/extra routes"),
                      _gate(rep, "generator send lag p99 < 10 ms"))
    conv = _gate(rep, "initial convergence reached at every receiver")
    scale_ok = s.get("configured", 0) >= AC4_ROUTERS and routes >= AC4_PREFIXES
    checks = [x for x in (est, conv, miss) if x]
    ok = all(x["passed"] for x in checks) and bool(checks)
    lag_ok = lag["passed"] if lag else None
    passed = (False if not ok or lag_ok is False else (True if scale_ok and lag_ok else None))
    rows.append(_row("AC4", f"{AC4_ROUTERS} routers x {AC4_PREFIXES // AC4_ROUTERS:,} prefixes, send lag p99 < 10 ms", passed,
                     f"{s.get('established')}/{s.get('configured')} sessions, {routes:,} prefixes"
                     + ("" if scale_ok else " (below the target scale)")
                     + "; " + "; ".join(f"{x['name']}: {x['detail']}" for x in checks + ([lag] if lag else []))))
    # AC5: clocks
    c = ac5(meta.get("clock"))
    rows.append(_row("AC5", "clock offsets < 1 ms (chrony), latencies ± 1 ms", c["passed"], c["detail"]))
    # AC6: controller responsive under the load, CMNODE01 within its share
    api, ws = health_max.get("api_p95_ms"), health_max.get("ws_delay_ms")
    c1 = next((r for r in results if r.get("node") == controller_node), {})
    rss = (c1.get("max_rss_mb") or 0) + max((n.get("rss_mb") or 0 for n in (load or {}).get("per_node", [])
                                              if n["node"] == controller_node), default=0)
    c1cpu = cpu.get(controller_node)
    ok6 = (api is not None and api < AC6_API_P95_MS and ws is not None and ws < AC6_WS_DELAY_MS
           and (c1cpu is None or c1cpu <= AC3_CPU_PCT) and rss <= AC6_CMNODE01_RSS_MB)
    full = bool(load) and (load.get("totals") or {}).get("rx_l2_mbps_steady") is not None
    rows.append(_row("AC6", "UI p95 < 500 ms, live delay < 2 s, CMNODE01 <= 70 % CPU and 11.2 GB, under full load",
                     ok6 if (ok6 is False or full) else None,
                     f"API p95 max {api} ms, live delay max {ws} ms, {controller_node} CPU p95 {c1cpu} %, "
                     f"generator RSS {rss:.0f} MB" + _peaks(health_max)
                     + ("" if full else "; not under full load (no full-load traffic)")))
    return rows


def _peaks(h: dict) -> str:
    """P7c: controller process CPU and event-loop lag peaks with their time in the run (INFO only)."""
    out = []
    if h.get("cpu_pct") is not None:
        out.append(f"controller process CPU peak {h['cpu_pct']:.0f} %" +
                   (f" at {h['cpu_pct_at_s']:.0f} s" if h.get("cpu_pct_at_s") is not None else ""))
    if h.get("loop_lag_ms") is not None:
        out.append(f"loop lag peak {h['loop_lag_ms']:.0f} ms" +
                   (f" at {h['loop_lag_ms_at_s']:.0f} s" if h.get("loop_lag_ms_at_s") is not None else ""))
    return ("; " + ", ".join(out)) if out else ""

