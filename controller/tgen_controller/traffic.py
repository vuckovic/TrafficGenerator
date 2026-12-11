# SPDX-License-Identifier: MIT
"""Traffic runs (P6c, doc 11 §8): crafted TCP/UDP/ICMP traffic from the senders to a sink,
driven through the agents' /v1/traffic API. The Engine mixes this in; a traffic run uses
the same run record, live feed, events and report page as a BGP run.

Timeline: load the sink, then the senders -> start everyone at one absolute time ->
1 s ticks (TX and RX rates, running loss, CPU) -> the senders end by themselves after
the duration -> the sink is stopped 2 s later -> results -> analysis (AC2, AC3).
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import time
from pathlib import Path

from .agents import Agent, each, traffic_delete, traffic_load, traffic_result, traffic_start, traffic_stats, traffic_stop
from .store import now_ms

START_LEAD_MS = 2000        # senders and sink start together this far ahead
SINK_TAIL_S = 2.0           # the sink keeps listening after the senders end (frames in flight)
RESERVE_MBPS = 20.0         # spec §10.2: each node's cap is its link minus this
LINK_MBPS = 1000.0
LAB_NETS = [ipaddress.ip_network("192.168.100.0/24"), ipaddress.ip_network("10.100.0.0/24")]
AC2_L2_MBPS, AC2_LOSS_PCT, AC2_WINDOW_S, AC3_CPU_PCT = 940.0, 0.1, 600, 70.0


def node_number(name: str) -> int:
    m = re.search(r"(\d+)$", name)
    return int(m.group(1)) % 256 if m else 1


def split_rate(total: float, senders: list[str], weights: dict[str, float]) -> dict[str, float]:
    """Total rate by node weight (CMNODE01 0.7), as tools/tgen_traffic_test.sh does."""
    w = {n: weights.get(n, 1.0) for n in senders}
    s = sum(w.values())
    return {n: total * w[n] / s for n in senders}


def imix_l2_share() -> float:
    """L2 / L1 for IMIX 7:4:1 (64 / 594 / 1518 B): 94.76 %."""
    mean = (7 * 64 + 4 * 594 + 1518) / 12
    return mean / (mean + 20)


def check_traffic(tr, cfg, limits: dict) -> None:
    """Static checks before anything is loaded (also used by the API for a clear 422)."""
    names = {n.name for n in cfg.nodes}
    for n in tr.senders + ([tr.sink] if tr.sink else []):
        if n not in names:
            raise ValueError(f"traffic: unknown node {n}")
    if tr.sink and tr.sink == cfg.controller_node:
        raise ValueError(f"traffic: {tr.sink} runs the controller and cannot be the sink (spec §10.2)")
    for net in (tr.src, tr.dst):
        for c in net.split(","):
            n = ipaddress.ip_network(c.strip(), strict=False)
            if any(n.overlaps(x) for x in LAB_NETS):
                raise ValueError(f"traffic: {c.strip()} overlaps the lab subnets (spec §10.1)")
    if tr.next_hop:
        ip = ipaddress.ip_address(tr.next_hop)
        if ip not in LAB_NETS[1]:
            raise ValueError("traffic: the next hop must be on the test network 10.100.0.0/24")
    if tr.rate_mbps:
        if tr.rate_mbps > limits.get("max_rate_mbps", 1000.0):
            raise ValueError(f"traffic: {tr.rate_mbps:g} Mbit/s is above the safety limit of {limits['max_rate_mbps']:g}")
        w = weights(tr, cfg)
        cap = LINK_MBPS - RESERVE_MBPS
        for n, r in split_rate(tr.rate_mbps, tr.senders, w).items():
            if r > cap:
                raise ValueError(f"traffic: {n} would send {r:.0f} Mbit/s, above its cap of {cap:.0f} "
                                 f"(link minus the {RESERVE_MBPS:.0f} Mbit/s reserve); add senders or lower the rate")


def weights(tr, cfg) -> dict[str, float]:
    return {n.name: (n.weight if tr.split == "weighted" else 1.0) for n in cfg.nodes}


def sender_jobs(rid: str, tr, cfg, next_hop: str, iface: str | None) -> dict[str, dict]:
    w = weights(tr, cfg)
    shares = split_rate(tr.rate_mbps or tr.rate_kpps, tr.senders, w)
    jobs = {}
    for n in tr.senders:
        send = {"next_hop": next_hop, "size": tr.size, "mix": tr.mix, "src": tr.src, "dst": tr.dst, "flows": tr.flows,
                "addr": tr.addr, "tcp_flags": tr.tcp_flags, "sport": tr.sport, "dports": tr.dports, "dscp": tr.dscp,
                "ttl": tr.ttl, "payload": tr.payload, "marker": tr.marker, "seed": tr.seed * 1000 + node_number(n), "ramp_up_s": tr.ramp_up_s,
                "shape": tr.shape, "threads": tr.threads, "reserve_mbps": RESERVE_MBPS}
        if getattr(tr, "mode", "ip") == "bgp":        # P6e
            send["mode"] = "bgp"
            send["bgp"] = {"mix": tr.bgp_mix, "per_update": tr.bgp_per_update}
        if tr.rate_mbps:
            send["rate_l1_bps"] = shares[n] * 1e6
        else:
            send["rate_pps"] = shares[n] * 1e3
        job = {"run_id": rid, "role": "send", "duration_s": tr.duration_s, "controller_timeout_s": 10,
               "node": node_number(n), "send": send}
        if iface:
            job["iface"] = iface
        jobs[n] = job
    return jobs


def sink_job(rid: str, tr, iface: str | None) -> dict:
    job = {"run_id": rid, "role": "sink", "duration_s": tr.duration_s, "controller_timeout_s": 10,
           "sink": {"dst": tr.dst, "threads": tr.sink_threads, "bin_ms": 100}}
    if iface:
        job["iface"] = iface
    return job


class TrafficMixin:
    """Methods of Engine for run_type "traffic"."""

    def _tagents(self, names: list[str]) -> list[Agent]:
        by = {a.node.name: a for a in self.agents()}
        return [by[n] for n in names]

    async def _traffic_prepare(self, c) -> None:
        self._state("preparing")
        tr = c.sc.traffic
        check_traffic(tr, self.cfg, self.limits())
        names = list(tr.senders) + ([tr.sink] if tr.sink else [])
        agents = self._tagents(names)
        st = await each(agents, lambda a: a.status(), return_exceptions=True)
        for a, s in zip(agents, st):
            if isinstance(s, Exception):
                raise RuntimeError(f"agent not reachable: {s}")
            t = (s.get("traffic") or {}).get("state")
            if t is None:
                raise RuntimeError(f"{a.node.name}: agent {s.get('version')} has no traffic API (needs 0.6.0)")
            if t in ("loaded", "running"):
                raise RuntimeError(f"{a.node.name}: agent busy with traffic {s['traffic'].get('run_id')}")
            if t == "finished":
                await traffic_delete(a)
            off = s.get("now_ms", now_ms()) - now_ms()
            if abs(off) > self.cfg.clock_tolerance_ms:
                raise RuntimeError(f"{a.node.name}: clock differs by {off} ms from the controller (chrony?)")
        by = {n.name: n for n in self.cfg.nodes}
        next_hop = tr.next_hop or by[tr.sink].traffic_ip
        iface = self.cfg.traffic_iface
        jobs = sender_jobs(c.id, tr, self.cfg, next_hop, iface)
        if tr.sink:
            jobs[tr.sink] = sink_job(c.id, tr, iface)
        for n, j in jobs.items():
            (c.dir / f"traffic-job-{n}.json").write_text(json.dumps(j))
        c.agents = agents
        c.meta = {"run_id": c.id, "run_type": "traffic", "traffic": tr.model_dump(), "next_hop": next_hop,
                  "senders": list(tr.senders), "sink": tr.sink,
                  "rates": {n: (j["send"].get("rate_l1_bps", 0) / 1e6 or None, j["send"].get("rate_pps", 0) / 1e3 or None)
                            for n, j in jobs.items() if j["role"] == "send"}}
        self._check_stop()
        if tr.sink:                                      # the sink first, so it is ready for the first frame
            await traffic_load(by_agent(agents, tr.sink), jobs[tr.sink])
        loaded = await each([a for a in agents if a.node.name != tr.sink],
                            lambda a: traffic_load(a, jobs[a.node.name]), return_exceptions=True)
        errs = [str(r) for r in loaded if isinstance(r, Exception)]
        if errs:
            raise RuntimeError("; ".join(errs)[:600])
        macs = {r.get("dst_mac") for r in loaded}
        rate = (f"{tr.rate_mbps:g} Mbit/s L1" if tr.rate_mbps else f"{tr.rate_kpps:g} kpps")
        self._event("plan", "info", f"traffic: {rate} from {', '.join(tr.senders)} to "
                    f"{tr.sink or 'no sink'} via next hop {next_hop} ({', '.join(sorted(m for m in macs if m))}), "
                    + (f"BGP stateless {tr.bgp_per_update} prefixes/UPDATE" if tr.mode == "bgp" else f"size {tr.size}")
                    + f", {tr.duration_s:g} s")

    async def _traffic_body(self, c) -> None:
        tr = c.sc.traffic
        at = now_ms() + START_LEAD_MS
        c.times = {"start_at": at}
        await each(c.agents, lambda a: traffic_start(a, at))
        self.store.phase(c.id, 0, "traffic", tr.model_dump(), at)
        self._event("phase", "info", "traffic starts")
        c.phase_idx, c.phase_type = 0, "traffic"
        senders = [a for a in c.agents if a.node.name != tr.sink]
        await self._sleep((at - now_ms()) / 1000 + tr.duration_s)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 30:               # the senders end by themselves
            st = await each(senders, traffic_stats, return_exceptions=True)
            if all(not isinstance(s, Exception) and s.get("state") == "finished" for s in st):
                break
            await self._sleep(0.5)
        await self._sleep(SINK_TAIL_S)
        c.times["end_at"] = now_ms()
        self.store.phase_end(c.id, 0, now_ms())

    async def _traffic_tick(self, c) -> None:
        tr = c.sc.traffic
        res = await each(c.agents, traffic_stats, return_exceptions=True)
        t = now_ms()
        tx = {"l2_mbps": 0.0, "l1_mbps": 0.0, "pps": 0.0, "frames": 0}
        rx = None
        nodes = []
        for a, s in zip(c.agents, res):
            if isinstance(s, Exception):
                nodes.append({"node": a.node.name, "error": str(s)[:120]})
                continue
            role = s.get("role")
            seen = c.traffic_last_t
            stale = s.get("state") == "finished" and seen.get(a.node.name) == s.get("t")
            seen[a.node.name] = s.get("t")
            if stale:
                # a finished job keeps its last 1 s sample; after it was shown once, show the node as stopped
                s = {**s, "l2_mbps": 0.0, "l1_mbps": 0.0, "pps": 0.0, "cpu": None, "cpu_core_max": None}
            cpu = s.get("cpu")
            if cpu is not None and s.get("pps"):
                c.node_cpu.setdefault(a.node.name, []).append(cpu)
            row = {"node": a.node.name, "role": role, "state": s.get("state"), "l2_mbps": round(s.get("l2_mbps", 0), 1),
                   "l1_mbps": round(s.get("l1_mbps", 0), 1), "kpps": round(s.get("pps", 0) / 1e3, 1),
                   "cpu_pct": round(cpu, 1) if cpu is not None else None,
                   "cpu_core_max": round(s["cpu_core_max"], 1) if s.get("cpu_core_max") is not None else None,
                   "frames": s.get("frames", 0)}
            if s.get("error"):
                row["error"] = s["error"][:120]
            nodes.append(row)
            if role == "send":
                for k in ("l2_mbps", "l1_mbps", "pps"):
                    tx[k] += s.get(k, 0) or 0
                tx["frames"] += s.get("frames", 0) or 0
            else:
                rx = {k: s.get(k, 0) or 0 for k in ("l2_mbps", "l1_mbps", "pps", "frames")}
        loss = None
        prev_tx = c.prev.get("tx_frames") if c.prev else None
        if rx is not None and prev_tx:
            # running loss against what the senders had sent one tick earlier, so frames still in
            # flight (and the senders' and sink's samples being a few ms apart) do not count as lost
            loss = round(max(0.0, 100.0 * (prev_tx - rx["frames"]) / prev_tx), 4)
        c.prev = {"tx_frames": tx["frames"]}
        tick = {"type": "tick", "t_ms": t, "run": c.id, "run_type": "traffic", "state": c.state,
                "phase": {"idx": c.phase_idx, "type": c.phase_type},
                "traffic": {"tx": {k: round(v, 1) for k, v in tx.items()},
                            "rx": {k: round(v, 1) for k, v in rx.items()} if rx else None,
                            "loss_pct": loss, "nodes": nodes,
                            "t_s": round((t - c.times["start_at"]) / 1000) if c.times.get("start_at") else None},
                "nodes": [{"node": n["node"], "cpu_pct": n.get("cpu_pct")} for n in nodes],
                "controller": self.health.snapshot()}
        c.last = tick["traffic"]
        self.hub.publish(tick, data_t_ms=t)
        self.store.tick(c.id, t, tick)
        with open(c.dir / "live.jsonl", "a") as f:
            f.write(json.dumps(tick) + "\n")

    async def _traffic_poll(self, c) -> None:
        while True:
            t0 = time.monotonic()
            try:
                await self._traffic_tick(c)
            except Exception as e:  # noqa: BLE001
                self._event("live", "warning", f"traffic stats: {e}")
            await asyncio.sleep(max(0.05, 1.0 - (time.monotonic() - t0)))

    async def _traffic_stop_all(self, c, senders_only: bool = False) -> None:
        sink = c.sc.traffic.sink
        ags = [a for a in c.agents if not (senders_only and a.node.name == sink)]
        await each(ags, lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)

    async def _traffic_finish(self, c, state: str, error: str | None) -> None:
        from .engine import analyse_traffic
        self._state("finishing")
        tr = c.sc.traffic
        have = 0
        if c.agents:
            # senders first; the sink a moment later, so the frames in flight still count
            await self._traffic_stop_all(c, senders_only=True)
            await asyncio.sleep(SINK_TAIL_S)
            await self._traffic_stop_all(c)
            for _ in range(20):                          # sender and sink threads end within a second or two
                st = await each(c.agents, traffic_stats, return_exceptions=True)
                if all(isinstance(s, Exception) or s.get("state") == "finished" for s in st):
                    break
                await asyncio.sleep(0.5)
            res = await each(c.agents, traffic_result, return_exceptions=True)
            for a, r in zip(c.agents, res):
                if isinstance(r, Exception):
                    self._event("result", "warning", f"no traffic result from {a.node.name}: {r}")
                    continue
                kind = "sink" if a.node.name == tr.sink else "send"
                (c.dir / f"traffic-{kind}-{a.node.name}.json").write_text(json.dumps(r))
                have += 1
                if r.get("error"):
                    self._event("result", "error", f"{a.node.name}: {r['error']}")
            await each(c.agents, traffic_delete, return_exceptions=True)
        summary = None
        if have:
            c.meta["timing"] = {"start_at": c.times.get("start_at"), "end_at": c.times.get("end_at", now_ms())}
            (c.dir / "meta.json").write_text(json.dumps(c.meta))
            try:
                loop = asyncio.get_running_loop()
                summary = await loop.run_in_executor(self.pool, analyse_traffic, str(c.dir), self.health.run_max, state)
            except Exception as e:  # noqa: BLE001
                self._event("analysis", "error", f"analysis failed: {e}")
        if summary and summary.get("gate_ok") is False and state == "done":
            self._event("gate", "warning", "gate: " + "; ".join(g["name"] for g in summary["gate"] if g["passed"] is False))
        self.store.update_run(c.id, ended_ms=now_ms(), summary=summary or {}, error=error)
        self._state(state)


def by_agent(agents: list[Agent], name: str) -> Agent:
    return next(a for a in agents if a.node.name == name)


# ---------------------------------------------------------------------- analysis (separate process)
def best_window(series: list[dict], n: int) -> float | None:
    v = [p.get("l2_mbps", 0.0) for p in series]
    if len(v) < n:
        return None
    acc = sum(v[:n])
    best = acc
    for i in range(n, len(v)):
        acc += v[i] - v[i - n]
        best = max(best, acc)
    return best / n


def traffic_report(d: Path, health_max: dict, state: str, prefix: str = "traffic", meta: dict | None = None) -> dict:
    """A traffic run's report; with prefix "load" and the load's meta, the full-load traffic
    beside a BGP run (P7a)."""
    meta = meta or json.loads((d / "meta.json").read_text())
    tr = meta["traffic"]
    sink = None
    if meta.get("sink") and (d / f"{prefix}-sink-{meta['sink']}.json").exists():
        sink = json.loads((d / f"{prefix}-sink-{meta['sink']}.json").read_text())
    senders = {}
    for p in sorted(d.glob(f"{prefix}-send-*.json")):
        senders[p.stem.removeprefix(f"{prefix}-send-")] = json.loads(p.read_text())
    per_node, sent_all, got_all = [], 0, 0
    # steady part: after the ramp-up, up to the senders' last full second
    sent_t = [p["t"] for r in senders.values() for p in r.get("series", []) if p.get("pps")]
    lo_s, hi_s = tr.get("ramp_up_s", 0) + 1, min(tr.get("duration_s", 0), max(sent_t, default=0) - 1)
    pn = (sink or {}).get("per_node", {})
    for name, r in senders.items():
        sent = r.get("frames", 0)
        got = pn.get(str(r.get("node")), {}).get("frames") if sink else None
        lost = max(0, sent - got) if got is not None else None
        sent_all += sent
        got_all += got or 0
        st = [p for p in r.get("series", []) if lo_s <= p.get("t", -1) <= hi_s]
        per_node.append({"node": name,
                         "l2_mbps_steady": round(sum(p["l2_mbps"] for p in st) / len(st), 1) if st else None,
                         "kpps_steady": round(sum(p.get("pps", 0) for p in st) / len(st) / 1e3, 1) if st else None, "rate_l1_mbps": (meta.get("rates", {}).get(name) or [None])[0],
                         "sent": sent, "received": got, "lost": lost,
                         "loss_pct": round(100 * lost / sent, 4) if lost is not None and sent else None,
                         "l2_mbps": round(r.get("l2_mbps", 0), 1), "l1_mbps": round(r.get("l1_mbps", 0), 1),
                         "kpps": round(sent / r["duration_s"] / 1e3, 1) if r.get("duration_s") else None,
                         "cpu_p95": round(r.get("cpu_p95", 0), 1), "cpu_core_max_p95": round(r.get("cpu_core_max_p95", 0), 1),
                         "ring_full": r.get("ring_full"), "error": r.get("error")})
    lost_all = max(0, sent_all - got_all) if sink else None
    loss = round(100 * lost_all / sent_all, 4) if sink and sent_all else None
    # steady part of the sink's series: after the ramp-up, up to the senders' end
    steady = []
    if sink:
        lo, hi = lo_s, hi_s
        steady = [p for p in sink.get("series", []) if lo <= p.get("t", -1) <= hi]
    rx_steady = round(sum(p["l2_mbps"] for p in steady) / len(steady), 1) if steady else None
    best10 = best_window(sink.get("series", []), AC2_WINDOW_S) if sink else None
    cpu = {n["node"]: n["cpu_p95"] for n in per_node}
    if sink:
        cpu[meta["sink"]] = round(sink.get("cpu_p95", 0), 1)
    cpu_max = max(cpu.values(), default=None)
    rep = {"run_type": "traffic", "run_id": meta["run_id"], "state": state, "traffic": tr,
           "next_hop": meta.get("next_hop"), "sink_node": meta.get("sink"),
           "totals": {"sent": sent_all, "received": got_all if sink else None, "lost": lost_all, "loss_pct": loss,
                      "tx_l2_mbps": round(sum(r.get("l2_mbps", 0) for r in senders.values()), 1),
                      "tx_l1_mbps": round(sum(r.get("l1_mbps", 0) for r in senders.values()), 1),
                      "tx_l2_mbps_steady": round(sum(n["l2_mbps_steady"] or 0 for n in per_node), 1) if per_node else None,
                      "rx_l2_mbps_steady": rx_steady,
                      "rx_l2_mbps_best_10min": round(best10, 1) if best10 is not None else None},
           "per_node": per_node, "cpu_node_p95": cpu, "controller_health_max": health_max}
    if sink:
        rep["sink_kpps_steady"] = round(sum(p.get("pps", 0) for p in steady) / len(steady) / 1e3, 1) if steady else None
        rep["sink"] = {k: sink.get(k) for k in ("frames", "l2_mbps", "gap_lost", "reordered", "foreign", "ring_drops",
                                                "latency_us", "cpu_p95", "cpu_core_max_p95", "cpu_per_core_p95", "rx_path")}
    # series for the report chart: per second TX (sum of senders) and RX (sink), L2 Mbit/s
    txs: dict[int, float] = {}
    for r in senders.values():
        for p in r.get("series", []):
            txs[p["t"]] = txs.get(p["t"], 0.0) + p.get("l2_mbps", 0.0)
    rxs = {p["t"]: p.get("l2_mbps", 0.0) for p in (sink or {}).get("series", [])}
    ts = sorted(set(txs) | set(rxs))
    rep["series"] = {"t": ts, "tx_l2_mbps": [round(txs.get(t, 0), 1) for t in ts],
                     "rx_l2_mbps": [round(rxs[t], 1) if t in rxs else None for t in ts]}
    # gate: AC2 (>= 940 Mbit/s L2 for 10 min, loss < 0.1 %), AC3 (CPU p95 <= 70 %)
    g = []
    if sink:
        if best10 is None:
            g.append({"name": "AC2 throughput", "passed": None,
                      "detail": f"run shorter than 10 min; steady {rx_steady} Mbit/s L2 at the sink"})
        else:
            g.append({"name": "AC2 throughput", "passed": best10 >= AC2_L2_MBPS,
                      "detail": f"best 10-min window {best10:.1f} Mbit/s L2 (needs >= {AC2_L2_MBPS:g})"})
        g.append({"name": "AC2 loss", "passed": loss is not None and loss < AC2_LOSS_PCT,
                  "detail": f"{loss} % ({lost_all:,} of {sent_all:,} frames; needs < {AC2_LOSS_PCT:g} %)"})
    g.append({"name": "AC3 node CPU", "passed": cpu_max is not None and cpu_max <= AC3_CPU_PCT,
              "detail": f"highest node CPU p95 {cpu_max} % (needs <= {AC3_CPU_PCT:g} %)"})
    errs = [n for n in per_node if n.get("error")]
    if errs:
        g.append({"name": "senders", "passed": False, "detail": "; ".join(f"{n['node']}: {n['error']}" for n in errs)})
    rep["gate"] = g
    return rep


def traffic_summary_text(rep: dict) -> str:
    t, tr = rep["totals"], rep["traffic"]
    rate = f"{tr['rate_mbps']:g} Mbit/s L1" if tr.get("rate_mbps") else f"{tr.get('rate_kpps'):g} kpps"
    what = (f"BGP stateless ({'/'.join(map(str, tr.get('bgp_mix', [])))} %, {tr.get('bgp_per_update')} prefixes/UPDATE)"
            if tr.get("mode") == "bgp" else f"size {tr['size']}")
    lines = [f"run {rep['run_id']}: traffic {rate}, {what}, {tr['duration_s']:g} s, "
             f"{len(rep['per_node'])} senders -> {rep.get('sink_node') or 'no sink'} via {rep.get('next_hop')} ({rep['state']})",
             f"sent          : {t['sent']:,} frames, steady {t.get('tx_l2_mbps_steady')} Mbit/s L2, "
             f"{t['tx_l2_mbps']} Mbit/s L2 ({t['tx_l1_mbps']} L1) over the whole run"]
    if rep.get("sink"):
        L = rep["sink"]["latency_us"] or {}
        lines += [f"received      : {t['received']:,} frames, steady {t['rx_l2_mbps_steady']} Mbit/s L2, "
                  f"best 10 min {t['rx_l2_mbps_best_10min']}",
                  f"loss          : {t['lost']:,} frames ({t['loss_pct']} %), reordered {rep['sink']['reordered']}, "
                  f"sink ring drops {rep['sink']['ring_drops']}",
                  f"latency       : p50 {L.get('p50')} us, p99 {L.get('p99')} us, max {L.get('max')} us"]
    lines.append("node CPU p95  : " + ", ".join(f"{k} {v} %" for k, v in rep["cpu_node_p95"].items()))
    lines += ["", "gate:"] + [f"  {'INFO' if x['passed'] is None else 'PASS' if x['passed'] else 'FAIL'}  {x['name']}: {x['detail']}"
                               for x in rep["gate"]]
    return "\n".join(lines) + "\n"
