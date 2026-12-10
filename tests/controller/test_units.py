# SPDX-License-Identifier: MIT
"""Unit tests of the controller (docs/08 §9): scenario, timeline, auth, lock-out, AC6, store.
  python3 -m pytest tests/controller/test_units.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "controller"))
from tgen_controller import auth  # noqa: E402
from tgen_controller.health import Health  # noqa: E402
from tgen_controller.scenario import PRESETS, Phase, Scenario, expand_churn  # noqa: E402
from tgen_controller.store import Store  # noqa: E402

DUT = {"ip": "10.100.0.16", "configure": False}


def test_presets_validate():
    for name, p in PRESETS.items():
        Scenario.model_validate({"name": name, "dut": DUT, "phases": p["phases"]})


def test_first_phase_must_be_establish():
    with pytest.raises(ValidationError):
        Scenario.model_validate({"dut": DUT, "phases": [{"type": "announce"}]})


def test_announce_required():
    with pytest.raises(ValidationError):
        Scenario.model_validate({"dut": DUT, "phases": [{"type": "establish"}, {"type": "steady", "duration_s": 5}]})


def test_duration_required():
    with pytest.raises(ValidationError):
        Phase.model_validate({"type": "churn", "rate": 10})


def test_password_never_dumped():
    sc = Scenario.model_validate({"dut": DUT | {"password": "secret"}, "phases": PRESETS["quick_check"]["phases"]})
    assert sc.dut.password == "secret"
    assert "secret" not in sc.model_dump_json()


def test_churn_default_mix():
    assert Phase(type="churn", rate=5, duration_s=10).mix == {"announce": 40, "withdraw": 40, "attr": 20}


def test_expand_churn_steps():
    p = Phase.model_validate({"type": "churn", "rate": 100, "step": {"add": 100, "every_s": 30, "max": 250},
                              "duration_s": 120})
    assert expand_churn(p) == [(0.0, 100), (30.0, 200), (60.0, 250), (90.0, 250)]
    assert expand_churn(Phase(type="churn", rate=7, duration_s=9)) == [(0.0, 7)]


def test_password_hash():
    h = auth.hash_password("correct horse")
    assert h.startswith("scrypt$") and auth.check_password("correct horse", h)
    assert not auth.check_password("wrong", h) and not auth.check_password("x", "garbage")


def test_session_token():
    key = b"k" * 32
    t = auth.make_token(key, 1)
    assert auth.valid_token(key, t)
    assert not auth.valid_token(b"x" * 32, t)
    assert not auth.valid_token(key, t[:-1] + ("0" if t[-1] != "0" else "1"))
    assert not auth.valid_token(key, auth.make_token(key, -1))      # expired
    assert not auth.valid_token(key, None)


def test_lockout():
    lo = auth.Lockout(5, 900, 900)
    for _ in range(4):
        lo.failure("a")
    assert not lo.is_blocked("a")
    lo.failure("a")
    assert lo.is_blocked("a") > 800 and not lo.is_blocked("b")
    lo2 = auth.Lockout(5, 900, 900)
    for _ in range(4):
        lo2.failure("a")
    lo2.success("a")
    lo2.failure("a")
    assert not lo2.is_blocked("a")


def test_health_violations():
    h = Health(mem_reserve_mb=0)
    for _ in range(20):
        h.request(5)
    assert not h.violations()
    for _ in range(20):
        h.request(900)
    assert any("API p95" in v for v in h.violations())
    h2 = Health(mem_reserve_mb=0)
    h2.ws_sent(2500)
    assert any("live delay" in v for v in h2.violations()) and h2.run_max["ws_delay_ms"] == 2500
    h2.reset_run()
    assert h2.run_max["ws_delay_ms"] == 0


def test_store(tmp_path):
    s = Store(tmp_path / "c.db")
    s.create_run("r1", "x", {"a": 1}, str(tmp_path))
    s.update_run("r1", state="running", summary={"k": 2})
    s.phase("r1", 0, "establish", {}, 1)
    s.phase_end("r1", 0, 2)
    s.event("r1", "phase", "info", "hello")
    s.tick("r1", 3, {"type": "tick"})
    r = s.run("r1")
    assert r["state"] == "running" and r["summary"] == {"k": 2} and r["scenario"] == {"a": 1}
    assert s.phases("r1")[0]["end_ms"] == 2 and s.events("r1")[0]["text"] == "hello" and len(s.ticks("r1")) == 1
    assert s.fail_unfinished() == ["r1"] and s.run("r1")["state"] == "failed"
    s.delete_run("r1")
    assert s.run("r1") is None and not s.ticks("r1")


def test_scheme_tables_and_store(tmp_path):
    """K10 comparison and K11 knee series from scheme results; schemes stored and failed on restart."""
    from tgen_controller.scheme import SchemeRunner

    class Hub:
        def publish(self, m):
            self.last = m

    st = Store(tmp_path / "c.db")
    r = SchemeRunner(None, st, Hub(), None)
    rows = [{"rate": 5, "offered_deliveries_s": 660, "output_s": 655, "after_last_send_s": 0.9, "past_knee": False},
            {"rate": 8, "offered_deliveries_s": 1056, "output_s": 870, "after_last_send_s": 7.8, "past_knee": True}]
    r.doc = {"id": "s-1", "state": "running", "created_ms": 1, "devices": ["mt"], "current": None, "plan": {"mt": {"estimate_s": {
        "test": 15, "smoke": 60, "series": 100, "scale": 100}, "series": {"mrai": ["default"]}}},
        "progress": {"mt": {c: {"state": "passed"} for c in ("conn", "smoke", "series_device", "series_zero", "scale")}},
        "results": {"mt": {"label": "MikroTik", "test": {"ok": True},
                           "smoke": {"convergence_s": 6.2, "missing": 0, "output_s": 1050, "min_free_mem_pct": 40},
                           "series": {"default": {"mrai": "default", "mrai_s": 0, "rows": rows, "sustainable_rate": 5, "knee_rate": 8,
                                                  "sustainable_deliveries_s": 660, "max_output_s": 870, "top_rate": 15}},
                           "scale": [{"state": "done", "gate_ok": True, "size": "20 × 1000", "output_s": 900, "min_free_mem_pct": 38}]}}}
    r._save()
    c = r.doc["compare"][0]
    assert (c["sustainable_rate"], c["knee_rate"], c["largest_scale"], c["max_output_s"], c["min_free_mem_pct"]) == (5, 8, "20 × 1000", 1050, 38)
    k = r.doc["knee"][0]
    assert k["points"] == [[660, 655, 0.9, False], [1056, 870, 7.8, True]] and k["limit_s"] == 5
    assert r.hub.last["type"] == "scheme" and st.scheme("s-1")["compare"][0]["knee_rate"] == 8
    assert st.fail_unfinished_schemes() == ["s-1"] and st.scheme("s-1")["state"] == "failed"
    assert st.schemes()[0]["id"] == "s-1"


def test_dut_node_gets_no_routers(tmp_path):
    """BIRD stand-in on CMNODE06 (run 2026-12-08): the DUT's own node must not host routers."""
    from tgen_controller.engine import make_plan
    from tgen_controller.scenario import Scenario
    from tgen_controller.settings import Node, Settings

    nodes = [Node(f"CMNODE0{i}", f"192.168.100.1{i}", f"10.100.0.1{i}", f"192.168.100.1{i}:7700",
                  0.7 if i == 1 else 1.0) for i in range(1, 7)]
    cfg = Settings(config_path=tmp_path / "c.toml", data_dir=tmp_path, password_hash="", secret=b"x",
                   nodes=nodes, agent_token="t")
    sc = Scenario.model_validate({"name": "t", "dut": {"ip": "10.100.0.16"}, "routers": {"total": 60, "prefixes": 10},
                                  "phases": PRESETS["quick_check"]["phases"]})
    plans, meta = make_plan(cfg, sc, "r-test", "10.100.0.16", 64500, "route_server", inv={})
    assert sum(meta["router_counts"].values()) == 60
    assert not meta["router_counts"].get("CMNODE06")
    assert all(r["node"] != "CMNODE06" for r in meta["routers"])


# ---- P6c: traffic runs and per-node router counts
def _cfg():
    from tgen_controller.settings import Node, Settings
    nodes = [Node(f"CMNODE0{i}", f"192.168.100.1{i}", f"10.100.0.1{i}", f"127.0.0.1:77{i:02d}", 0.7 if i == 1 else 1.0)
             for i in range(1, 7)]
    return Settings(config_path=Path("/nonexistent"), data_dir=Path("/tmp"), password_hash="", secret=b"x" * 32,
                    nodes=nodes, agent_token="t" * 20)


def test_traffic_scenario_needs_traffic_block():
    with pytest.raises(ValidationError):
        Scenario.model_validate({"run_type": "traffic"})
    sc = Scenario.model_validate({"run_type": "traffic", "traffic": {}})
    assert sc.traffic.sink == "CMNODE06" and sc.traffic.rate_mbps == 190 and sc.phases == []


@pytest.mark.parametrize("bad", [
    {"rate_kpps": 10},                                  # both rates
    {"mix": [50, 40, 5]},                               # not 100
    {"sink": "CMNODE02"},                               # sender and sink
    {"sink": None},                                     # no sink and no next hop
    {"dscp": 64}, {"ttl": 0}, {"dports": []},
])
def test_traffic_validation(bad):
    with pytest.raises(ValidationError):
        Scenario.model_validate({"run_type": "traffic", "traffic": bad})


def test_traffic_split_and_safety_checks():
    from tgen_controller.scenario import Traffic
    from tgen_controller.traffic import check_traffic, sender_jobs, split_rate
    cfg = _cfg()
    sh = split_rate(992, ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05"], {n.name: n.weight for n in cfg.nodes})
    assert round(sh["CMNODE01"], 1) == round(992 * 0.7 / 4.7, 1) and abs(sum(sh.values()) - 992) < 1e-6
    lim = {"max_rate_mbps": 1000.0}
    check_traffic(Traffic(rate_mbps=992), cfg, lim)
    for bad, msg in [(Traffic(sink="CMNODE01", senders=["CMNODE02"]), "controller"),
                     (Traffic(dst="10.100.0.0/25"), "lab subnets"),
                     (Traffic(next_hop="192.168.1.1"), "test network"),
                     (Traffic(rate_mbps=990, senders=["CMNODE02"]), "cap")]:
        with pytest.raises(ValueError, match=msg):
            check_traffic(bad, cfg, lim)
    jobs = sender_jobs("r-1", Traffic(rate_mbps=200, senders=["CMNODE01", "CMNODE02"], split="equal"), cfg, "10.100.0.16", None)
    assert jobs["CMNODE01"]["send"]["rate_l1_bps"] == 100e6 and jobs["CMNODE02"]["node"] == 2
    assert jobs["CMNODE01"]["send"]["seed"] != jobs["CMNODE02"]["send"]["seed"]


def test_traffic_report_gate(tmp_path):
    import json
    from tgen_controller.traffic import traffic_report
    tr = {"rate_mbps": 992, "size": "imix", "duration_s": 700, "ramp_up_s": 5, "senders": ["CMNODE02"], "sink": "CMNODE06"}
    (tmp_path / "meta.json").write_text(json.dumps({"run_id": "r-1", "traffic": tr, "sink": "CMNODE06", "next_hop": "10.100.0.16",
                                                    "rates": {"CMNODE02": [992, None]}}))
    series = [{"t": t, "l2_mbps": 0 if t < 5 else 941.0, "pps": 1} for t in range(0, 701)]
    (tmp_path / "traffic-send-CMNODE02.json").write_text(json.dumps({"node": 2, "frames": 1_000_000, "l2_mbps": 940, "l1_mbps": 992,
                                                                     "cpu_p95": 20, "series": series}))
    (tmp_path / "traffic-sink-CMNODE06.json").write_text(json.dumps({"frames": 999_995, "per_node": {"2": {"frames": 999_995}},
                                                                     "latency_us": {"p99": 900}, "cpu_p95": 30, "series": series,
                                                                     "reordered": 0, "ring_drops": 0}))
    rep = traffic_report(tmp_path, {}, "done")
    g = {x["name"]: x["passed"] for x in rep["gate"]}
    assert g == {"AC2 throughput": True, "AC2 loss": True, "AC3 node CPU": True}
    assert rep["totals"]["lost"] == 5 and rep["totals"]["rx_l2_mbps_best_10min"] == 941.0


def test_routers_per_node():
    from tgen_controller.engine import make_plan
    sc = Scenario.model_validate({"dut": DUT, "phases": PRESETS["quick_check"]["phases"],
                                  "routers": {"per_node": {"CMNODE01": 2, "CMNODE03": 5, "CMNODE05": 0}, "prefixes": 10}})
    assert sc.routers.total == 7
    plans, meta = make_plan(_cfg(), sc, "r-1", "10.100.0.16", 65000, "route_server", {})
    assert meta["router_counts"] == {"CMNODE01": 2, "CMNODE02": 0, "CMNODE03": 5, "CMNODE04": 0, "CMNODE05": 0}
    bad = Scenario.model_validate({"dut": DUT, "phases": PRESETS["quick_check"]["phases"], "routers": {"per_node": {"CMNODE06": 3}}})
    with pytest.raises(ValueError, match="not a router node"):
        make_plan(_cfg(), bad, "r-1", "10.100.0.16", 65000, "route_server", {})


# ---- P6d: data plane through the DUT, F11
def _plans():
    def rt(i, node):
        return {"name": f"R{i:02d}", "ip": f"10.100.0.{20 + i}", "prefixes": [f"10.{i}.{k}.0/24" for k in range(50)]}
    return {"CMNODE01": {"routers": [rt(1, "CMNODE01")]},
            "CMNODE02": {"routers": [rt(2, "CMNODE02"), rt(3, "CMNODE02")]},
            "CMNODE06": {"routers": []}}


def test_dataplane_destinations_interleave_groups():
    from tgen_controller.dataplane import destinations
    dst, grp = destinations(_plans(), 4, 1)
    assert len(dst) == 12 and grp[:3] == [1, 2, 3] and grp == [1, 2, 3] * 4
    for p, g in zip(dst, grp):
        assert p.startswith(f"10.{g}.")


def test_dataplane_jobs_and_checks():
    from types import SimpleNamespace
    from tgen_controller.dataplane import check_dataplane, dataplane_jobs
    from tgen_controller.scenario import DataPlane
    dp = DataPlane(rate_mbps=200, dst_per_router=4)
    w = {"CMNODE01": 0.7, "CMNODE02": 1.0}
    with pytest.raises(ValueError, match="Router role"):
        check_dataplane(dp, "route_server", ["CMNODE01", "CMNODE02"], w, {"max_rate_mbps": 1000}, None)
    with pytest.raises(ValueError, match="port"):
        check_dataplane(DataPlane(rate_mbps=99), "router", ["CMNODE01"], w, {"max_rate_mbps": 1000}, 100)
    senders = check_dataplane(dp, "router", ["CMNODE01", "CMNODE02"], w, {"max_rate_mbps": 1000}, 1000)
    jobs = dataplane_jobs("r-1", dp, _plans(), senders, w, "10.100.0.200", 600, None)
    assert set(jobs) == {"CMNODE01", "CMNODE02"}                     # no routers on CMNODE06: no jobs
    sink, send = jobs["CMNODE02"]
    assert sink["role"] == "sink" and sink["sink"]["dst"] == "any"
    s = send["send"]
    assert s["next_hop"] == "10.100.0.200" and len(s["dst"]) == len(s["dst_group"]) == 12
    assert all(x.startswith("10.2.") or x.startswith("10.3.") for x in s["src"])
    tot = sum(j[1]["send"]["rate_l1_bps"] for j in jobs.values())
    assert abs(tot - 200e6) < 1
    assert jobs["CMNODE01"][1]["send"]["rate_l1_bps"] < jobs["CMNODE02"][1]["send"]["rate_l1_bps"]
    assert SimpleNamespace  # noqa


def test_f11_blackhole_and_convergence():
    sys.path.insert(0, str(REPO / "tools"))
    from tgen.f11 import evaluate
    t0_ns = 1_000_000 * 1_000_000_000          # 1e6 s
    t0 = t0_ns // 1_000_000
    n = 600                                     # 60 s of 100 ms bins
    g1 = [50] * n
    g2 = [50] * n
    for i in range(300, 345):                   # R01 flapped at 30 s: 4.5 s without frames
        g1[i] = 0
    g1[345] = 25                                # half a bin on the way back
    sinks = {"CMNODE01": {"t_start_ns": t0_ns, "bin_ms": 100, "bins": {"2.1": g1}},
             "CMNODE02": {"t_start_ns": t0_ns, "bin_ms": 100, "bins": {"1.2": g2}}}
    phases = [{"idx": 3, "type": "flap", "at_ms": t0 + 30_000, "params": {"selected": ["R01"], "kind": "reset"}}]
    routers = [{"name": "R01", "node": "CMNODE01"}, {"name": "R02", "node": "CMNODE02"}]
    r = evaluate(sinks, phases, routers, t0 + 1000, t0 + 60_000, fig_t0_ms=t0)
    e = r["events"][0]
    assert e["kind"] == "flap" and e["routers"] == ["R01"] and e["t_s"] == 30.0
    g = e["groups"][0]
    assert g["router"] == "R01" and g["baseline_pps"] == 500.0
    assert g["blackhole_s"] == 4.5
    assert g["loss_convergence_s"] == 4.55                  # 2275 frames lost / 500 pps
    assert 4.5 <= g["convergence_s"] <= 5.5 and g["recovered"]
    assert e["collateral_lost"] == 0
    names = [ln["name"] for ln in r["figure"]["lines"]]
    assert names == ["R01", "others"]


def test_f11_withdraw_not_recovered():
    sys.path.insert(0, str(REPO / "tools"))
    from tgen.f11 import evaluate
    t0_ns = 2_000_000 * 1_000_000_000
    t0 = t0_ns // 1_000_000
    g = [40] * 200 + [0] * 200
    sinks = {"CMNODE01": {"t_start_ns": t0_ns, "bin_ms": 100, "bins": {"2.1": g, "2.2": list(g)}}}
    phases = [{"idx": 4, "type": "withdraw", "at_ms": t0 + 20_000, "params": {}}]
    r = evaluate(sinks, phases, [{"name": "R01", "node": "A"}, {"name": "R02", "node": "A"}], t0, t0 + 40_000)
    e = r["events"][0]
    assert e["routers"] == [] and len(e["groups"]) == 2
    assert e["not_recovered"] == ["R01", "R02"] and e["convergence_max_s"] is None
    assert e["blackhole_max_s"] >= 19.0


def test_cisco_dataplane_settings_are_undone():
    sys.path.insert(0, str(REPO / "tools"))
    from tgen.dut.cisco import Cisco
    d = Cisco.__new__(Cisco)
    sent = []
    outs = {"show running-config interface Gi0/0/1": "interface GigabitEthernet0/0/1\n ip address 10.100.0.200 255.255.255.0\n",
            "show running-config interface Null0": "interface Null0\n no ip unreachables\n",
            "show running-config | include ^ip route": "ip route 192.168.51.0 255.255.255.0 GigabitEthernet0/0/23\n"}
    d.cmd = lambda c, timeout=60: outs[c]
    d._config = lambda lines: sent.append(list(lines))
    st = d.dataplane_prepare("10.100.0.200", ["10.0.0.0/8"], "Gi0/0/1")
    assert sent[0] == ["interface Gi0/0/1", " no ip redirects", "ip route 10.0.0.0 255.0.0.0 Null0 254 name tgen-discard"]
    assert st["redirects"] and not st["unreachables"]          # Null0 already had it: left alone
    done = d.dataplane_restore(st)
    assert sent[1] == ["interface Gi0/0/1", " ip redirects", "no ip route 10.0.0.0 255.0.0.0 Null0 254"]
    assert len(done) == 2


def test_dataplane_destinations_skip_overlapping_prefixes():
    from tgen_controller.dataplane import destinations
    plans = {"A": {"routers": [{"name": "R01", "prefixes": ["10.1.0.0/24", "10.1.1.0/24", "10.2.0.0/25"]}]},
             "B": {"routers": [{"name": "R02", "prefixes": ["10.1.0.64/26", "10.2.0.0/24", "10.3.0.0/24"]}]}}
    dst, grp = destinations(plans, 4, 1)
    # 10.1.0.0/24 (R01) holds R02's /26, 10.2.0.0/25 (R01) sits in R02's /24: neither measures its router
    assert sorted(d for d, g in zip(dst, grp) if g == 1) == ["10.1.1.0/24"]
    assert sorted(d for d, g in zip(dst, grp) if g == 2) == ["10.3.0.0/24"]


def test_f11_counts_only_frames_on_the_routers_node():
    sys.path.insert(0, str(REPO / "tools"))
    from tgen.f11 import evaluate
    t0_ns = 3_000_000 * 1_000_000_000
    t0 = t0_ns // 1_000_000
    own = [50] * 200 + [0] * 50 + [50] * 150
    away = [0] * 200 + [10] * 50 + [0] * 150          # during the flap part of R01's traffic reaches CMNODE02
    sinks = {"CMNODE01": {"t_start_ns": t0_ns, "bin_ms": 100, "bins": {"2.1": own}},
             "CMNODE02": {"t_start_ns": t0_ns, "bin_ms": 100, "bins": {"1.2": [50] * 400, "1.1": away, "1.9": [1] * 400}}}
    phases = [{"idx": 3, "type": "flap", "at_ms": t0 + 20_000, "params": {"selected": ["R01"]}}]
    r = evaluate(sinks, phases, [{"name": "R01", "node": "CMNODE01"}, {"name": "R02", "node": "CMNODE02"}], t0, t0 + 40_000)
    g = r["events"][0]["groups"][0]
    assert g["blackhole_s"] == 5.0
    assert r["delivered_elsewhere"] == {"R01": 500} and r["unknown_groups"] == {"G9": 400}
    assert [ln["name"] for ln in r["figure"]["lines"]] == ["R01", "others"]


def test_traffic_bgp_stateless_job():
    from types import SimpleNamespace
    from tgen_controller.scenario import Traffic
    from tgen_controller.traffic import sender_jobs
    tr = Traffic(senders=["CMNODE02"], sink="CMNODE06", mode="bgp", bgp_per_update=100, rate_mbps=500)
    cfg = SimpleNamespace(nodes=[SimpleNamespace(name="CMNODE02", weight=1.0)])
    s = sender_jobs("r-1", tr, cfg, "10.100.0.16", None)["CMNODE02"]["send"]
    assert s["mode"] == "bgp" and s["bgp"] == {"mix": [70, 20, 8, 1, 1], "per_update": 100}
    with pytest.raises(ValidationError):
        Traffic(mode="bgp", bgp_mix=[70, 20, 8, 1, 0])
    with pytest.raises(ValidationError):
        Traffic(mode="bgp", flows=70000)
