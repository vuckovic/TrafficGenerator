# SPDX-License-Identifier: MIT
"""Scenario engine (docs/08 §4): prepare -> run the phases on one timeline -> finish.

One run at a time. Every agent call is async; DUT SSH work runs in a thread, the
analysis in a separate low-priority process, so the API and the live feed stay fast.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import json
import logging
import multiprocessing
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from . import __version__
from .agents import Agent, AgentError, each
from .health import Health
from .scenario import DEFAULT_TIMEOUT, Scenario, expand_churn
from .settings import Settings
from .store import Store, now_ms
from .dataplane import DataPlaneMixin
from .load import LoadMixin, load_report
from .traffic import TrafficMixin, check_traffic, traffic_report, traffic_summary_text

log = logging.getLogger("tgen.engine")

LEAD_MS = 1000          # phases are scheduled this far ahead, so every node switches at the same moment
END_GRACE_MS = 5000     # teardown -> end (doc 07: everyone first receives everyone's withdrawals)
TICK_S = 1.0


class Busy(RuntimeError):
    pass


class LimitError(ValueError):
    """A scenario outside the safety limits (S3)."""


LIMIT_DEFAULTS = {"max_routers": 180, "max_prefixes_total": 2_000_000, "max_duration_s": 3600.0,
                  "max_rate_mbps": 1000.0, "subnet_allow": [],
                  "mrt_exclude": [], "mrt_on_hardware": False,   # P6f
                  "keep_runs": 0, "keep_runs_gb": 10.0, "keep_mrt": 5}   # P7c retention


class StopRun(Exception):
    pass


def _pct(v: list[float], q: float) -> float | None:
    if not v:
        return None
    s = sorted(v)
    return round(s[min(len(s) - 1, int(q * (len(s) - 1)))], 1)


@dataclass
class Ctx:
    id: str
    dir: Path
    sc: Scenario
    agents: list[Agent] = field(default_factory=list)
    plans: dict = field(default_factory=dict)
    meta: dict = field(default_factory=dict)
    state: str = "created"
    phase_idx: int = -1
    phase_type: str = ""
    phase_info: dict = field(default_factory=dict)
    times: dict = field(default_factory=dict)           # establish_at, announce_at, withdraw_at, end_at (ms)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    stop_reason: str = ""
    last: dict = field(default_factory=dict)             # latest aggregated stats
    prev: dict = field(default_factory=dict)
    tx: dict = field(default_factory=dict)               # live latency join: (key, gen, kind) -> t_ns
    dut: object = None
    dut_info: dict = field(default_factory=dict)
    dut_poll_task: asyncio.Task | None = None
    dut_lock: threading.Lock = field(default_factory=threading.Lock)   # one SSH command at a time
    node_cpu: dict = field(default_factory=dict)         # node -> [pct, ...]
    port_errors: dict = field(default_factory=dict)      # DUT port counter growth since the start (live, M9)
    dut_load: dict = field(default_factory=dict)         # last DUT free memory / CPU (live)
    snmp: object = None                                  # U5: tgen.snmp.Session (holds the community in memory)
    snmp_peers: set = field(default_factory=set)
    snmp_task: asyncio.Task | None = None
    snmp_last: dict = field(default_factory=dict)
    snmp_failing: bool = False
    traffic_last_t: dict = field(default_factory=dict)  # traffic: node -> t of its last shown sample
    dp_agents: list = field(default_factory=list)         # P6d: nodes with data-plane jobs
    dp_prev_tx: int = 0
    mrt: dict | None = None                               # P6f: the MRT selection (prefix lists per router)
    load_agents: list = field(default_factory=list)       # P7a: full-load traffic beside the BGP run
    load_prev_tx: int = 0
    clock: dict = field(default_factory=lambda: {"samples": []})   # P7a: AC5 clock samples (start, end)


class Engine(TrafficMixin, DataPlaneMixin, LoadMixin):
    def __init__(self, cfg: Settings, store: Store, health: Health, hub):
        self.cfg, self.store, self.health, self.hub = cfg, store, health, hub
        self.client = httpx.AsyncClient()
        self.ctx: Ctx | None = None
        self.task: asyncio.Task | None = None
        from .mrtstore import MrtStore
        self.mrt = MrtStore(cfg)        # P6f
        self.owner: str | None = None   # a test scheme that holds the engine (P3c-2): no other runs meanwhile
        # spawn, not fork: a forked worker would inherit the listening socket and keep the port
        # open after the controller stops
        self.pool = cf.ProcessPoolExecutor(max_workers=1, initializer=os.nice, initargs=(10,),
                                           mp_context=multiprocessing.get_context("spawn"))

    def agents(self) -> list[Agent]:
        return [Agent(n, self.cfg.agent_token, self.client) for n in self.cfg.nodes]

    # ------------------------------------------------------------------ public
    def limits(self) -> dict:
        """Safety limits (S3): defaults, controller.toml max_duration_s, then the values saved in the web page."""
        d = dict(LIMIT_DEFAULTS, max_duration_s=float(self.cfg.max_duration_s))
        d.update(self.store.setting("limits", {}) or {})
        return d

    def check_limits(self, sc: Scenario) -> None:
        lim = self.limits()
        if sc.run_type == "traffic":
            try:
                check_traffic(sc.traffic, self.cfg, lim)
            except ValueError as e:
                raise LimitError(str(e)) from e
            if sc.traffic.duration_s > lim["max_duration_s"]:
                raise LimitError(f"{sc.traffic.duration_s:g} s is above the maximum run duration of {lim['max_duration_s']:g} s")
            return
        if sc.load:   # P7a: the full-load traffic's static checks, as a clear 422
            try:
                check_traffic(sc.load, self.cfg, lim)
            except ValueError as e:
                raise LimitError(f"full load: {e}") from e
        total = sc.routers.total * sc.routers.prefixes
        if sc.routers.mrt:   # P6f: the selection is capped at max_prefixes_total (mrt_selection)
            total = 0
        if sc.routers.total > lim["max_routers"]:
            raise LimitError(f"{sc.routers.total} routers is above the safety limit of {lim['max_routers']}")
        if total > lim["max_prefixes_total"]:
            raise LimitError(f"{total} prefixes in total is above the safety limit of {lim['max_prefixes_total']}")

    async def start(self, sc: Scenario, owner: str | None = None) -> str:
        if self.task and not self.task.done():
            raise Busy(f"run {self.ctx.id} is {self.ctx.state}")
        if self.owner and owner != self.owner:
            raise Busy(f"advisor sweep {self.owner} is running" if self.owner.startswith("a-")
                       else f"test scheme {self.owner} is running")
        self.check_limits(sc)
        sel = await self.mrt_selection(sc) if sc.routers.mrt else None
        rid = time.strftime("r-%Y%m%d-%H%M%S")
        while (self.cfg.runs_dir / rid).exists():   # two runs in one second (a run that failed at once)
            await asyncio.sleep(0.2)
            rid = time.strftime("r-%Y%m%d-%H%M%S")
        rdir = self.cfg.runs_dir / rid
        rdir.mkdir(parents=True)
        self.store.create_run(rid, sc.name, sc.model_dump(), str(rdir))
        (rdir / "scenario.json").write_text(json.dumps(sc.model_dump(), indent=1))
        self.ctx = Ctx(rid, rdir, sc)
        self.ctx.mrt = sel
        self.health.reset_run()
        self.task = asyncio.create_task(self._run(self.ctx))
        return rid

    async def mrt_select(self, m, seed: int, with_prefixes: bool = True) -> dict:
        """P6f: prefix lists from an MRT import (scenario.MrtSource), capped at the safety limit and
        without the lab subnets. The preview and the run use the same parameters, so the run
        reads the selection the preview cached."""
        from .mrtstore import MrtStoreError, lab_exclude
        lim = self.limits()
        cap = min(x for x in (m.max_total, lim["max_prefixes_total"]) if x)
        excl = lab_exclude(self.cfg, lim.get("mrt_exclude"))
        try:
            sel = await asyncio.to_thread(self.mrt.selection, m.id, m.peers, cap, m.max_per_router, excl,
                                          seed, with_prefixes)
        except KeyError as e:
            raise LimitError(f"MRT import {m.id} not found") from e
        except (MrtStoreError, ValueError) as e:
            raise LimitError(str(e)) from e
        sel["cap"] = cap
        return sel

    async def mrt_selection(self, sc: Scenario) -> dict:
        """The run's selection; sets routers.prefixes to the mean per router (run list, history)."""
        sel = await self.mrt_select(sc.routers.mrt, sc.routers.seed)
        if not sel["stats"]["imported"]:
            raise LimitError("the chosen MRT peers give no prefixes after the exclusions")
        sc.routers.prefixes = max(1, round(sel["stats"]["imported"] / len(sc.routers.mrt.peers)))
        return sel

    async def stop(self, rid: str, reason: str = "stopped by the user") -> bool:
        c = self.ctx
        if not c or c.id != rid or c.state not in ("preparing", "running"):
            return False
        c.stop_reason = reason
        c.stop.set()
        # §10.1 item 4: Stop reaches all agents within 1 s, whatever the engine is doing
        if c.sc.run_type == "traffic":
            await self._traffic_stop_all(c, senders_only=True)   # the sink stops in _traffic_finish
        else:
            await each(c.agents, lambda a: asyncio.wait_for(a.stop(), 1.5), return_exceptions=True)
            if c.dp_agents:   # P6d: the senders now, the sinks in _finish
                from .agents import traffic_stop
                await each(c.dp_agents, lambda a: asyncio.wait_for(traffic_stop(a, "send"), 1.5), return_exceptions=True)
            if c.load_agents:  # P7a: the load's senders now, the sink in _finish
                from .agents import traffic_stop
                sink = c.meta.get("load", {}).get("sink")
                await each([a for a in c.load_agents if a.node.name != sink],
                           lambda a: asyncio.wait_for(traffic_stop(a), 1.5), return_exceptions=True)
        return True

    async def cluster(self) -> list[dict]:
        out = []
        res = await each(self.agents(), lambda a: a.status(), return_exceptions=True)
        for n, r in zip(self.cfg.nodes, res):
            d = {"node": n.name, "mgmt_ip": n.mgmt_ip, "traffic_ip": n.traffic_ip, "agent": n.agent}
            if isinstance(r, Exception):
                d.update(reachable=False, error=str(r)[:200])
            else:
                d.update(reachable=True, version=r.get("version"), state=r.get("state"), run_id=r.get("run_id"),
                         routers=r.get("routers"), clock_offset_ms=r.get("now_ms", now_ms()) - now_ms(),
                         cores=r.get("cores"), host=r.get("host"))
            out.append(d)
        return out

    # ------------------------------------------------------------------ helpers
    def _event(self, kind: str, sev: str, text: str) -> None:
        c = self.ctx
        e = self.store.event(c.id, kind, sev, text)
        self.hub.publish({"type": "event", "run": c.id, **e})

    def _state(self, s: str, **kw) -> None:
        self.ctx.state = s
        self.store.update_run(self.ctx.id, state=s, **kw)
        self.hub.publish({"type": "state", "run": self.ctx.id, "state": s, "t_ms": now_ms()})

    def _check_stop(self) -> None:
        if self.ctx.stop.is_set():
            raise StopRun(self.ctx.stop_reason or "stopped")

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.ctx.stop.wait(), timeout=max(0.0, s))
        except asyncio.TimeoutError:
            pass
        self._check_stop()

    # ------------------------------------------------------------------ the run
    async def _run(self, c: Ctx) -> None:
        poller = deadline = None
        result_state, error = "done", None
        traffic = c.sc.run_type == "traffic"
        try:
            await (self._traffic_prepare(c) if traffic else self._prepare(c))
            self._state("running", started_ms=now_ms())
            poller = asyncio.create_task(self._traffic_poll(c) if traffic else self._poll(c))
            deadline = asyncio.create_task(self._deadline(c))
            await (self._traffic_body(c) if traffic else self._phases(c))
        except StopRun as e:
            result_state = "stopped"
            self._event("run", "warning", f"run stopped: {e}")
        except Exception as e:  # noqa: BLE001 - any failure still runs the cleanup
            result_state, error = "failed", f"{e.__class__.__name__}: {e}"
            self._event("run", "error", error)
        finally:
            for t in (poller, deadline):
                if t:
                    t.cancel()
            if c.snmp_task and not c.snmp_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(c.snmp_task), 60)
                except Exception:  # noqa: BLE001
                    pass
            c.snmp = None                                   # drops the community with the session
            if c.dut_poll_task and not c.dut_poll_task.done():
                # a DUT command in a thread cannot be cancelled: let it finish before the
                # final reads use the same SSH session
                try:
                    await asyncio.wait_for(asyncio.shield(c.dut_poll_task), 150)
                except Exception:  # noqa: BLE001
                    pass
            if traffic:
                await self._traffic_finish(c, result_state, error)
            else:
                await self._finish(c, result_state, error)
            await self.prune()

    async def prune(self) -> dict:
        """P7c: retention after every run (and at start-up); never fails a run."""
        from .retention import prune
        try:
            r = await asyncio.to_thread(prune, self.store, self.mrt, self.limits())
        except Exception as e:  # noqa: BLE001
            log.warning("retention failed: %s", e)
            return {"runs": [], "mrt": [], "freed": 0, "error": str(e)}
        return r

    async def _deadline(self, c: Ctx) -> None:
        limit = min(c.sc.limits.max_duration_s, self.limits()["max_duration_s"])
        await asyncio.sleep(limit)
        self._event("guard", "warning", f"maximum run duration {limit:.0f} s reached")
        await self.stop(c.id, f"maximum duration {limit:.0f} s")

    # ------------------------------------------------------------------ prepare
    async def _prepare(self, c: Ctx) -> None:
        from tgen import inventory

        self._state("preparing")
        sc = c.sc
        agents = self.agents()
        st = await each(agents, lambda a: a.status(), return_exceptions=True)
        for a, s in zip(agents, st):
            if isinstance(s, Exception):
                raise RuntimeError(f"agent not reachable: {s}")
            if s.get("state") in ("loaded", "running"):
                raise RuntimeError(f"{a.node.name}: agent busy with run {s.get('run_id')}")
            if s.get("state") == "finished":             # left from an earlier run
                await a.delete()
            off = s.get("now_ms", now_ms()) - now_ms()
            if abs(off) > self.cfg.clock_tolerance_ms:
                raise RuntimeError(f"{a.node.name}: clock differs by {off} ms from the controller (chrony?)")

        # ---- DUT
        from .dutspec import make_dut, resolve
        d = sc.dut
        inv = inventory.load()
        info = resolve(d, inv)
        dut_ip, asn, role, adapter = info["ip"], info["asn"], info["role"], info["adapter"]
        c.dut_info = {k: info[k] for k in ("profile", "label", "adapter", "ip", "asn", "role", "mrai", "link_mbps",
                                           "min_free_mem_pct", "max_routes", "interface")}
        allow = self.limits().get("subnet_allow") or []
        if allow:
            import ipaddress
            if not any(ipaddress.ip_address(dut_ip) in ipaddress.ip_network(n, strict=False) for n in allow):
                raise RuntimeError(f"DUT address {dut_ip} is not in the allowed subnets ({', '.join(allow)})")
        if sc.dataplane and role != "router":
            raise RuntimeError(f"data-plane traffic needs the DUT in the Router role (it is {role})")
        routes = sc.routers.total * sc.routers.prefixes
        if c.mrt:   # P6f
            routes = c.mrt["stats"]["imported"]
            if adapter not in ("bird-ssh", "frr", "quagga") and not self.limits().get("mrt_on_hardware"):
                raise RuntimeError(f"MRT prefixes are real public addresses and {info['label']} would install them "
                                   "in its forwarding table; allow it under Settings > Safety limits first")
        if info["max_routes"] and routes > info["max_routes"]:
            raise RuntimeError(f"{routes} routes is above the route limit of {info['max_routes']} for {info['label']}")
        if d.configure and adapter:
            c.dut = make_dut(info, d)
            if info.get("user_default"):   # P7c: the run log names the user that will be tried
                self._event("dut", "info", f"SSH user empty: logging in as {info['user_default']}, "
                                           f"the default for {info['label']}")
            res = await asyncio.to_thread(c.dut.resources)
            c.dut_info["resources"] = res
            self._event("dut", "info", f"DUT: {res.get('summary')}")
            guard = c.dut_info["min_free_mem_pct"]
            if guard and res.get("free_pct") is not None and res["free_pct"] < guard:
                raise RuntimeError(f"DUT has only {res['free_pct']} % memory free (guard {guard} %)")
            try:
                c.dut_info["port_before"] = await asyncio.to_thread(c.dut.interface_info, dut_ip, info["interface"])
            except Exception as e:  # noqa: BLE001
                self._event("dut", "info", f"port check skipped: {e}")
        if info["snmp"]:
            await self._snmp_start(c, d, info)
        self.store.update_run(c.id, dut=c.dut_info)

        # ---- plan
        plans, meta = await asyncio.to_thread(make_plan, self.cfg, sc, c.id, dut_ip, asn, role, inv, c.mrt)
        live_mod = max(1, routes // 2000)                # ~2 000 sampled prefixes for the live latency
        c.agents = [a for a in agents if plans.get(a.node.name, {}).get("routers")]
        for a in c.agents:
            pl = dict(plans[a.node.name])
            pl.pop("timing", None)
            pl.update(seed=sc.routers.seed, hold_time=sc.routers.hold_time, controller_timeout_s=5,
                      live_sample_mod=live_mod)
            if self.cfg.traffic_iface:
                pl["iface"] = self.cfg.traffic_iface
            plans[a.node.name] = pl
            (c.dir / f"plan-{a.node.name}.json").write_text(json.dumps(pl))
        c.plans, c.meta = plans, meta
        c.snmp_peers = {r["ip"] for r in meta["routers"]}
        (c.dir / "routers.json").write_text(json.dumps(meta["routers"]))   # for the UI's routers table
        if c.mrt:
            st = c.mrt["stats"]
            self._event("plan", "info", f"MRT {c.mrt['name']}: {len(c.mrt['peers'])} peers, {st['imported']:,} prefixes "
                        f"({st['duplicates']:,} duplicates, {st['excluded']:,} lab overlaps, {st['short']:,} shorter "
                        f"than /8, {st['sampled_out'] + st['over_router_cap']:,} over the caps left out)")
        self._event("plan", "info", f"{sc.routers.total} routers x {sc.routers.prefixes} prefixes"
                    + (" (mean)" if c.mrt else "") + " on "
                    + ", ".join(f"{k} {v}" for k, v in meta["router_counts"].items() if v))

        # ---- DUT configuration, then load the agents
        if c.dut:
            cfg_text = c.dut.render(meta, dut_ip, asn, role)
            (c.dir / f"dut-config.{c.dut.config_ext}").write_text(cfg_text)
            n = await asyncio.to_thread(c.dut.push, cfg_text, len(meta["routers"]))
            c.dut_info["configured"] = True
            self._event("dut", "info", f"DUT configured: {n} BGP neighbours, role {role}, AS {asn}")
        self._check_stop()
        await each(c.agents, lambda a: a.load(c.plans[a.node.name]))
        self._event("plan", "info", f"plans loaded on {len(c.agents)} agents")
        if sc.dataplane:
            await self._dp_prepare(c, dut_ip, role)
        c.meta["cluster_nodes"] = [n.name for n in self.cfg.nodes]
        if sc.load:
            await self._load_prepare(c)
        await self._clock_sample(c, "start")

    # ------------------------------------------------------------------ phases
    async def _send(self, c: Ctx, typ: str, params: dict, at_ms: int | None = None) -> int:
        at = at_ms or now_ms() + LEAD_MS
        await each(c.agents, lambda a: a.phase(typ, at, params))
        return at

    async def _hold_if_unhealthy(self, c: Ctx) -> None:
        """AC6: while the controller is not healthy the next phase waits (max 60 s)."""
        v = self.health.violations()
        if not v:
            return
        self._event("guard", "warning", "holding the scenario: " + "; ".join(v))
        t0 = time.monotonic()
        while self.health.violations() and time.monotonic() - t0 < 60:
            await self._sleep(1)
        self._event("guard", "info", "continuing the scenario")

    async def _wait(self, c: Ctx, cond, timeout_s: float, what: str) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout_s:
            if c.last and cond(c.last):
                return True
            await self._sleep(0.5)
        self._event("phase", "warning", f"{what}: not reached within {timeout_s:.0f} s, continuing")
        return False

    async def _phases(self, c: Ctx) -> None:
        total = len(c.meta["routers"])
        names = [r["name"] for r in c.meta["routers"]]
        for i, p in enumerate(c.sc.phases):
            await self._hold_if_unhealthy(c)
            self._check_stop()
            params: dict = {}
            if p.type == "establish":
                params = {"per_s": p.per_s}
            elif p.type in ("announce", "withdraw", "teardown"):
                params = {"rate": p.rate}
            elif p.type == "flap":
                if isinstance(p.routers, list):
                    sel = p.routers
                else:                                       # spread over the nodes
                    k = max(1, min(p.routers, total))
                    sel = [names[int(j * total / k)] for j in range(k)]
                params = {"kind": p.kind, "down_s": p.down_s, "routers": sel}
            c.phase_idx, c.phase_type = i, p.type
            if p.type == "churn":
                steps = expand_churn(p)
                at0 = now_ms() + LEAD_MS
                c.phase_info = {"rate": steps[0][1]}
                self.store.phase(c.id, i, p.type, p.model_dump(exclude_none=True), at0)
                self._event("phase", "info", f"phase {i + 1}: churn" + (f", stepped {steps[0][1]:g} -> {steps[-1][1]:g} ops/s"
                                                                          if len(steps) > 1 else f" {p.rate:g} ops/s"))
                for off, rate in steps:
                    at = at0 + int(off * 1000)
                    await self._sleep((at - LEAD_MS - now_ms()) / 1000)
                    await self._send(c, "churn", {"rate": rate, "mix": p.mix}, at)
                    c.phase_info = {"rate": rate}
                await self._sleep((at0 + p.duration_s * 1000 - now_ms()) / 1000)
                await self._send(c, "steady", {})          # stops churn before the next phase
                self.store.phase_end(c.id, i, now_ms())
                continue
            if p.type == "teardown" and c.dp_agents:
                await self._dp_stop(c, "before teardown")
            if p.type == "teardown" and c.load_agents:
                await self._load_stop(c, "before teardown")
            at = await self._send(c, p.type, params)
            c.phase_info = {k: v for k, v in params.items() if k != "routers"} | (
                {"routers": len(params["routers"])} if "routers" in params else {})
            self.store.phase(c.id, i, p.type, p.model_dump(exclude_none=True) | ({"selected": params["routers"]}
                                                                                if p.type == "flap" else {}), at)
            self._event("phase", "info", f"phase {i + 1}: {p.type}" + (f" {params}" if params else ""))
            key = {"establish": "establish_at", "announce": "announce_at", "withdraw": "withdraw_at",
                   "teardown": "withdraw_at"}.get(p.type)
            if key and key not in c.times:
                c.times[key] = at
            await self._sleep((at - now_ms()) / 1000)
            to = p.timeout_s or DEFAULT_TIMEOUT.get(p.type, 60)
            if p.type == "establish":
                await self._wait(c, lambda s: s["sessions"].get("Established", 0) >= total, to, "all sessions Established")
                if c.load_agents:
                    await self._load_start(c)
            elif p.type == "announce":
                await self._wait(c, lambda s: s["converged"] >= total, to, "initial convergence")
                if c.dp_agents and not c.times.get("dp_start_at"):
                    self.store.phase_end(c.id, i, now_ms())
                    await self._dp_start(c)      # waits for the F11 baseline
                    continue
            elif p.type in ("withdraw", "teardown"):
                await self._wait(c, lambda s: s["routes_held"] == 0, to, "all routes withdrawn")
            else:                                            # steady, flap
                await self._sleep(p.duration_s)
            self.store.phase_end(c.id, i, now_ms())
        await self._dp_stop(c, "end of the phases")
        await self._load_stop(c, "end of the phases")
        # end: Cease and close, after a grace period
        at = await self._send(c, "end", {}, now_ms() + END_GRACE_MS)
        c.times["end_at"] = at
        self._event("phase", "info", "end: all routers close")
        await self._sleep((at - now_ms()) / 1000 + 1)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 20:
            st = await each(c.agents, lambda a: a.status(), return_exceptions=True)
            if all(not isinstance(s, Exception) and s.get("state") == "finished" for s in st):
                break
            await self._sleep(0.5)

    # ------------------------------------------------------------------ live
    async def _poll(self, c: Ctx) -> None:
        last_dut = last_snmp = 0.0
        while True:
            t0 = time.monotonic()
            try:
                await self._tick(c)
            except Exception as e:  # noqa: BLE001 - a missed tick must not end the run
                self._event("live", "warning", f"stats: {e}")
            if c.dut and c.sc.dut.poll_s > 0 and time.monotonic() - last_dut >= c.sc.dut.poll_s and \
                    (c.dut_poll_task is None or c.dut_poll_task.done()):
                last_dut = time.monotonic()
                c.dut_poll_task = asyncio.create_task(self._dut_poll(c))
            if c.snmp and time.monotonic() - last_snmp >= (c.sc.dut.poll_s or 10) and \
                    (c.snmp_task is None or c.snmp_task.done()):
                last_snmp = time.monotonic()
                c.snmp_task = asyncio.create_task(self._snmp_poll(c))
            await asyncio.sleep(max(0.05, TICK_S - (time.monotonic() - t0)))

    async def _tick(self, c: Ctx) -> None:
        res = await each(c.agents, lambda a: a.stats(), return_exceptions=True)
        t = now_ms()
        agg = {"sessions": {}, "routes_held": 0, "converged": 0, "prefixes_sent": 0, "prefixes_withdrawn": 0,
               "nlri_rx": 0, "withdrawn_rx": 0, "bytes_rx": 0, "resets": 0, "planned_resets": 0, "looped_rx": 0}
        nodes, lat, routers = [], [], []
        for a, s in zip(c.agents, res):
            if isinstance(s, Exception):
                nodes.append({"node": a.node.name, "error": str(s)[:120]})
                continue
            for k, v in s["by_state"].items():
                agg["sessions"][k] = agg["sessions"].get(k, 0) + v
            tot = s["totals"]
            for k in ("routes_held", "converged", "prefixes_sent", "prefixes_withdrawn", "nlri_rx", "withdrawn_rx",
                      "bytes_rx", "resets", "planned_resets", "looped_rx"):
                agg[k] += tot.get(k, 0) or 0
            cpu = s.get("node_cpu_pct")
            if cpu is not None:
                c.node_cpu.setdefault(a.node.name, []).append(cpu)
            nodes.append({"node": a.node.name, "routers": len(s.get("per_router", [])), "cpu_pct": cpu,
                          "temp_c": s.get("node_temp_c"), "send_lag_p99_ms": tot.get("send_lag_p99_ms")})
            for r in s.get("per_router", []):
                routers.append([r["name"], a.node.name, r["state"], r.get("held", 0), r.get("sent", 0), r.get("rx", 0)])
            for key, gen, kind, ts in s["samples"]["tx"]:
                c.tx[(key, gen, 1 if kind == 3 else kind)] = ts
            for key, gen, kind, ts in s["samples"]["rx"]:
                t_tx = c.tx.get((key, gen, kind))
                if t_tx:
                    lat.append((ts - t_tx) / 1e6)
        if len(c.tx) > 200_000:                              # bounded: keep the newest half
            for k in list(c.tx)[: len(c.tx) // 2]:
                del c.tx[k]
        prev, dt = c.prev, (t - c.prev["t_ms"]) / 1000 if c.prev else None
        rate = (lambda k: round((agg[k] - prev[k]) / dt, 1) if dt and dt > 0 else None)
        tick = {"type": "tick", "t_ms": t, "run": c.id, "state": c.state,
                "phase": {"idx": c.phase_idx, "type": c.phase_type, **c.phase_info},
                "sessions": agg["sessions"], "routes_held": agg["routes_held"], "converged": agg["converged"],
                "rates": {"sent_s": rate("prefixes_sent"), "rx_s": rate("nlri_rx"),
                          "withdrawn_sent_s": rate("prefixes_withdrawn"), "withdrawn_rx_s": rate("withdrawn_rx"),
                          "bytes_rx_s": rate("bytes_rx")},
                "latency_ms": {"p50": _pct(lat, 0.5), "p99": _pct(lat, 0.99), "n": len(lat)},
                "resets": agg["resets"], "planned_resets": agg["planned_resets"], "looped_rx": agg["looped_rx"],
                "nodes": nodes, "routers": sorted(routers), "dut_port": self._port_live(c, rate("bytes_rx")),
                "dut_load": c.dut_load or None, "dut_snmp": c.snmp_last or None}
        if c.dp_agents:
            try:
                tick["dataplane"] = await self._dp_live(c)
            except Exception as e:  # noqa: BLE001
                tick["dataplane"] = {"error": str(e)[:200]}
        if c.load_agents:
            try:
                tick["load"] = await self._load_live(c)
            except Exception as e:  # noqa: BLE001
                tick["load"] = {"error": str(e)[:200]}
        c.prev = {**agg, "t_ms": t}
        c.last = agg
        if agg["resets"] > (prev.get("resets", 0) if prev else 0):
            self._event("session", "warning", f"unexpected session resets: {agg['resets']}")
        tick["controller"] = self.health.snapshot()
        self.hub.publish(tick, data_t_ms=t)
        stored = {k: v for k, v in tick.items() if k != "routers"}   # per-router rows: live only (size)
        self.store.tick(c.id, t, stored)
        with open(c.dir / "live.jsonl", "a") as f:
            f.write(json.dumps(stored) + "\n")

    @staticmethod
    def _port_live(c: Ctx, bytes_rx_s: float | None) -> dict | None:
        """M9: DUT port and link use. Output in BGP Mb/s + ~6 % TCP/IP/Ethernet overhead."""
        pb = c.dut_info.get("port_before")
        speed = (pb or {}).get("speed_mbps") or c.dut_info.get("link_mbps")
        if not pb and not c.dut:
            return None
        mbps = (bytes_rx_s or 0) * 8 / 1e6 * 1.06
        return {"interface": (pb or {}).get("interface"), "speed_mbps": speed, "duplex": (pb or {}).get("duplex"),
                "up": (pb or {}).get("up"), "mbps": round(mbps, 2), "use_pct": round(100 * mbps / speed, 2) if speed else None,
                "errors": c.port_errors, "reported": bool(pb)}

    async def _snmp_start(self, c: Ctx, d, info: dict) -> None:
        """U5: check the agent answers before the run; a failure only skips the polling."""
        from tgen import snmp
        from .dutspec import snmp_community
        c.dut_info["snmp"] = {"host": info["snmp_host"], "port": info["snmp_port"]}
        comm = snmp_community(d)
        if not comm:
            self._event("dut", "warning", "SNMP polling skipped: no community (U5)")
            c.dut_info["snmp"]["error"] = "no community"
            return
        s = snmp.Session(info["snmp_host"], comm, port=info["snmp_port"])
        try:
            sysinfo = await asyncio.to_thread(s.system)
        except snmp.SnmpError as e:
            self._event("dut", "warning", f"SNMP polling skipped: {e}")
            c.dut_info["snmp"]["error"] = str(e)[:200]
            return
        c.snmp = s
        c.dut_info["snmp"]["system"] = {k: (v or "")[:200] if isinstance(v, str) else v for k, v in sysinfo.items()}
        self._event("dut", "info", f"SNMP v2c: {sysinfo.get('name')} — {(sysinfo.get('descr') or '').splitlines()[0][:120]}")

    async def _snmp_poll(self, c: Ctx) -> None:
        from tgen.snmp import SnmpError
        try:
            iface = c.dut_info.get("interface") or (c.dut_info.get("port_before") or {}).get("interface")
            rec = await asyncio.to_thread(c.snmp.poll, iface, c.snmp_peers or None)
        except SnmpError as e:
            rec = {"t": round(time.time(), 3), "errors": [str(e)[:200]]}
        with open(c.dir / "dut-snmp.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        bad = bool(rec.get("errors")) and rec.get("cpu_pct") is None and rec.get("if") is None
        if bad != c.snmp_failing:
            c.snmp_failing = bad
            self._event("dut", "warning" if bad else "info", ("SNMP poll failed: " + "; ".join(rec["errors"]))[:300]
                        if bad else "SNMP polling answers again")
        if not bad:
            c.snmp_last = {k: rec.get(k) for k in ("t", "cpu_pct", "free_mem_pct", "if", "bgp")}
            if not c.dut_load.get("src") == "ssh" and rec.get("free_mem_pct") is not None:
                c.dut_load = {"free_pct": rec["free_mem_pct"], "cpu_load": rec.get("cpu_pct"), "t": rec["t"], "src": "snmp"}

    async def _dut_poll(self, c: Ctx) -> None:
        guard = c.dut_info.get("min_free_mem_pct") or 0
        rec = await asyncio.to_thread(self._dut_poll_sync, c, guard)
        with open(c.dir / "dut-sessions.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        if "port_errors" in rec:
            if sum(rec["port_errors"].values()) > sum(c.port_errors.values()):
                self._event("dut", "warning", "new DUT port errors: " + ", ".join(f"{k} +{v}" for k, v in rec["port_errors"].items()))
            c.port_errors = rec["port_errors"]
        if rec.get("free_pct") is not None:
            c.dut_load = {"free_pct": rec["free_pct"], "cpu_load": rec.get("cpu_load"), "t": rec["t"], "src": "ssh"}
        free = rec.get("free_pct")
        if guard and free is not None and free < guard:
            self._event("guard", "error", f"DUT memory guard: {free} % free < {guard} %")
            await self.stop(c.id, f"DUT memory guard ({free} % free)")

    @staticmethod
    def _dut_poll_sync(c: Ctx, guard: float) -> dict:
        dut = c.dut
        rec: dict = {"t": round(time.time(), 3)}
        with c.dut_lock:
            try:
                dut.call_timeout = 15
                sess, est = dut.sessions()
                rec.update(established=est, raw=sess)
                if guard:
                    ld = dut.load()
                    rec.update(free_pct=ld.get("free_pct"), cpu_load=ld.get("cpu_load"))
                pb = c.dut_info.get("port_before")
                if pb:   # live port errors (M9): one `show interfaces X` per poll
                    from tgen.dut.cisco import interface_delta
                    pa = dut.interface_info(c.dut_info["ip"], pb["interface"])
                    rec["port_errors"] = interface_delta(pb, pa)
            except Exception as e:  # noqa: BLE001
                rec["error"] = str(e)[:300]
            finally:
                dut.call_timeout = None
        return rec

    # ------------------------------------------------------------------ finish
    async def _finish(self, c: Ctx, state: str, error: str | None) -> None:
        self._state("finishing")
        results = []
        if c.dp_agents:
            try:
                await self._dp_finish(c)
            except Exception as e:  # noqa: BLE001
                self._event("result", "warning", f"data-plane results: {e}")
        if c.load_agents:
            try:
                await self._load_finish(c)
            except Exception as e:  # noqa: BLE001
                self._event("result", "warning", f"full-load results: {e}")
        if c.clock["samples"]:
            await self._clock_sample(c, "end")
        if c.agents:
            # anything still running is stopped; results are collected from every agent that has one
            st = await each(c.agents, lambda a: a.status(), return_exceptions=True)
            if any(not isinstance(s, Exception) and s.get("state") in ("loaded", "running") for s in st):
                await each(c.agents, lambda a: a.stop(), return_exceptions=True)
            res = await each(c.agents, lambda a: a.result(), return_exceptions=True)
            for a, r in zip(c.agents, res):
                if isinstance(r, Exception):
                    self._event("result", "warning", f"no result from {a.node.name}: {r}")
                    continue
                # P7c: serialised and written off the event loop (the live view keeps its pace)
                await asyncio.to_thread(_write_json, c.dir / f"result-{a.node.name}.json", r)
                results.append(r)
            await each(c.agents, lambda a: a.delete(), return_exceptions=True)
        if c.dut:
            await asyncio.to_thread(self._dut_finish, c)
        summary = None
        if results and c.times.get("announce_at"):
            c.meta["timing"] = {"establish_at": c.times.get("establish_at"), "announce_at": c.times["announce_at"],
                                "withdraw_at": c.times.get("withdraw_at"), "end_at": c.times.get("end_at", now_ms()),
                                "dp_start_at": c.times.get("dp_start_at"), "dp_stop_at": c.times.get("dp_stop_at"),
                                "load_start_at": c.times.get("load_start_at"), "load_stop_at": c.times.get("load_stop_at")}
            c.meta["clock"] = c.clock
            (c.dir / "meta.json").write_text(json.dumps(c.meta))
            cpu = {n: _pct(v, 0.95) for n, v in c.node_cpu.items() if v}
            try:
                loop = asyncio.get_running_loop()
                summary = await loop.run_in_executor(self.pool, analyse, str(c.dir), cpu, c.dut_info,
                                                     self.health.run_max, state, self.store.phases(c.id),
                                                     self.store.events(c.id))
            except Exception as e:  # noqa: BLE001
                self._event("analysis", "error", f"analysis failed: {e}")
        if summary and summary.get("gate_ok") is False and state == "done":
            self._event("gate", "warning", "gate: " + "; ".join(g["name"] for g in summary["gate"] if g["passed"] is False))
        self.store.update_run(c.id, ended_ms=now_ms(), summary=summary or {}, error=error)
        self._state(state)

    async def _clock_sample(self, c: Ctx, when: str) -> None:
        """P7a (AC5): chrony and the measured offset of every agent's clock."""
        from .clock import measure
        try:
            s = await measure(self.agents())
        except Exception as e:  # noqa: BLE001
            self._event("clock", "warning", f"clock check ({when}) failed: {e}")
            return
        s["when"] = when
        c.clock["samples"].append(s)
        offs = [abs(r["offset_ms"]) for r in s["nodes"].values() if r.get("offset_ms") is not None]
        chron = [abs(r["chrony"]["system_offset_s"]) * 1000 for r in s["nodes"].values()
                 if (r.get("chrony") or {}).get("system_offset_s") is not None]
        self._event("clock", "info", f"clocks ({when}): offset to the controller max "
                    f"{max(offs, default=float('nan')):.3f} ms, chrony offset max "
                    + (f"{max(chron):.3f} ms" if chron else "n/a"))

    def _dut_finish(self, c: Ctx) -> None:
        with c.dut_lock:
            self._dut_finish_locked(c)

    def _dut_finish_locked(self, c: Ctx) -> None:
        dut = c.dut
        dut.call_timeout = None
        for name, fn in (("dut-bgp.log", dut.log), ("dut-resources-end.json", lambda: json.dumps(dut.resources()))):
            try:
                (c.dir / name).write_text(fn())
            except Exception as e:  # noqa: BLE001
                self.store.event(c.id, "dut", "warning", f"{name}: {e}")
        pb = c.dut_info.get("port_before")
        if pb:
            try:
                from tgen.dut.cisco import interface_delta
                pa = dut.interface_info(c.dut_info["ip"], pb["interface"])
                c.dut_info["port_after"] = pa
                c.dut_info["port_errors"] = interface_delta(pb, pa)
            except Exception as e:  # noqa: BLE001
                self.store.event(c.id, "dut", "warning", f"port counters after the run: {e}")
        if c.dut_info.get("dataplane"):
            try:
                done = dut.dataplane_restore(c.dut_info["dataplane"])
                self.store.event(c.id, "dut", "info", "DUT data-plane settings restored" + (": " + "; ".join(done) if done else ""))
                c.dut_info["dataplane"]["restored"] = True
            except Exception as e:  # noqa: BLE001
                self.store.event(c.id, "dut", "error", f"could not restore the DUT data-plane settings {c.dut_info['dataplane']}: {e}")
        if c.dut_info.get("configured") and not c.sc.dut.keep_config:
            try:
                dut.remove()
                self.store.event(c.id, "dut", "info", "DUT: tgen neighbours removed")
            except Exception as e:  # noqa: BLE001
                self.store.event(c.id, "dut", "error", f"could not remove the tgen neighbours from the DUT: {e}")
        self.store.update_run(c.id, dut={k: v for k, v in c.dut_info.items() if k != "resources"} |
                              {"resources": c.dut_info.get("resources")})

    async def regenerate(self, rid: str) -> dict:
        """X6: run the analysis again on a finished run's folder (same inputs as at the end of the run)."""
        r = self.store.run(rid)
        if not r or r["state"] in ("created", "preparing", "running", "finishing"):
            raise ValueError("run not finished")
        d = Path(r["dir"])
        if (d / "meta.json").exists() and json.loads((d / "meta.json").read_text()).get("run_type") == "traffic":
            old = json.loads((d / "report.json").read_text()) if (d / "report.json").exists() else {}
            loop = asyncio.get_running_loop()
            summary = await loop.run_in_executor(self.pool, analyse_traffic, str(d),
                                                 old.get("controller_health_max") or {}, r["state"])
            self.store.update_run(rid, summary=summary)
            self.store.event(rid, "analysis", "info", "report regenerated")
            return summary
        if not (d / "meta.json").exists() or not list(d.glob("result-*.json")):
            raise ValueError("this run has no results to analyse")
        old = json.loads((d / "report.json").read_text()) if (d / "report.json").exists() else {}
        summ = r.get("summary") or {}
        dut = old.get("dut") or r.get("dut") or {}
        cpu = old.get("cpu_node_p95") or summ.get("cpu_node_p95") or {}
        hm = old.get("controller_health_max") or summ.get("controller_health_max") or {}
        loop = asyncio.get_running_loop()
        summary = await loop.run_in_executor(self.pool, analyse, str(d), cpu, dut, hm, r["state"],
                                             self.store.phases(rid), self.store.events(rid))
        self.store.update_run(rid, summary=summary)
        self.store.event(rid, "analysis", "info", "report regenerated")
        return summary

    def delete_run(self, rid: str) -> bool:
        r = self.store.run(rid)
        if not r or r["state"] in ("created", "preparing", "running", "finishing"):
            return False
        shutil.rmtree(r["dir"], ignore_errors=True)
        self.store.delete_run(rid)
        return True


def make_plan(cfg: Settings, sc: Scenario, rid: str, dut_ip: str, asn: int, role: str, inv: dict | None = None,
              mrt_sel: dict | None = None):
    """Routers per node (CMNODE01 at weight 0.7); node, reserved, inventory and DUT addresses are skipped."""
    from tgen import inventory
    from tgen.planner import NodeSpec, Scenario as PlanScenario, build

    # a node whose traffic address is the DUT (BIRD stand-in on CMNODE06) gets no routers: the DUT
    # would see their sessions come from its own host, and BIRD rejects local neighbours
    nodes = [NodeSpec(n.name, n.weight, [1, 2, 3]) for n in cfg.nodes if n.traffic_ip != dut_ip]
    counts = None
    if sc.routers.per_node:                      # R1: the user's own split
        names = {n.name for n in nodes}
        bad = sorted(set(sc.routers.per_node) - names)
        if bad:
            raise ValueError(f"routers per node: {', '.join(bad)} is not a router node for this DUT")
        counts = [sc.routers.per_node.get(n.name, 0) for n in nodes]
    skip = [n.traffic_ip for n in cfg.nodes] + cfg.reserved_ips + inventory.reserved_ips(inv) + [dut_ip]
    ps = PlanScenario(run_id=rid, dut_ip=dut_ip, dut_asn=asn, role=role, routers_total=sc.routers.total,
                      prefixes_per_router=sc.routers.prefixes, seed=sc.routers.seed,
                      per_update=sc.routers.per_update, hold_time=sc.routers.hold_time, skip_ips=skip,
                      counts=counts)
    if mrt_sel:   # P6f: router k gets the prefixes of the k-th chosen peer
        ps.prefix_lists = mrt_sel["prefixes"]
        ps.sources = [f"AS{r['asn']} {r['ip']}" for r in mrt_sel["routers"]]
    plans, meta = build(ps, nodes)
    if mrt_sel:
        meta["mrt"] = {k: mrt_sel[k] for k in ("id", "name", "stats", "exclude")} | {
            "routers": mrt_sel["routers"]}
    return plans, meta


# ---------------------------------------------------------------------- analysis (separate process)
def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data))


def _packages() -> dict:
    """P7c: the software versions of this run, in the report (docs/12 §2)."""
    try:
        from .versions import installed
        return installed()
    except Exception:  # noqa: BLE001
        return {}


def analyse_traffic(rdir: str, health_max: dict, state: str) -> dict:
    """Traffic run (P6c): report.json and summary.txt with AC2 / AC3; returns the stored summary."""
    d = Path(rdir)
    rep = traffic_report(d, health_max, state)
    rep["version"] = {"controller": __version__, "packages": _packages()}
    (d / "report.json").write_text(json.dumps(rep, indent=1))
    (d / "summary.txt").write_text(traffic_summary_text(rep))
    t = rep["totals"]
    # steady parts (after the ramp-up) on both sides, so the two numbers compare
    tx = t["tx_l2_mbps_steady"] if t.get("tx_l2_mbps_steady") is not None else t["tx_l2_mbps"]
    return {"run_type": "traffic", "tx_l2_mbps": tx, "rx_l2_mbps": t["rx_l2_mbps_steady"],
            "rx_l2_mbps_best_10min": t["rx_l2_mbps_best_10min"], "loss_pct": t["loss_pct"],
            "latency_p99_us": ((rep.get("sink") or {}).get("latency_us") or {}).get("p99"),
            "gate": rep["gate"], "gate_ok": all(x["passed"] is not False for x in rep["gate"]),
            "controller_health_max": health_max, "cpu_node_p95": rep["cpu_node_p95"]}


def analyse(rdir: str, cpu: dict, dut_info: dict, health_max: dict, state: str,
            phases: list | None = None, events: list | None = None) -> dict:
    """tools/tgen/analyze.py on the run folder -> report.json, summary.txt; returns the stored summary."""
    from tgen.analyze import analyze, attribute_detail, gate

    d = Path(rdir)
    meta = json.loads((d / "meta.json").read_text())
    results = [json.loads(p.read_text()) for p in sorted(d.glob("result-*.json"))]
    rep = analyze(meta, results)
    role = meta["scenario"]["role"]
    reference = dut_info.get("adapter") in (None, "bird-ssh") and not dut_info.get("profile")
    rep["cpu_node_p95"] = cpu
    rep["dut"] = {k: v for k, v in dut_info.items() if k not in ("resources",)}
    rep["controller_health_max"] = health_max
    rep["version"] = {"controller": __version__, "agents": sorted({r.get("version") for r in results}),
                      "packages": _packages()}
    g = gate(rep, cpu, role=role, reference_dut=reference)
    rep["gate"] = [{"name": n, "passed": p, "detail": det} for n, p, det in g]
    do = rep.get("dut_output") or {}
    if do.get("payload_mbps") is not None and dut_info.get("link_mbps"):
        do["link_use_pct"] = round(100 * do["payload_mbps"] * 1.06 / dut_info["link_mbps"], 2)

    def jl(name: str) -> list:
        f = d / name
        return [json.loads(x) for x in f.read_text().splitlines() if x.strip()] if f.exists() else []
    snmp_rows = jl("dut-snmp.jsonl")
    if snmp_rows:   # U5 summary
        # a poll that got no answer still carries "if": None, so test the values, not the keys
        ok = [r for r in snmp_rows if r.get("cpu_pct") is not None or r.get("if") is not None]

        def col(f):
            return [v for v in (f(r) for r in ok) if v is not None]
        cpu_, mem_ = col(lambda r: r.get("cpu_pct")), col(lambda r: r.get("free_mem_pct"))
        inm = col(lambda r: (r.get("if") or {}).get("in_mbps"))
        upd = col(lambda r: (r.get("bgp") or {}).get("in_updates_s"))
        last_if = next((r["if"] for r in reversed(ok) if r.get("if")), None) or {}
        rep["dut_snmp"] = {"polls": len(snmp_rows), "answered": len(ok), "cpu_max": max(cpu_, default=None),
                           "free_mem_min": min(mem_, default=None), "in_mbps_max": max(inm, default=None),
                           "in_updates_s_max": max(upd, default=None), "interface": last_if.get("name"),
                           "in_err_end": last_if.get("in_err"), "discards_end": last_if.get("discards")}
    try:   # DUT log events (P5): parsed, aligned, evaluated -> dut-events.json, an INFO row, F9
        from tgen.dutlog import evaluate, gate_line
        rep["dut_log"] = evaluate(d, meta, results, phases or [], jl("live.jsonl"), adapter=dut_info.get("adapter"))
        n, p_, det = gate_line(rep["dut_log"])
        rep["gate"].append({"name": n, "passed": p_, "detail": det})
    except Exception as e:  # noqa: BLE001
        (d / "dutlog-error.txt").write_text(f"{e.__class__.__name__}: {e}\n")
    dp_fig = None
    if meta.get("dataplane") and list(d.glob("traffic-sink-*.json")):   # P6d: data plane + F11
        try:
            rep["dataplane"] = dataplane_report(d, meta, phases or [])
            dp_fig = rep["dataplane"].pop("figure")
            rep["gate"] += dataplane_gate(rep["dataplane"])
        except Exception as e:  # noqa: BLE001
            (d / "f11-error.txt").write_text(f"{e.__class__.__name__}: {e}\n")
    if meta.get("load") and list(d.glob("load-s*.json")):   # P7a: full-load traffic beside the run
        try:
            rep["load"] = load_report(d, meta, health_max, state)
            rep["gate"] += [dict(g, name="full load: " + g["name"]) for g in rep["load"]["gate"] if g["name"].startswith("AC2")]
        except Exception as e:  # noqa: BLE001
            (d / "load-error.txt").write_text(f"{e.__class__.__name__}: {e}\n")
    try:   # P7a: AC1-AC6 on this run
        from .acceptance import acceptance
        rep["clock"] = meta.get("clock")
        rep["acceptance"] = acceptance(rep, meta, results, health_max)
    except Exception as e:  # noqa: BLE001
        (d / "acceptance-error.txt").write_text(f"{e.__class__.__name__}: {e}\n")
    (d / "report.json").write_text(json.dumps(rep, indent=1))
    try:   # figures F1-F12 for the report page (P4); a failure here never loses the report
        from tgen.figures import build
        figs = build(meta, results, jl("live.jsonl"), jl("dut-sessions.jsonl"), phases or [], events or [], snmp_rows)
        figs["f12"]["node_cpu_p95"] = cpu
        de = d / "dut-events.json"
        if de.exists():   # F9 DUT log lane: t (aligned), router, event, severity, detail
            dl = json.loads(de.read_text())
            evs = [[e[0], e[1], e[2], e[4], e[3]] for e in dl["events_list"] if e[0] is not None]
            if len(evs) > 600:   # keep every warning and error, thin the info lines
                bad = [e for e in evs if e[3] != "info"][:600]
                info = [e for e in evs if e[3] == "info"]
                evs = sorted(bad + info[::max(1, len(info) // max(1, 600 - len(bad)))][:600 - len(bad)])
            figs["f9"]["dut_log"] = evs
            figs["f9"]["dut_log_platform"] = dl.get("platform")
            figs["f9"]["dut_log_offset_s"] = dl.get("offset_s")
        if dp_fig:
            figs["f11"] = dp_fig
        (d / "figures.json").write_text(json.dumps(figs, separators=(",", ":")))
    except Exception as e:  # noqa: BLE001
        (d / "figures-error.txt").write_text(f"{e.__class__.__name__}: {e}\n")
    s, cv, la = rep["sessions"], rep["convergence"], rep["latency_announce_ms"]
    lines = [f"run {meta['run_id']}: {len(meta['routers'])} routers, role {role}, DUT {dut_info.get('label')} "
             f"{dut_info.get('ip')} ({state})",
             f"sessions      : {s['established']}/{s['configured']} Established, resets {s['resets']}",
             f"convergence   : initial {cv['initial_s']:.1f} s" if cv["initial_s"] else
             f"convergence   : NOT reached ({cv['receivers_converged']}/{cv['receivers']})",
             f"latency ann.  : p50 {la['p50'] or 0:.0f} ms, p99 {la['p99'] or 0:.0f} ms (n={la['n']})",
             f"DUT output    : {do.get('prefixes_per_s') or 0:,.0f} prefixes/s",
             f"correctness   : missing {rep['correctness']['missing_routes']:,}, extra "
             f"{rep['correctness']['extra_routes']:,} ({attribute_detail(rep, role)})",
             f"controller    : API p95 max {health_max.get('api_p95_ms')} ms, live delay max "
             f"{health_max.get('ws_delay_ms')} ms, loop lag max {health_max.get('loop_lag_ms')} ms", "", "gate:"]
    lines += [f"  {'INFO' if x['passed'] is None else 'PASS' if x['passed'] else 'FAIL'}  {x['name']}: {x['detail']}"
              for x in rep["gate"]]
    (d / "summary.txt").write_text("\n".join(lines) + "\n")
    return {"sessions": f"{s['established']}/{s['configured']}", "initial_convergence_s": cv["initial_s"],
            "latency_p50_ms": la["p50"], "latency_p99_ms": la["p99"],
            "dut_output_prefixes_s": do.get("prefixes_per_s"), "missing": rep["correctness"]["missing_routes"],
            "resets": s["resets"], "gate": rep["gate"], "gate_ok": all(x["passed"] is not False for x in rep["gate"]),
            "controller_health_max": health_max, "cpu_node_p95": cpu,
            "dataplane": ({"loss_pct": rep["dataplane"]["loss_pct"], "rx_l2_mbps": rep["dataplane"]["rx_l2_mbps"],
                           "blackhole_max_s": max((e["blackhole_max_s"] or 0 for e in rep["dataplane"]["f11"]["events"]),
                                                  default=None)} if rep.get("dataplane") else None),
            "load": ({k: rep["load"]["totals"].get(k) for k in ("rx_l2_mbps_steady", "rx_l2_mbps_best_10min", "loss_pct")}
                     if rep.get("load") else None),
            "acceptance": [[a["ac"], a["passed"]] for a in rep.get("acceptance", [])]}


def dataplane_report(d: Path, meta: dict, phases: list) -> dict:
    """P6d: offered/delivered totals per sender and sink, and F11 per event and group."""
    from tgen.f11 import evaluate
    dp = meta["dataplane"]
    sinks = {p.stem.removeprefix("traffic-sink-"): json.loads(p.read_text()) for p in sorted(d.glob("traffic-sink-*.json"))}
    sends = {p.stem.removeprefix("traffic-send-"): json.loads(p.read_text()) for p in sorted(d.glob("traffic-send-*.json"))}
    sent = sum(r.get("frames", 0) for r in sends.values())
    got = sum(r.get("frames", 0) for r in sinks.values())
    start = dp.get("start_at") or meta["timing"].get("dp_start_at")
    stop = dp.get("stop_at") or meta["timing"].get("dp_stop_at") or meta["timing"]["end_at"]
    f11 = evaluate(sinks, phases, meta["routers"], start, stop, settle_s=1.0, fig_t0_ms=meta["timing"]["establish_at"])
    f11["figure"]["rows"] = [[e["t_s"], e["kind"], g["router"], g["blackhole_s"], g["convergence_s"],
                              g["loss_convergence_s"], g["baseline_pps"], g["recovered"]]
                             for e in f11["events"] for g in e["groups"]][:200]
    lat = [r.get("latency_us") or {} for r in sinks.values()]
    return {"rate_mbps": dp.get("rate_mbps"), "size": dp.get("size"), "senders": dp.get("senders"),
            "sinks": dp.get("sinks"), "destinations": dp.get("destinations"),
            "duration_s": round((stop - start) / 1000, 1) if start else None,
            "sent": sent, "received": got, "lost": max(0, sent - got),
            "loss_pct": round(100 * max(0, sent - got) / sent, 4) if sent else None,
            "tx_l2_mbps": round(sum(r.get("l2_mbps", 0) for r in sends.values()), 1),
            "rx_l2_mbps": round(sum(r.get("l2_mbps", 0) for r in sinks.values()), 1),
            "latency_p99_us_max": max((x.get("p99") for x in lat if x.get("p99") is not None), default=None),
            "reordered": sum(r.get("reordered", 0) or 0 for r in sinks.values()),
            "per_node": [{"node": n, "sent": (sends.get(n) or {}).get("frames"), "received": sinks[n].get("frames"),
                          "cpu_send_p95": (sends.get(n) or {}).get("cpu_p95"), "cpu_sink_p95": sinks[n].get("cpu_p95"),
                          "error": (sends.get(n) or {}).get("error")} for n in sinks],
            "f11": {k: v for k, v in f11.items() if k != "figure"}, "figure": f11["figure"]}


def dataplane_gate(dp: dict) -> list[dict]:
    """INFO rows (doc 11 §2.4): the data plane overall, and each flap / withdraw."""
    rows = [{"name": "data plane", "passed": None,
             "detail": f"{dp['sent']:,} frames sent, {dp['received']:,} delivered, {dp['lost']:,} lost "
                       f"({dp['loss_pct']} %), incl. the blackholes below"}]
    for e in dp["f11"]["events"]:
        who = ", ".join(e["routers"]) if e["routers"] else "all routers"
        nr = f"; not recovered: {', '.join(e['not_recovered'])}" if e["not_recovered"] else ""
        rows.append({"name": f"F11 {e['kind']} at {e['t_s']:.0f} s ({who})", "passed": None,
                     "detail": f"blackhole max {e['blackhole_max_s']} s, convergence max "
                               f"{'not reached' if e['convergence_max_s'] is None else str(e['convergence_max_s']) + ' s'}, "
                               f"loss-derived max {e['loss_convergence_max_s']} s{nr}; other groups lost "
                               f"{e['collateral_lost']:,} frames"})
    f = dp["f11"]
    if f.get("delivered_elsewhere") or f.get("unknown_groups"):
        parts = [f"{r} {n:,}" for r, n in sorted(f.get("delivered_elsewhere", {}).items())]
        parts += [f"unknown group {r} {n:,}" for r, n in sorted(f.get("unknown_groups", {}).items())]
        rows.append({"name": "data plane: frames on the wrong node", "passed": None,
                     "detail": "not counted for F11: " + ", ".join(parts)[:400]})
    if any(n.get("error") for n in dp["per_node"]):
        rows.append({"name": "data-plane senders", "passed": False,
                     "detail": "; ".join(f"{n['node']}: {n['error']}" for n in dp["per_node"] if n.get("error"))})
    return rows
