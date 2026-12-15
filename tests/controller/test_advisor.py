# SPDX-License-Identifier: MIT
"""Advisor sweep (P7f, docs/14): profile parsing, the RFC 2544 binary search, the advice rules,
and the runner against a model DUT that forwards at most 200 kpps.
  python3 -m pytest tests/controller/test_advisor.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "controller"))
from tgen_controller.advisor import (AdvisorError, AdvisorRunner, apply_value, judge, l2_share,  # noqa: E402
                                     next_rate, profiles)
from tgen_controller.scenario import Traffic  # noqa: E402
from tgen_controller.store import Store  # noqa: E402

BASE = Traffic().model_dump()
SEARCH = {"max_mbps": 992.0, "min_mbps": 5.0, "resolution_pct": 2.0, "loss_pct": 0.0, "trial_s": 10.0,
          "ramp_s": 0.0, "pause_s": 0.0}


def test_apply_value():
    assert apply_value(BASE, "size", "64")["size"] == "64"
    assert apply_value(BASE, "size", "IMIX")["size"] == "imix"
    assert apply_value(BASE, "size", "64-1518")["size"] == "64-1518"
    assert apply_value(BASE, "mix", "0/100/0")["mix"] == [0, 100, 0]
    assert apply_value(BASE, "flows", "1")["flows"] == 1
    for p, v in (("size", "big"), ("mix", "50/50"), ("addr", "odd"), ("flows", "x")):
        with pytest.raises(ValueError):
            apply_value(BASE, p, v)


def test_profiles_and_plan():
    dims = [{"param": "size", "values": ["64", "512", "1518"]}, {"param": "flows", "values": ["1", "10000"]}]
    assert len(profiles(dims)) == 6
    pl = AdvisorRunner.plan(BASE, [dict(d) for d in dims], SEARCH)
    assert len(pl["profiles"]) == 6 and pl["profiles"][0]["traffic"]["size"] == "64"
    assert pl["trials_max"] == 6 * 7
    with pytest.raises(AdvisorError):          # the mix must add up to 100
        AdvisorRunner.plan(BASE, [{"param": "mix", "values": ["50/40/5"]}], SEARCH)
    with pytest.raises(AdvisorError):          # no sink, no loss figure
        AdvisorRunner.plan(dict(BASE, sink=None, next_hop="10.100.0.200"), [{"param": "flows", "values": ["1"]}], SEARCH)
    with pytest.raises(AdvisorError):
        AdvisorRunner.plan(BASE, [{"param": "flows", "values": [str(i) for i in range(1, 6)]},
                                  {"param": "dscp", "values": [str(i) for i in range(6)]}], SEARCH)


def test_binary_search():
    p = {"trials": []}
    seq = []
    cap = 400.0                      # the model DUT passes up to 400 Mbit/s
    while (r := next_rate(p, 992, 992 * 0.02, 5)) is not None:
        seq.append(r)
        p["trials"].append({"rate_mbps": r, "measured": True, "passed": r <= cap})
    best = max(t["rate_mbps"] for t in p["trials"] if t["passed"])
    assert seq[0] == 992 and seq[1] == 496 and cap - 992 * 0.02 <= best <= cap
    assert len(seq) <= 7
    # the top rate passes: one trial
    assert next_rate({"trials": [{"rate_mbps": 992, "measured": True, "passed": True}]}, 992, 20, 5) is None
    # a trial that failed to run (not measured) is tried again
    assert next_rate({"trials": [{"rate_mbps": 992, "passed": False}]}, 992, 20, 5) == 992


def test_l2_share():
    assert abs(l2_share("imix") - 0.9476) < 0.001
    assert abs(l2_share("64") - 64 / 84) < 1e-9
    assert l2_share("64-1518") == pytest.approx(791 / 811)


def test_judge_flags():
    run = {"id": "r-1", "state": "done"}
    rep = {"totals": {"sent": 1000, "lost": 0, "loss_pct": 0, "tx_l2_mbps_steady": 100.0, "rx_l2_mbps_steady": 100.0},
           "per_node": [], "sink_kpps_steady": 20.0, "sink": {"ring_drops": 0, "latency_us": {"p50": 90, "p99": 200}}}
    j = judge(rep, run, 500.0, 0.0, BASE)            # IMIX at 500 L1 should give ~474 L2: the generator fell short
    assert j["passed"] and j["gen_limited"]
    rep["totals"].update(lost=5, tx_l2_mbps_steady=474.0)
    rep["sink"]["ring_drops"] = 5
    j = judge(rep, run, 500.0, 0.0, BASE)
    assert not j["passed"] and j["sink_limited"] and not j["gen_limited"]
    assert judge(rep, run, 500.0, 1.0, BASE)["passed"]        # 0.5 % loss is within a 1 % threshold
    assert not judge(None, {"id": "r-2", "state": "failed", "error": "x"}, 500.0, 0, BASE).get("measured")


# ---------------------------------------------------------------- the runner against a model DUT
class FakeEngine:
    """Runs finish at once; the DUT forwards at most CAP_KPPS, the rest is lost."""
    CAP_KPPS = 200.0

    def __init__(self, store: Store, root: Path):
        self.store, self.root, self.owner, self.task, self.ctx, self.n = store, root, None, None, None, 0

    def check_limits(self, sc):
        pass

    async def start(self, sc, owner=None):
        assert owner == self.owner
        self.n += 1
        rid = f"r-{self.n:03d}"
        d = self.root / rid
        d.mkdir()
        tr = sc.traffic
        share = l2_share(tr.size)
        mean = {"imix": (7 * 64 + 4 * 594 + 1518) / 12}.get(tr.size) or float(tr.size)
        kpps = tr.rate_mbps * 1e3 / ((mean + 20) * 8)
        sent = int(kpps * 1e3 * tr.duration_s)
        got = int(min(kpps, self.CAP_KPPS) * 1e3 * tr.duration_s)
        rep = {"totals": {"sent": sent, "lost": sent - got, "loss_pct": 100 * (sent - got) / sent,
                          "tx_l2_mbps_steady": tr.rate_mbps * share, "rx_l2_mbps_steady": tr.rate_mbps * share * got / sent},
               "per_node": [], "sink_kpps_steady": round(min(kpps, self.CAP_KPPS), 1), "sink": {"latency_us": {"p50": 80, "p99": 300}}}
        (d / "report.json").write_text(json.dumps(rep))
        self.store.create_run(rid, sc.name, sc.model_dump(), str(d))
        self.store.update_run(rid, state="done")
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        self.task = fut
        return rid

    async def stop(self, rid, reason=""):
        return False


class Hub:
    def __init__(self):
        self.msgs = []

    def publish(self, m):
        self.msgs.append(m)


def test_runner_finds_the_packet_rate_limit(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    eng, hub = FakeEngine(store, tmp_path), Hub()
    adv = AdvisorRunner(eng, store, hub)

    async def go():
        aid = await adv.start("t", BASE, [{"param": "size", "values": ["64", "512", "1518"]}], dict(SEARCH))
        assert eng.owner == aid
        await adv.task
        return aid

    aid = asyncio.run(go())
    d = store.sweep(aid)
    assert d["state"] == "done" and eng.owner is None
    by = {p["values"]["size"]: p for p in d["profiles"]}
    # 200 kpps of 64 B frames is 134 Mbit/s L1; 512 B: 851; 1518 B: line rate (81 kpps)
    assert 115 <= by["64"]["throughput_mbps"] <= 135
    assert 830 <= by["512"]["throughput_mbps"] <= 852
    assert by["1518"]["at_top"] and len(by["1518"]["trials"]) == 1
    assert d["profiles"][d["best"]]["values"]["size"] == "1518" and d["profiles"][d["worst"]]["values"]["size"] == "64"
    keys = [a["k"] for a in d["advice"]]
    assert {"best", "worst", "spread", "pps_limit", "small_frames", "fair"} <= set(keys)
    assert next(a for a in d["advice"] if a["k"] == "pps_limit")["v"]["kpps"] == pytest.approx(200, rel=0.05)
    assert hub.msgs and hub.msgs[-1]["type"] == "advisor"


def test_runner_refuses_while_a_scheme_holds_the_engine(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    eng = FakeEngine(store, tmp_path)
    eng.owner = "s-1"
    with pytest.raises(AdvisorError):
        asyncio.run(AdvisorRunner(eng, store, Hub()).start("t", BASE, [{"param": "flows", "values": ["1"]}], dict(SEARCH)))


def test_generator_limited_profile_counts_what_was_sent(tmp_path):
    store = Store(tmp_path / "db.sqlite")
    adv = AdvisorRunner(FakeEngine(store, tmp_path), store, Hub())
    adv.doc = {"search": dict(SEARCH)}
    p = {"traffic": dict(BASE, size="64"), "trials": [
        {"rate_mbps": 992.0, "measured": True, "passed": True, "gen_limited": True, "tx_l2_mbps": 152.4, "kpps": 300.0}]}
    adv._finish_profile(p)
    assert p["throughput_mbps"] == pytest.approx(200.0, abs=0.1) and not p["at_top"] and p["gen_limited"]


def test_generator_limited_worst_profile_is_not_blamed_on_the_dut():
    from tgen_controller.advisor import advise
    mk = lambda size, tp, top, gen, kpps: {"state": "done", "values": {"size": size}, "label": f"size {size}",
                                           "throughput_mbps": tp, "at_top": top, "gen_limited": gen, "kpps": kpps, "p99_us": 200}
    d = {"search": dict(SEARCH), "dims": [{"param": "size", "values": ["64", "512", "1518", "imix"]}],
         "profiles": [mk("64", 325.5, False, True, 484.4), mk("512", 992, True, False, 233.1),
                      mk("1518", 992, True, False, 80.6), mk("imix", 992, True, False, 324.7)]}
    keys = [a["k"] for a in advise(d)["advice"]]
    assert "gen_worst" in keys and "all_top" in keys
    assert "spread" not in keys and "small_frames" not in keys


def test_all_at_top_has_no_worst_profile():
    from tgen_controller.advisor import advise
    mk = lambda f, p99: {"state": "done", "values": {"flows": f}, "label": f"flows {f}", "throughput_mbps": 992.0,
                         "at_top": True, "gen_limited": False, "kpps": 324.7, "p99_us": p99}
    d = {"search": dict(SEARCH), "dims": [{"param": "flows", "values": ["1", "16"]}],
         "profiles": [mk("1", 184), mk("16", 216)]}
    r = advise(d)
    assert r["best"] == 0 and r["worst"] is None
    assert [a["k"] for a in r["advice"]] == ["best", "all_top", "fair"]
