# SPDX-License-Identifier: MIT
"""Full-load traffic beside a BGP run (P7a, AC6, doc 12 Q2): the senders send crafted traffic
(as a traffic run, P6c) into the sink while the emulated routers run their phases, so the
controller, the agents and CMNODE01 carry the control plane and 1 Gbit/s at the same time.

Timeline: loaded after the BGP plans -> starts once every session is Established -> stops
before teardown (or at the end of the phases, or on Stop) -> results as load-send-*.json and
load-sink-*.json -> `report.load` with the AC2 rows (traffic.traffic_report).
"""
from __future__ import annotations

import asyncio
import json

from .agents import each, traffic_delete, traffic_load, traffic_result, traffic_start, traffic_stats, traffic_stop
from .store import now_ms
from .traffic import SINK_TAIL_S, START_LEAD_MS, check_traffic, sender_jobs, sink_job


class LoadMixin:
    """Methods of Engine for a BGP run with sc.load set."""

    async def _load_prepare(self, c) -> None:
        tr = c.sc.load
        try:
            check_traffic(tr, self.cfg, self.limits())
        except ValueError as e:
            raise RuntimeError(f"full load: {e}") from e
        dur = float(min(c.sc.limits.max_duration_s, self.limits()["max_duration_s"]))
        tr = tr.model_copy(update={"duration_s": dur})      # the phases decide; this is only the agents' cap
        by_name = {a.node.name: a for a in self.agents()}
        names = list(tr.senders) + ([tr.sink] if tr.sink else [])
        agents = [by_name[n] for n in names]
        await self._dp_check_agents(c, agents)
        nodes = {n.name: n for n in self.cfg.nodes}
        next_hop = tr.next_hop or nodes[tr.sink].traffic_ip
        iface = self.cfg.traffic_iface
        jobs = sender_jobs(c.id, tr, self.cfg, next_hop, iface)
        if tr.sink:
            jobs[tr.sink] = sink_job(c.id, tr, iface)
        for n, j in jobs.items():
            (c.dir / f"load-job-{n}.json").write_text(json.dumps(j))
        if tr.sink:
            await traffic_load(by_name[tr.sink], jobs[tr.sink])
        res = await each([by_name[n] for n in tr.senders], lambda a: traffic_load(a, jobs[a.node.name]),
                         return_exceptions=True)
        errs = [str(r) for r in res if isinstance(r, Exception)]
        if errs:
            raise RuntimeError("full load: " + "; ".join(errs)[:600])
        c.load_agents = agents
        c.meta["load"] = {"traffic": tr.model_dump(), "senders": list(tr.senders), "sink": tr.sink, "next_hop": next_hop,
                          "rates": {n: (j["send"].get("rate_l1_bps", 0) / 1e6 or None, j["send"].get("rate_pps", 0) / 1e3 or None)
                                    for n, j in jobs.items() if j["role"] == "send"}}
        rate = f"{tr.rate_mbps:g} Mbit/s L1" if tr.rate_mbps else f"{tr.rate_kpps:g} kpps"
        self._event("plan", "info", f"full load: {rate} {tr.size if tr.mode == 'ip' else 'BGP stateless'} from "
                    f"{', '.join(tr.senders)} to {tr.sink or 'no sink'} via {next_hop}, from Established to teardown")

    async def _load_start(self, c) -> None:
        if not c.load_agents or c.times.get("load_start_at"):
            return
        at = now_ms() + START_LEAD_MS
        await each(c.load_agents, lambda a: traffic_start(a, at))
        c.times["load_start_at"] = at
        c.meta["load"]["start_at"] = at
        self._event("phase", "info", "full-load traffic starts")

    async def _load_stop(self, c, why: str = "") -> None:
        if not c.load_agents or c.times.get("load_stop_at") or not c.times.get("load_start_at"):
            return
        sink = c.meta["load"]["sink"]
        senders = [a for a in c.load_agents if a.node.name != sink]
        c.times["load_stop_at"] = now_ms()
        await each(senders, lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)
        c.meta["load"]["stop_at"] = c.times["load_stop_at"]
        self._event("phase", "info", "full-load traffic stops" + (f" ({why})" if why else ""))
        await asyncio.sleep(SINK_TAIL_S)
        await each(c.load_agents, lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)

    async def _load_live(self, c) -> dict | None:
        if not c.load_agents or not c.times.get("load_start_at"):
            return None
        sink = c.meta["load"]["sink"]
        res = await each(c.load_agents, traffic_stats, return_exceptions=True)
        tx = {"l2_mbps": 0.0, "pps": 0.0, "frames": 0}
        rx = {"l2_mbps": 0.0, "pps": 0.0, "frames": 0}
        nodes = []
        for a, s in zip(c.load_agents, res):
            if isinstance(s, Exception):
                nodes.append({"node": a.node.name, "error": str(s)[:120]})
                continue
            stale = s.get("state") == "finished"
            tgt = rx if a.node.name == sink else tx
            for k in ("l2_mbps", "pps"):
                tgt[k] += 0.0 if stale else (s.get(k) or 0)
            tgt["frames"] += s.get("frames") or 0
            nodes.append({"node": a.node.name, "role": "sink" if a.node.name == sink else "send",
                          "l2_mbps": round(0.0 if stale else s.get("l2_mbps") or 0, 1),
                          "cpu_pct": s.get("cpu"), "frames": s.get("frames") or 0})
        prev = c.load_prev_tx
        loss = round(max(0.0, 100.0 * (prev - rx["frames"]) / prev), 4) if prev and sink else None
        c.load_prev_tx = tx["frames"]
        return {"tx": {k: round(v, 1) for k, v in tx.items()}, "rx": {k: round(v, 1) for k, v in rx.items()} if sink else None,
                "loss_pct": loss, "nodes": nodes, "running": not c.times.get("load_stop_at")}

    async def _load_finish(self, c) -> None:
        if not c.load_agents:
            return
        await self._load_stop(c, "end of the run")
        await each(c.load_agents, lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)
        for _ in range(20):
            st = await each(c.load_agents, traffic_stats, return_exceptions=True)
            if all(isinstance(s, Exception) or s.get("state") in ("finished", "loaded") for s in st):
                break
            await asyncio.sleep(0.5)
        sink = c.meta["load"]["sink"]
        for a in c.load_agents:
            role = "sink" if a.node.name == sink else "send"
            try:
                r = await traffic_result(a)
            except Exception as e:  # noqa: BLE001 - e.g. never started
                if c.times.get("load_start_at"):
                    self._event("result", "warning", f"no full-load {role} result from {a.node.name}: {e}")
                continue
            (c.dir / f"load-{role}-{a.node.name}.json").write_text(json.dumps(r))
            if r.get("error"):
                self._event("result", "error", f"full load {a.node.name} {role}: {r['error']}")
        await each(c.load_agents, traffic_delete, return_exceptions=True)


def load_report(d, meta: dict, health_max: dict, state: str) -> dict:
    """report.load: the traffic report of the load (totals, per node, sink, AC2 rows) over the
    time it ran."""
    from .traffic import traffic_report
    ld = meta["load"]
    start, stop = ld.get("start_at"), ld.get("stop_at") or meta["timing"].get("end_at")
    tr = dict(ld["traffic"], duration_s=round((stop - start) / 1000) if start and stop else 0)
    m = {"run_id": meta["run_id"], "traffic": tr, "sink": ld.get("sink"), "next_hop": ld.get("next_hop"),
         "rates": ld.get("rates", {})}
    rep = traffic_report(d, health_max, state, prefix="load", meta=m)
    rep.pop("controller_health_max", None)
    rep["start_at"], rep["stop_at"] = start, stop
    return rep
