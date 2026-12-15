# SPDX-License-Identifier: MIT
"""Advisor (P7f, docs/14): an offline RFC 2544 sweep on the Traffic tab.

The user picks one or two traffic settings to vary (frame size, flows, protocol mix, address
selection, DSCP, shape) and the values to try. For every combination (a "profile") the Advisor
searches for the highest rate the DUT carries without loss, the RFC 2544 §26.1 binary search:

  trial at the top rate -> passes: done;  else halve the interval until it is narrower than the
  resolution. The throughput is the highest rate that passed.

Each trial is an ordinary traffic run (it is in History with its own report). Nothing leaves
the lab: the advice is computed here, from the measured throughputs, by fixed rules.
"""
from __future__ import annotations

import asyncio
import json
import math
import statistics
import time
from pathlib import Path

from .scenario import Scenario, Traffic
from .store import now_ms

PARAMS = ("size", "flows", "mix", "addr", "dscp", "shape")
MAX_PROFILES = 24
TRIAL_OVERHEAD_S = 12.0      # load, start lead, sink tail, results and analysis of one traffic run
GEN_SHORTFALL = 0.97         # senders below 97 % of the offered L2 rate: the generator, not the DUT, limited it


class AdvisorError(RuntimeError):
    pass


# ---------------------------------------------------------------------------- pure helpers
def apply_value(base: dict, param: str, value: str) -> dict:
    """One profile value into a traffic dict (the form's model); ValueError when it does not parse."""
    v = str(value).strip()
    t = dict(base)
    if param == "size":
        if v.lower() == "imix":
            t["size"] = "imix"
        elif v.isdigit() or (v.count("-") == 1 and all(x.strip().isdigit() for x in v.split("-"))):
            t["size"] = v.replace(" ", "")
        else:
            raise ValueError(f"size: {v!r} (imix, 64 or 64-1518)")
    elif param == "flows":
        t["flows"] = int(v)
    elif param == "mix":
        parts = [int(x) for x in v.replace(" ", "").split("/")]
        if len(parts) != 3:
            raise ValueError(f"mix: {v!r} (TCP/UDP/ICMP, e.g. 60/35/5)")
        t["mix"] = parts
    elif param == "addr":
        if v not in ("random", "seq"):
            raise ValueError(f"addr: {v!r} (random or seq)")
        t["addr"] = v
    elif param == "dscp":
        t["dscp"] = int(v)
    elif param == "shape":
        t["shape"] = v
    else:
        raise ValueError(f"unknown setting {param!r}")
    return t


def profiles(dims: list[dict]) -> list[dict]:
    """Every combination of the dimensions' values: [{"values": {param: value}}]."""
    out = [{}]
    for d in dims:
        out = [dict(p, **{d["param"]: v}) for p in out for v in d["values"]]
    return [{"values": p} for p in out]


def label(values: dict) -> str:
    names = {"size": "size", "flows": "flows", "mix": "TCP/UDP/ICMP", "addr": "addresses", "dscp": "DSCP", "shape": "shape"}
    return " · ".join(f"{names[k]} {v}" for k, v in values.items()) or "base"


def l2_share(size: str) -> float | None:
    """L2 / L1 of a size setting (preamble, SFD and IFG are 20 B per frame)."""
    if size == "imix":
        m = (7 * 64 + 4 * 594 + 1518) / 12
    elif "-" in size:
        a, b = (int(x) for x in size.split("-"))
        m = (a + b) / 2
    elif size.isdigit():
        m = int(size)
    else:
        return None
    return m / (m + 20)


def trials_per_profile(res_pct: float) -> int:
    """The top-rate trial plus the halvings until the interval is below the resolution."""
    return 1 + max(1, math.ceil(math.log2(100.0 / max(res_pct, 0.1))))


def estimate_s(n_profiles: int, search: dict) -> int:
    per_trial = search["trial_s"] + search["ramp_s"] + TRIAL_OVERHEAD_S + search["pause_s"]
    return round(n_profiles * trials_per_profile(search["resolution_pct"]) * per_trial)


def sink_drops(rep: dict) -> int:
    """Frames the sink itself lost (its ring, the kernel's backlog, the NIC), not the DUT."""
    sk = rep.get("sink") or {}
    n = int(sk.get("ring_drops") or 0)
    rp = sk.get("rx_path") or {}
    n += sum(int(x.get("dropped") or 0) for x in rp.get("softnet") or [])
    for k, v in (rp.get("nic") or {}).items():
        if isinstance(v, (int, float)) and ("drop" in k or "missed" in k) and k.startswith("rx"):
            n += int(v)
    return n


def judge(rep: dict | None, run: dict, rate: float, loss_thr: float, tr: dict) -> dict:
    """One trial's verdict from its run and report."""
    row = {"run": run["id"], "rate_mbps": rate, "state": run["state"], "passed": False}
    if run["state"] != "done" or not rep:
        row["error"] = (run.get("error") or run["state"])[:200]
        return row
    tot = rep.get("totals") or {}
    sent, lost = tot.get("sent") or 0, tot.get("lost")
    errs = [n["error"] for n in rep.get("per_node", []) if n.get("error")]
    row.update(sent=sent, lost=lost, loss_pct=tot.get("loss_pct"), tx_l2_mbps=tot.get("tx_l2_mbps_steady"),
               rx_l2_mbps=tot.get("rx_l2_mbps_steady"), kpps=rep.get("sink_kpps_steady"),
               latency_us=((rep.get("sink") or {}).get("latency_us") or None), sink_drops=sink_drops(rep))
    if errs:
        row["error"] = "; ".join(errs)[:200]
        return row
    if lost is None or not sent:
        row["error"] = "no loss figure (the sweep needs a sink)"
        return row
    row["measured"] = True
    row["passed"] = lost == 0 if loss_thr <= 0 else 100.0 * lost / sent <= loss_thr
    share = l2_share(tr.get("size", "imix")) if tr.get("mode", "ip") == "ip" and tr.get("shape", "constant") == "constant" else None
    if share and row["tx_l2_mbps"] is not None:
        row["gen_limited"] = row["tx_l2_mbps"] < GEN_SHORTFALL * rate * share
    row["sink_limited"] = not row["passed"] and row["sink_drops"] > 0
    return row


def next_rate(p: dict, top: float, res: float, floor: float) -> float | None:
    """RFC 2544 binary search: the next trial rate of a profile, or None when it is decided."""
    tr = [t for t in p["trials"] if t.get("measured")]
    if not tr:
        return top
    passed = [t["rate_mbps"] for t in tr if t["passed"]]
    failed = [t["rate_mbps"] for t in tr if not t["passed"]]
    lo = max(passed, default=0.0)
    hi = min((f for f in failed if f > lo), default=None)
    if hi is None:                       # the top rate passed
        return None
    if hi - lo <= res:
        return None
    mid = (lo + hi) / 2
    if mid < floor:
        return None
    return round(mid, 1)


def advise(doc: dict) -> dict:
    """Best and worst profile, and the advice lines ({k, v}: the web page translates them)."""
    top = doc["search"]["max_mbps"]
    ps = [p for p in doc["profiles"] if p["state"] == "done"]
    out: dict = {"best": None, "worst": None, "advice": []}
    if not ps:
        return out
    adv = out["advice"]
    rank = sorted(range(len(doc["profiles"])), key=lambda i: (
        -(doc["profiles"][i].get("throughput_mbps") or 0), (doc["profiles"][i].get("p99_us") or 1e12)))
    rank = [i for i in rank if doc["profiles"][i]["state"] == "done"]
    out["best"], out["worst"] = rank[0], rank[-1]
    b, w = doc["profiles"][rank[0]], doc["profiles"][rank[-1]]
    if not b.get("throughput_mbps"):
        adv.append({"k": "none", "v": {"floor": doc["search"]["min_mbps"]}})
        return out
    adv.append({"k": "best", "v": {"p": b["label"], "mbps": b["throughput_mbps"], "kpps": b.get("kpps")}, "i": [rank[0]]})
    if len({p.get("throughput_mbps") for p in ps}) == 1:
        out["worst"] = None          # all equal: no worst profile (the best is the lowest p99 latency)
    if out["worst"] is not None and len(ps) > 1:
        adv.append({"k": "worst", "v": {"p": w["label"], "mbps": w.get("throughput_mbps") or 0, "kpps": w.get("kpps")},
                    "i": [rank[-1]]})
    # a profile the senders could not drive is only a lower bound for the DUT: the comparisons
    # below use the profiles where the DUT, not the generator, set the limit
    dut = [p for p in ps if not p.get("gen_limited")]
    if w.get("gen_limited") and len(ps) > 1:
        adv.append({"k": "gen_worst", "v": {"p": w["label"]}, "i": [rank[-1]]})
    wd = min(dut, key=lambda p: p.get("throughput_mbps") or 0, default=None)
    if all(p.get("at_top") for p in dut) and dut:
        adv.append({"k": "all_top", "v": {"mbps": top}})
    elif len(dut) > 1 and wd and (wd.get("throughput_mbps") or 0) < 0.9 * b["throughput_mbps"]:
        adv.append({"k": "spread", "v": {"pct": round(100 * (wd.get("throughput_mbps") or 0) / b["throughput_mbps"])}})

    def means(param: str) -> dict:
        by: dict = {}
        for p in dut:
            if param in p["values"]:
                by.setdefault(p["values"][param], []).append(p.get("throughput_mbps") or 0)
        return {k: statistics.fmean(v) for k, v in by.items()}

    params = [d["param"] for d in doc["dims"]]
    if "size" in params:
        lim = [p.get("kpps") for p in dut if not p.get("at_top") and p.get("kpps")]
        if len(lim) >= 2:
            med = statistics.median(lim)
            if all(abs(x - med) <= 0.15 * med for x in lim):
                adv.append({"k": "pps_limit", "v": {"kpps": round(med, 1)}})
        m = means("size")
        small = [k for k in m if k.isdigit() and int(k) <= 128]
        if small and len(m) > 1 and max(m.values()) > 0 and min(m[k] for k in small) < 0.9 * max(m.values()):
            adv.append({"k": "small_frames", "v": {}})
    if "flows" in params:
        m = means("flows")
        if len(m) >= 2:
            lo_f, hi_f = min(m, key=lambda k: int(k)), max(m, key=lambda k: int(k))
            best_f = max(m, key=lambda k: m[k])
            if m[lo_f] < 0.8 * m[best_f]:
                adv.append({"k": "few_flows", "v": {"lo": lo_f, "best": best_f}})
            if m[hi_f] < 0.8 * m[best_f]:
                adv.append({"k": "many_flows", "v": {"hi": hi_f, "best": best_f}})
    for param, key in (("shape", "bursts"), ("dscp", "dscp"), ("addr", "addr"), ("mix", "mix")):
        if param in params:
            m = means(param)
            if len(m) >= 2 and max(m.values()) > 0 and min(m.values()) < 0.9 * max(m.values()):
                adv.append({"k": key, "v": {"best": max(m, key=lambda k: m[k]), "worst": min(m, key=lambda k: m[k])}})
    for flag in ("gen_limited", "sink_limited"):
        idx = [i for i, p in enumerate(doc["profiles"]) if p["state"] == "done" and p.get(flag)]
        if idx:
            adv.append({"k": flag, "v": {"p": ", ".join(doc["profiles"][i]["label"] for i in idx)}, "i": idx})
    adv.append({"k": "fair", "v": {}})
    return out


# ---------------------------------------------------------------------------- the runner
class AdvisorRunner:
    def __init__(self, engine, store, hub):
        self.engine, self.store, self.hub = engine, store, hub
        self.doc: dict | None = None
        self.task: asyncio.Task | None = None
        self.stop_flag = asyncio.Event()

    def active(self) -> bool:
        return bool(self.task and not self.task.done())

    @staticmethod
    def plan(base: dict, dims: list[dict], search: dict) -> dict:
        """Checks the request and lists the profiles; raises AdvisorError with a clear message."""
        if not 1 <= len(dims) <= 2:
            raise AdvisorError("choose one or two settings to vary")
        if len({d["param"] for d in dims}) != len(dims):
            raise AdvisorError("the two settings must differ")
        for d in dims:
            if d["param"] not in PARAMS:
                raise AdvisorError(f"unknown setting {d['param']}")
            d["values"] = list(dict.fromkeys(str(v).strip() for v in d["values"] if str(v).strip()))
            if not d["values"]:
                raise AdvisorError(f"{d['param']}: no values")
        if base.get("mode", "ip") == "bgp" and any(d["param"] in ("size", "mix") for d in dims):
            raise AdvisorError("BGP stateless traffic has no packet size or protocol mix to vary")
        if not base.get("sink"):
            raise AdvisorError("the sweep needs a sink: loss is measured there")
        ps = profiles(dims)
        if len(ps) > MAX_PROFILES:
            raise AdvisorError(f"{len(ps)} profiles; at most {MAX_PROFILES}")
        if search["min_mbps"] >= search["max_mbps"]:
            raise AdvisorError("the lowest rate must be below the top rate")
        for p in ps:
            t = dict(base, rate_mbps=search["max_mbps"], rate_kpps=None, duration_s=search["trial_s"], ramp_up_s=search["ramp_s"])
            for k, v in p["values"].items():
                try:
                    t = apply_value(t, k, v)
                except ValueError as e:
                    raise AdvisorError(str(e)) from e
            try:
                p["traffic"] = Traffic.model_validate(t).model_dump()
            except ValueError as e:
                raise AdvisorError(f"{label(p['values'])}: {e}") from e
            p["label"] = label(p["values"])
        return {"profiles": ps, "trials_max": len(ps) * trials_per_profile(search["resolution_pct"]),
                "estimate_s": estimate_s(len(ps), search)}

    async def start(self, name: str, base: dict, dims: list[dict], search: dict) -> str:
        if self.active():
            raise AdvisorError(f"sweep {self.doc['id']} is running")
        if self.engine.owner:
            raise AdvisorError(f"test scheme {self.engine.owner} is running")
        if self.engine.task and not self.engine.task.done():
            raise AdvisorError(f"run {self.engine.ctx.id} is active")
        pl = self.plan(base, dims, search)
        # the same static checks a single run gets (sink, subnets, per-node cap at the top rate)
        try:
            self.engine.check_limits(Scenario.model_validate({"run_type": "traffic", "traffic": pl["profiles"][0]["traffic"]}))
        except Exception as e:  # noqa: BLE001  (LimitError)
            raise AdvisorError(str(e)) from e
        aid = time.strftime("a-%Y%m%d-%H%M%S")
        for p in pl["profiles"]:
            p.update(state="waiting", trials=[], throughput_mbps=None)
        self.doc = {"id": aid, "name": name or "advisor", "state": "running", "created_ms": now_ms(), "ended_ms": None,
                    "base": base, "dims": dims, "search": search, "profiles": pl["profiles"],
                    "trials_max": pl["trials_max"], "estimate_s": pl["estimate_s"], "current": None,
                    "runs": [], "error": None}
        self.stop_flag = asyncio.Event()
        self.engine.owner = aid
        self._save()
        self.task = asyncio.create_task(self._main())
        return aid

    async def stop(self) -> bool:
        if not self.active():
            return False
        self.stop_flag.set()
        e = self.engine
        if e.ctx and e.task and not e.task.done():
            await e.stop(e.ctx.id, "advisor sweep stopped by the user")
        return True

    # ------------------------------------------------------------------ internals
    def _remaining(self) -> int:
        d = self.doc
        if d["state"] != "running":
            return 0
        s = d["search"]
        per = s["trial_s"] + s["ramp_s"] + TRIAL_OVERHEAD_S + s["pause_s"]
        n = trials_per_profile(s["resolution_pct"])
        left = 0
        for p in d["profiles"]:
            if p["state"] == "waiting":
                left += n
            elif p["state"] == "running":
                left += max(1, n - len(p["trials"]))
        return round(left * per)

    def _save(self) -> None:
        d = self.doc
        d.update(advise(d))
        d["remaining_s"] = self._remaining()
        self.store.save_sweep(d["id"], d["state"], d["created_ms"], d)
        self.hub.publish({"type": "advisor", "sweep": d})

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.stop_flag.wait(), timeout=max(0.0, s))
        except asyncio.TimeoutError:
            pass

    async def _trial(self, i: int, p: dict, rate: float) -> dict:
        tr = dict(p["traffic"], rate_mbps=rate, rate_kpps=None)
        sc = Scenario.model_validate({"name": f"{self.doc['id']} P{i + 1} {rate:g}M", "run_type": "traffic", "traffic": tr})
        try:
            rid = await self.engine.start(sc, owner=self.doc["id"])
        except Exception as e:  # noqa: BLE001  (LimitError, Busy)
            return {"run": None, "rate_mbps": rate, "state": "failed", "passed": False, "error": str(e)[:200]}
        self.doc["runs"].append(rid)
        self.doc["current"] = {"profile": i, "rate_mbps": rate, "run": rid, "since_ms": now_ms()}
        self._save()
        await asyncio.shield(self.engine.task)
        run = self.store.run(rid)
        f = Path(run["dir"]) / "report.json"
        rep = json.loads(f.read_text()) if f.exists() else None
        return judge(rep, run, rate, self.doc["search"]["loss_pct"], tr)

    def _finish_profile(self, p: dict) -> None:
        tr = p["trials"]
        ok = [t for t in tr if t.get("measured") and t["passed"]]
        best = max(ok, key=lambda t: t["rate_mbps"], default=None)
        top = self.doc["search"]["max_mbps"]
        p["throughput_mbps"] = best["rate_mbps"] if best else 0.0
        p["at_top"] = bool(best and best["rate_mbps"] >= top)
        if best:
            share = l2_share(p["traffic"].get("size", "imix")) if p["traffic"].get("mode", "ip") == "ip" else None
            if best.get("gen_limited") and share and best.get("tx_l2_mbps"):
                # the senders fell short: what was really offered (and carried) is the figure, not the setting
                p["throughput_mbps"] = round(best["tx_l2_mbps"] / share, 1)
                p["at_top"] = False
            p["l2_mbps"] = round(p["throughput_mbps"] * share, 1) if share else best.get("rx_l2_mbps")
            p["kpps"] = best.get("kpps")
            lat = best.get("latency_us") or {}
            p["p50_us"], p["p99_us"] = lat.get("p50"), lat.get("p99")
        p["gen_limited"] = any(t.get("gen_limited") for t in tr)
        p["sink_limited"] = any(t.get("sink_limited") for t in tr)
        p["errors"] = [t["error"] for t in tr if t.get("error")][:3]
        p["state"] = "done" if any(t.get("measured") for t in tr) else "failed"

    async def _main(self) -> None:
        d, s = self.doc, self.doc["search"]
        res = s["max_mbps"] * s["resolution_pct"] / 100.0
        try:
            for i, p in enumerate(d["profiles"]):
                if self.stop_flag.is_set():
                    break
                p["state"] = "running"
                self._save()
                fails = 0
                while not self.stop_flag.is_set():
                    rate = next_rate(p, s["max_mbps"], res, s["min_mbps"])
                    if rate is None:
                        break
                    t = await self._trial(i, p, rate)
                    if self.stop_flag.is_set() and t.get("state") == "stopped":
                        break
                    p["trials"].append(t)
                    fails = 0 if t.get("measured") else fails + 1
                    self._save()
                    if fails >= 2:             # the run itself fails (not loss): give this profile up
                        break
                    await self._sleep(s["pause_s"])
                if self.stop_flag.is_set():
                    p["state"] = "skipped"
                    break
                self._finish_profile(p)
                self._save()
            d["state"] = "stopped" if self.stop_flag.is_set() else "done"
        except Exception as e:  # noqa: BLE001
            d["state"], d["error"] = "failed", f"{e.__class__.__name__}: {e}"
        finally:
            for p in d["profiles"]:
                if p["state"] in ("waiting", "running"):
                    p["state"] = "skipped"
            d["current"], d["ended_ms"] = None, now_ms()
            self.engine.owner = None
            self._save()
