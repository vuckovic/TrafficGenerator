# SPDX-License-Identifier: MIT
"""BGP run with data-plane traffic through the DUT (P6d, doc 11 §2.3-2.4).

Router role only. Every router node runs
  - a sink (dst "any"): counts our frames that the DUT forwards to its routers' /32s, in 100 ms
    bins per (sender node, group), the group being the receiving router's number;
  - a sender (unless DataPlane.senders limits them): frames to the DUT's MAC, destinations sampled
    from every router's prefixes and tagged with that router's group, sources from its own
    routers' prefixes (so anything the DUT answers stays in the lab).
Traffic starts once the initial announcement has converged and stops before teardown or the end.
The DUT gets temporary safety settings (Cisco: no ip redirects, Null0 discard route), undone at
the end of the run.
"""
from __future__ import annotations

import asyncio
import json
import random

from .agents import each, traffic_delete, traffic_load, traffic_result, traffic_start, traffic_stats, traffic_stop
from .store import now_ms
from .traffic import LINK_MBPS, RESERVE_MBPS, node_number, split_rate

PREFIX_POOLS = ["10.0.0.0/8"]       # tools/tgen/planner.py Scenario.pool (10.100.0.0/16 is excluded there)
START_LEAD_MS = 2000
SINK_TAIL_S = 2.0
MAX_DST = 65535


def group_of(name: str) -> int:
    return int(name.lstrip("Rr")) if name.lstrip("Rr").isdigit() else 0


def check_dataplane(dp, role: str, router_nodes: list[str], node_weights: dict[str, float],
                    limits: dict, link_mbps: float | None) -> list[str]:
    """Raises ValueError for a scenario that cannot run; returns the sender nodes."""
    if role != "router":
        raise ValueError(f"data-plane traffic needs the DUT in the Router role (it is {role}): only a router "
                         "forwards the traffic between the emulated routers")
    senders = list(dp.senders) if dp.senders else list(router_nodes)
    bad = [n for n in senders if n not in router_nodes]
    if bad:
        raise ValueError(f"data plane: {', '.join(bad)} has no routers in this run and cannot send")
    if not senders:
        raise ValueError("data plane: no sender nodes")
    if dp.rate_mbps > limits.get("max_rate_mbps", 1000.0):
        raise ValueError(f"data plane: {dp.rate_mbps:g} Mbit/s is above the safety limit of {limits['max_rate_mbps']:g}")
    if link_mbps and dp.rate_mbps > 0.98 * link_mbps:
        raise ValueError(f"data plane: {dp.rate_mbps:g} Mbit/s does not fit the DUT's {link_mbps:g} Mbit/s port")
    w = {n: (node_weights.get(n, 1.0) if dp.split == "weighted" else 1.0) for n in senders}
    cap = LINK_MBPS - RESERVE_MBPS
    for n, r in split_rate(dp.rate_mbps, senders, w).items():
        if r > cap:
            raise ValueError(f"data plane: {n} would send {r:.0f} Mbit/s, above its cap of {cap:.0f}")
    return senders


class _Owners:
    """Which router holds each prefix, to find prefixes that overlap (contain or sit inside) a prefix of
    another router. Traffic to those does not measure the router: a covering prefix of another router
    keeps carrying it when the router's own route is withdrawn, and a more specific one takes part of it."""

    def __init__(self, prefixes_by_router: dict[int, list[str]]):
        import ipaddress
        self.owner: dict[tuple[int, int], int] = {}
        for g, pl in prefixes_by_router.items():
            for x in pl:
                n = ipaddress.ip_network(x)
                self.owner[(int(n.network_address), n.prefixlen)] = g
        self.starts = sorted((k[0], k[1], g) for k, g in self.owner.items())
        self.keys = [x[0] for x in self.starts]

    def overlaps(self, prefix: str, g: int) -> bool:
        import bisect
        import ipaddress
        n = ipaddress.ip_network(prefix)
        a, ln = int(n.network_address), n.prefixlen
        for L in range(1, ln):                                   # a supernet held by another router
            if self.owner.get((a & ~((1 << (32 - L)) - 1) & 0xFFFFFFFF, L), g) != g:
                return True
        end = a + (1 << (32 - ln)) - 1                           # a subnet held by another router
        i = bisect.bisect_left(self.keys, a)
        while i < len(self.starts) and self.starts[i][0] <= end:
            if self.starts[i][2] != g and self.starts[i][1] > ln:
                return True
            i += 1
        return False


def destinations(plans: dict[str, dict], per_router: int, seed: int) -> tuple[list[str], list[int]]:
    """Sampled prefixes of every router, interleaved round-robin over the routers, so flow k goes to
    router k % routers (the agent maps flow id -> dst index id % len(dst)). Prefixes that overlap
    another router's prefix are skipped (_Owners)."""
    rs = sorted((r for p in plans.values() for r in p.get("routers", [])), key=lambda r: group_of(r["name"]))
    own = _Owners({group_of(r["name"]): r["prefixes"] for r in rs})
    rnd = random.Random(seed)
    k = max(1, min(per_router, (MAX_DST // max(1, len(rs)))))
    picks = []
    for r in rs:
        g = group_of(r["name"])
        order = list(r["prefixes"])
        rnd.shuffle(order)
        got = [x for x in _first(order, lambda x: not own.overlaps(x, g), k)]
        picks.append((g, got or order[:k]))
    dst, grp = [], []
    for j in range(k):
        for g, pl in picks:
            if j < len(pl):
                dst.append(pl[j])
                grp.append(g)
    return dst, grp


def _first(items, ok, n):
    out = []
    for x in items:
        if ok(x):
            out.append(x)
            if len(out) == n:
                break
    return out


def sources(plan: dict, n: int = 32) -> list[str]:
    pre = [p for r in plan.get("routers", []) for p in r["prefixes"][:4]]
    return pre[:n]


def dataplane_jobs(rid: str, dp, plans: dict[str, dict], senders: list[str], weights: dict[str, float],
                   dut_ip: str, duration_s: float, iface: str | None) -> dict[str, list[dict]]:
    """node -> [sink job, sender job?]"""
    dst, grp = destinations(plans, dp.dst_per_router, dp.seed)
    w = {n: (weights.get(n, 1.0) if dp.split == "weighted" else 1.0) for n in senders}
    share = split_rate(dp.rate_mbps, senders, w)
    jobs: dict[str, list[dict]] = {}
    for n, plan in plans.items():
        if not plan.get("routers"):
            continue
        sink = {"run_id": rid, "role": "sink", "duration_s": duration_s, "controller_timeout_s": 10,
                "sink": {"dst": "any", "threads": dp.sink_threads, "bin_ms": 100}}
        jobs[n] = [sink]
        if n in share:
            send = {"rate_l1_bps": share[n] * 1e6, "next_hop": dut_ip, "size": dp.size, "mix": dp.mix,
                    "src": sources(plan), "dst": dst, "dst_group": grp, "flows": max(dp.flows, len(dst)),
                    "addr": "random", "dscp": dp.dscp, "ttl": dp.ttl, "payload": "zeros", "marker": True,
                    "seed": dp.seed * 1000 + node_number(n), "ramp_up_s": 1, "threads": dp.threads,
                    "reserve_mbps": RESERVE_MBPS}
            jobs[n].append({"run_id": rid, "role": "send", "duration_s": duration_s, "controller_timeout_s": 10,
                            "node": node_number(n), "send": send})
        if iface:
            for j in jobs[n]:
                j["iface"] = iface
    return jobs


class DataPlaneMixin:
    """Methods of Engine for a BGP run with sc.dataplane set."""

    async def _dp_check_agents(self, c, agents) -> None:
        st = await each(agents, lambda a: a.status(), return_exceptions=True)
        for a, s in zip(agents, st):
            if isinstance(s, Exception):
                continue          # _prepare reports it
            t = s.get("traffic") or {}
            if t.get("state") is None:
                raise RuntimeError(f"{a.node.name}: agent {s.get('version')} has no traffic API (needs 0.7.0)")
            if t.get("state") in ("loaded", "running"):
                raise RuntimeError(f"{a.node.name}: agent busy with traffic {t.get('run_id')}")
            if t.get("state") == "finished":
                await traffic_delete(a)

    async def _dp_prepare(self, c, dut_ip: str, role: str) -> None:
        """After the plan: checks, the DUT's safety settings, then load sink and sender jobs."""
        dp = c.sc.dataplane
        router_nodes = [a.node.name for a in c.agents]
        weights = {n.name: n.weight for n in self.cfg.nodes}
        senders = check_dataplane(dp, role, router_nodes, weights, self.limits(), c.dut_info.get("link_mbps"))
        await self._dp_check_agents(c, c.agents)
        dur = float(min(c.sc.limits.max_duration_s, self.limits()["max_duration_s"]))
        jobs = await asyncio.to_thread(dataplane_jobs, c.id, dp, c.plans, senders, weights, dut_ip, dur,
                                       self.cfg.traffic_iface)
        for n, js in jobs.items():
            (c.dir / f"traffic-job-{n}.json").write_text(json.dumps(js))
        if c.dut:
            try:
                st = await asyncio.to_thread(c.dut.dataplane_prepare, dut_ip, PREFIX_POOLS,
                                             c.dut_info.get("interface") or (c.dut_info.get("port_before") or {}).get("interface"))
            except Exception as e:  # noqa: BLE001
                raise RuntimeError(f"DUT data-plane settings failed: {e}") from e
            if st is None:
                self._event("dut", "warning", f"{c.dut_info.get('label')}: no data-plane safety settings for this "
                            "platform; withdrawn prefixes follow the DUT's own routes")
            else:
                c.dut_info["dataplane"] = st
                done = ([("ICMP redirects off" if st.get("platform") == "mikrotik" else f"no ip redirects on {st['interface']}")]
                        if st.get("redirects") else []) + \
                       (["no ip unreachables on Null0"] if st.get("unreachables") else []) + \
                       [r[3:] for r in st.get("routes", [])]
                self._event("dut", "info", "DUT data-plane settings (removed after the run): " +
                            ("; ".join(done) if done else "already in place"))
        else:
            self._event("dut", "warning", "data plane: the DUT is not configured by the tool, so no safety settings")
        by = {a.node.name: a for a in c.agents}
        c.dp_agents = [by[n] for n in jobs]
        dsts = None
        for n, js in jobs.items():          # sinks first, so they are ready for the first frame
            await traffic_load(by[n], js[0])
        res = await each([by[n] for n, js in jobs.items() if len(js) > 1],
                         lambda a: traffic_load(a, jobs[a.node.name][1]), return_exceptions=True)
        errs = [str(r) for r in res if isinstance(r, Exception)]
        if errs:
            raise RuntimeError("data plane: " + "; ".join(errs)[:600])
        macs = sorted({r.get("dst_mac") for r in res if r.get("dst_mac")})
        dsts = next((r.get("destinations") for r in res), None)
        c.meta["dataplane"] = {"senders": senders, "sinks": list(jobs), "rate_mbps": dp.rate_mbps, "size": dp.size,
                               "mix": dp.mix, "destinations": dsts, "dst_per_router": dp.dst_per_router,
                               "next_hop": dut_ip, "dut_mac": macs, "settle_s": dp.settle_s}
        self._event("plan", "info", f"data plane: {dp.rate_mbps:g} Mbit/s L1 {dp.size} from {len(senders)} nodes via "
                    f"{dut_ip} ({', '.join(macs) or '?'}) to {dsts} prefixes of {len(c.meta['routers'])} routers; "
                    f"sinks on {', '.join(jobs)}")

    async def _dp_start(self, c) -> None:
        at = now_ms() + START_LEAD_MS
        await each(c.dp_agents, lambda a: traffic_start(a, at))
        c.times["dp_start_at"] = at
        c.meta["dataplane"]["start_at"] = at
        self._event("phase", "info", f"data-plane traffic starts ({c.sc.dataplane.rate_mbps:g} Mbit/s)")
        # baseline for F11 before the next phase: lead + ramp-up + settle
        await self._sleep((at - now_ms()) / 1000 + 1 + c.sc.dataplane.settle_s)

    async def _dp_stop(self, c, why: str = "") -> None:
        if not c.dp_agents or c.times.get("dp_stop_at") or not c.times.get("dp_start_at"):
            return
        senders = [a for a in c.dp_agents if a.node.name in c.meta["dataplane"]["senders"]]
        c.times["dp_stop_at"] = now_ms()             # before the call: the senders stop within it
        await each(senders, lambda a: asyncio.wait_for(traffic_stop(a, "send"), 1.5), return_exceptions=True)
        c.meta["dataplane"]["stop_at"] = c.times["dp_stop_at"]
        self._event("phase", "info", "data-plane traffic stops" + (f" ({why})" if why else ""))
        await asyncio.sleep(SINK_TAIL_S)
        await each(c.dp_agents, lambda a: asyncio.wait_for(traffic_stop(a, "sink"), 1.5), return_exceptions=True)

    async def _dp_live(self, c) -> dict | None:
        """The traffic block of a live tick: TX (senders) and RX (sinks) totals, per node."""
        if not c.dp_agents or not c.times.get("dp_start_at"):
            return None
        res = await each(c.dp_agents, traffic_stats, return_exceptions=True)
        tx = {"l2_mbps": 0.0, "pps": 0.0, "frames": 0}
        rx = {"l2_mbps": 0.0, "pps": 0.0, "frames": 0}
        nodes = []
        for a, s in zip(c.dp_agents, res):
            if isinstance(s, Exception):
                nodes.append({"node": a.node.name, "error": str(s)[:120]})
                continue
            parts = {s["role"]: s} if "role" in s else s          # one job, or {"send": …, "sink": …}
            row = {"node": a.node.name}
            for role, p in parts.items():
                stale = p.get("state") == "finished"
                tgt = tx if role == "send" else rx
                for k in ("l2_mbps", "pps"):
                    tgt[k] += 0.0 if stale else (p.get(k) or 0)
                tgt["frames"] += p.get("frames") or 0
                row[role] = {"l2_mbps": round(0.0 if stale else p.get("l2_mbps") or 0, 1), "frames": p.get("frames") or 0}
            nodes.append(row)
        prev = c.dp_prev_tx
        loss = round(max(0.0, 100.0 * (prev - rx["frames"]) / prev), 3) if prev else None
        c.dp_prev_tx = tx["frames"]
        return {"tx": {k: round(v, 1) for k, v in tx.items()}, "rx": {k: round(v, 1) for k, v in rx.items()},
                "loss_pct": loss, "nodes": nodes, "running": not c.times.get("dp_stop_at")}

    async def _dp_finish(self, c) -> None:
        """Stop what still runs, collect the results, free the agents."""
        if not c.dp_agents:
            return
        await self._dp_stop(c, "end of the run")
        await each(c.dp_agents, lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)
        for _ in range(20):
            st = await each(c.dp_agents, traffic_stats, return_exceptions=True)
            done = True
            for s in st:
                if isinstance(s, Exception):
                    continue
                parts = [s] if "role" in s else list(s.values())
                done &= all(p.get("state") in ("finished", "loaded") for p in parts)
            if done:
                break
            await asyncio.sleep(0.5)
        for a in c.dp_agents:
            for role in ("send", "sink"):
                if role == "send" and a.node.name not in c.meta.get("dataplane", {}).get("senders", []):
                    continue
                try:
                    r = await traffic_result(a, role)
                except Exception as e:  # noqa: BLE001 - e.g. never started (failed before the announce)
                    if c.times.get("dp_start_at"):
                        self._event("result", "warning", f"no {role} traffic result from {a.node.name}: {e}")
                    continue
                (c.dir / f"traffic-{role}-{a.node.name}.json").write_text(json.dumps(r))
                if r.get("error"):
                    self._event("result", "error", f"{a.node.name} {role}: {r['error']}")
        await each(c.dp_agents, traffic_delete, return_exceptions=True)
