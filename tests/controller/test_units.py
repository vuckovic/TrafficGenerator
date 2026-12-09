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
