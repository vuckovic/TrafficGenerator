#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""End-to-end test of tgen-controller (docs/08 §9) on one Linux box.

Six real agents on 127.0.0.1:7701-7706 (router /32s on `lo`), BIRD 2 as route
server on 10.100.0.9 (loopback, multihop), the controller on 127.0.0.1:18080.
Everything goes through the controller's HTTP API and WebSocket, as the web UI will.
Needs root, bird and the Python packages of docs/08 §8.

  sudo tests/controller/test_e2e.py [--agent agent/build/tgen-agent]
"""
from __future__ import annotations

import argparse
import json
import shutil
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parents[2]
SIM = REPO / "tests" / "bgp" / "sim"
os.environ["TGEN_DUTS_FILE"] = str(SIM / "duts-sim.toml")   # mock Cisco DUTs (netmiko mock -> BIRD)
sys.path.insert(0, str(REPO / "controller"))
sys.path.insert(0, str(REPO / "tools"))
from tgen.planner import bird_config  # noqa: E402
from tgen_controller.auth import hash_password  # noqa: E402
from tgen_controller.engine import make_plan  # noqa: E402
from tgen_controller.scenario import Scenario  # noqa: E402
from tgen_controller.settings import load  # noqa: E402

SNMP_COMMUNITY = "e2e-ro-community"
TOKEN = "e2e-token-0123456789abcdef"
PASSWORD = "e2e-admin-password"
DUT_IP, DUT_ASN, PORT = "10.100.0.9", 64500, 18080
NODES = [f"CMNODE0{i}" for i in range(1, 7)]
FAILS: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("  PASS  " if cond else "  FAIL  ") + what, flush=True)
    if not cond:
        FAILS.append(what)


def routers_block(routers: int, prefixes: int) -> dict:
    return {"total": routers, "prefixes": prefixes, "seed": 7, "hold_time": 9}


def wait_state(c: httpx.Client, rid: str, states: tuple, timeout: float) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = c.get(f"/api/runs/{rid}").json()
        if r["state"] in states:
            return r
        time.sleep(1)
    return c.get(f"/api/runs/{rid}").json()


class Live(threading.Thread):
    """Follows /ws/live like the UI does."""

    def __init__(self, cookie: str):
        super().__init__(daemon=True)
        self.cookie, self.msgs, self.stop = cookie, [], False
        self.ready = threading.Event()

    def run(self) -> None:
        from websockets.sync.client import connect
        with connect(f"ws://127.0.0.1:{PORT}/ws/live", additional_headers={"Cookie": f"tgen_session={self.cookie}"}) as ws:
            self.ready.set()
            while not self.stop:
                try:
                    self.msgs.append((time.time(), json.loads(ws.recv(timeout=1))))
                except TimeoutError:
                    continue


def mrt_dump(peers: int = 14, prefixes: int = 3000, seed: int = 3) -> bytes:
    """A RIB dump like a small RIPE RIS bview (tests/controller/test_mrt.py writes the records):
    public-looking /16-/24 prefixes, most peers with nearly full tables, and a few prefixes
    that overlap the lab subnets."""
    import gzip
    import random
    sys.path.insert(0, str(REPO / "tests" / "controller"))
    import test_mrt as tm
    rnd = random.Random(seed)
    plist = [(f"198.51.100.{i + 1}", 3000 + i) for i in range(peers - 1)] + [("2001:db8::99", 64999)]
    nets = set()
    while len(nets) < prefixes:
        ln = rnd.randint(16, 24)
        a = rnd.randrange(11 << 24, 223 << 24) >> (32 - ln) << (32 - ln)
        nets.add(f"{a >> 24}.{(a >> 16) & 255}.{(a >> 8) & 255}.{a & 255}/{ln}")
    nets = sorted(nets, key=lambda n: (int.from_bytes(bytes(map(int, n.split("/")[0].split("."))), "big"), n))
    out = tm.peer_table(plist)
    rows = [(n, [i for i in range(peers - 1) if rnd.random() < (0.9 if i < 10 else 0.3)] or [0]) for n in nets]
    rows += [("10.100.7.0/24", [0, 1]), ("192.168.100.0/22", [2]), ("0.0.0.0/0", [0])]
    for seq, (n, holders) in enumerate(rows):
        out += tm.rib(seq, n, holders, peers=plist)
    out += tm.rib(len(rows), "2001:db8:5::/48", [0, peers - 1], peers=plist)
    return gzip.compress(out)


def mrt_quick(c: httpx.Client, quick: Scenario, routers: int) -> None:
    up = c.post("/api/mrt", params={"name": "../bview e2e.gz"}, content=mrt_dump(), timeout=60)
    check(up.status_code == 202 and up.json()["name"] == "bview_e2e.gz", f"MRT dump uploaded ({up.status_code} {up.text[:200]})")
    mid = up.json()["id"]
    for _ in range(100):
        m = c.get(f"/api/mrt/{mid}").json()
        if m["state"] in ("ready", "error"):
            break
        time.sleep(0.2)
    info = m.get("info") or {}
    check(m["state"] == "ready" and info.get("format") == "TABLE_DUMP_V2" and len(info.get("peers", [])) == 14
          and info.get("v6_prefixes") == 1, f"MRT dump scanned ({m['state']}, {m.get('error')})")
    check(any(x["id"] == mid and x["peer_count"] == 14 for x in c.get("/api/mrt").json()["imports"]), "MRT import listed")
    bad = c.post("/api/mrt/fetch", json={"url": "file:///etc/passwd"})
    check(bad.status_code == 422 and "http(s) URL" in bad.text, f"MRT download only from http(s) ({bad.text[:120]})")
    dl = c.post("/api/mrt/fetch", json={"url": "http://127.0.0.1:9/bview.gz"})
    check(dl.status_code == 202 and dl.json()["state"] == "downloading", f"MRT download accepted ({dl.status_code} {dl.text[:120]})")
    for _ in range(50):
        m2 = c.get(f"/api/mrt/{dl.json()['id']}").json() if dl.status_code == 202 else {"state": "error"}
        if m2["state"] == "error":
            break
        time.sleep(0.2)
    check(m2["state"] == "error" and "download failed" in (m2.get("error") or ""), f"failed download reported ({m2.get('error')})")
    if dl.status_code == 202:
        c.delete(f"/api/mrt/{dl.json()['id']}")
    # a real download: the same dump served over HTTP on loopback
    import functools
    import http.server
    srv_dir = Path(tempfile.mkdtemp(prefix="tgen-mrt-http-"))
    (srv_dir / "latest-bview.gz").write_bytes(mrt_dump())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler,
                                                                               directory=str(srv_dir)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    dl = c.post("/api/mrt/fetch", json={"url": f"http://127.0.0.1:{srv.server_port}/latest-bview.gz"})
    for _ in range(100):
        m3 = c.get(f"/api/mrt/{dl.json()['id']}").json() if dl.status_code == 202 else {"state": "error"}
        if m3["state"] in ("ready", "error"):
            break
        time.sleep(0.2)
    srv.shutdown()
    check(m3["state"] == "ready" and m3["name"] == "latest-bview.gz" and len(m3["info"]["peers"]) == 14,
          f"MRT downloaded on the controller and scanned ({m3['state']}, {m3.get('error')})")
    if dl.status_code == 202:
        c.delete(f"/api/mrt/{dl.json()['id']}")
    check(c.post(f"/api/mrt/{mid}/preview", json={"peers": [99]}).status_code == 422, "peer outside the table refused")
    top = sorted(info["peers"], key=lambda p: (-p["v4"], p["i"]))[:routers]
    peers = [p["i"] for p in top]
    pv = c.post(f"/api/mrt/{mid}/preview", json={"peers": peers, "seed": 7}, timeout=60).json()
    st = pv.get("stats", {})
    check(sum(pv.get("counts", [])) == st.get("imported", -1) > 2500 and st["excluded"] >= 2 and st["short"] == 1
          and st["duplicates"] > 0, f"MRT preview: duplicates and lab overlaps left out {st}")
    body = quick.model_dump()
    body["name"] = "e2e MRT quick check"
    body["routers"] |= {"mrt": {"id": mid, "peers": peers}}
    dp = dict(body, dataplane={"rate_mbps": 10})
    r = c.post("/api/runs", json={"scenario": dp})
    check(r.status_code == 422 and "MRT" in r.text, f"MRT with data-plane traffic refused ({r.status_code})")
    # the e2e DUT is an external BIRD (no adapter): MRT prefixes need the hardware switch
    r = c.post("/api/runs", json={"scenario": body})
    run = wait_state(c, r.json()["id"], ("done", "failed", "stopped"), 60) if r.status_code == 202 else {}
    check(run.get("state") == "failed" and "Safety limits" in (run.get("error") or ""), f"MRT on an unknown DUT refused ({run.get('error')})")
    lim = c.get("/api/settings/limits").json()["limits"]
    c.put("/api/settings/limits", json=lim | {"mrt_on_hardware": True, "mrt_exclude": ["11.0.0.0/8"]})
    r = c.post("/api/runs", json={"scenario": body})
    check(r.status_code == 202, f"MRT run accepted ({r.status_code} {r.text[:200]})")
    rid = r.json()["id"]
    run = wait_state(c, rid, ("done", "failed", "stopped"), 240)
    s = run.get("summary") or {}
    check(run["state"] == "done" and s.get("gate_ok") is True and s.get("missing") == 0
          and s.get("sessions") == f"{routers}/{routers}", f"MRT quick check passed ({run['state']}, {run.get('error')}, {s.get('sessions')}, missing {s.get('missing')})")
    rt = c.get(f"/api/runs/{rid}/files/routers.json").json()
    meta = c.get(f"/api/runs/{rid}/files/meta.json").json()
    imported = meta.get("mrt", {}).get("stats", {}).get("imported", 0)
    check(len(rt) == routers and all(x.get("source", "").startswith("AS3") for x in rt)
          and sum(x["prefix_count"] for x in rt) == imported == meta["total_prefixes"], "routers carry the chosen peers' prefixes")
    check(imported < st["imported"] and meta["mrt"]["stats"]["excluded"] > st["excluded"], "the user's MRT exclusions applied")
    check(run["scenario"]["routers"]["prefixes"] == round(imported / routers), "mean prefixes per router recorded")
    check(any("MRT bview_e2e.gz" in e["text"] for e in run["events"]), "MRT selection in the run events")
    c.put("/api/settings/limits", json=lim)
    check(c.delete(f"/api/mrt/{mid}").status_code == 200 and c.get(f"/api/mrt/{mid}").status_code == 404, "MRT import deleted")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", default=str(REPO / "agent" / "build" / "tgen-agent"))
    ap.add_argument("--routers", type=int, default=12)
    ap.add_argument("--prefixes", type=int, default=500)
    ap.add_argument("--keep", action="store_true", help="keep the work folder")
    args = ap.parse_args()
    work = Path(tempfile.mkdtemp(prefix="tgen-ctl-e2e-"))
    print(f"work folder {work}")
    (work / "token").write_text(TOKEN + "\n")
    (work / "cluster.env").write_text((REPO / "deploy" / "cluster.env.example").read_text())
    ports = {n: 7700 + i for i, n in enumerate(NODES, 1)}
    (work / "controller.toml").write_text(
        f'password_hash = "{hash_password(PASSWORD)}"\n'
        f'data_dir = "{work / "data"}"\ncluster_env = "{work / "cluster.env"}"\n'
        f'agent_token_file = "{work / "token"}"\ntraffic_iface = "lo"\nsecure_cookie = false\n'
        "mrt_fetch_private = true\n"   # the download test serves the dump on loopback
        "max_duration_s = 600\n\n[agents]\n" + "".join(f'{n} = "127.0.0.1:{p}"\n' for n, p in ports.items()))
    (work / "sim").mkdir()
    env = os.environ | {"TGEN_CONTROLLER_CONFIG": str(work / "controller.toml"), "SIM_ROOT": str(work / "sim"),
                        "TGEN_DUT_PASSWORD_SIM_ASR": "dummy",
                        "PYTHONPATH": f"{SIM / 'pymock'}:{REPO / 'controller'}:{REPO / 'tools'}"}
    procs: list[subprocess.Popen] = []
    try:
        # --- BIRD as route server, configured for exactly the routers the controller will plan
        cfg = load(work / "controller.toml")
        quick = Scenario.model_validate({
            "name": "e2e quick check", "dut": {"ip": DUT_IP, "asn": DUT_ASN, "role": "route_server", "configure": False},
            "routers": routers_block(args.routers, args.prefixes),
            "phases": [{"type": "establish"}, {"type": "announce", "timeout_s": 60},
                       {"type": "steady", "duration_s": 5}, {"type": "teardown", "timeout_s": 60}]})
        _, meta = make_plan(cfg, quick, "bird", DUT_IP, DUT_ASN, "route_server")
        subprocess.run(["ip", "addr", "replace", f"{DUT_IP}/32", "dev", "lo"], check=True)
        (work / "bird.conf").write_text(bird_config(meta, DUT_IP, DUT_ASN, multihop=True, log_file=str(work / "bird.log")))
        subprocess.run(["bird", "-c", str(work / "bird.conf"), "-s", str(work / "bird.ctl"), "-P", str(work / "bird.pid")],
                       check=True)
        # --- SNMP agent for U5 (net-snmp with fake BGP MIBs for our peers), if installed
        snmp_port = None
        if shutil.which("snmpd") and shutil.which("snmpget"):
            snmp_port = 11161
            (work / "snmpd.conf").write_text((SIM / "snmp" / "snmpd.conf.in").read_text().replace("@ADDR@", "127.0.0.1")
                                             .replace("@PORT@", str(snmp_port)).replace("@COMMUNITY@", SNMP_COMMUNITY)
                                             .replace("@DIR@", str(SIM / "snmp")))
            procs.append(subprocess.Popen(["snmpd", "-f", "-C", "-c", str(work / "snmpd.conf"), "-Lf", str(work / "snmpd.log")],
                                          env=os.environ | {"TGEN_SNMP_PEERS": ",".join(r_["ip"] for r_ in meta["routers"])}))

        # --- agents and controller
        for n in NODES:
            log = open(work / f"agent-{n}.log", "w")
            procs.append(subprocess.Popen([args.agent, "serve", "--listen", f"127.0.0.1:{ports[n]}",
                                           "--token-file", str(work / "token")], stdout=log, stderr=log))
        clog = open(work / "controller.log", "w")
        procs.append(subprocess.Popen([sys.executable, "-m", "tgen_controller", "serve", "--port", str(PORT)],
                                      env=env, stdout=clog, stderr=clog))
        c = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", timeout=30)
        for _ in range(50):
            try:
                c.get("/api/health")
                break
            except httpx.HTTPError:
                time.sleep(0.2)

        print("session and status", flush=True)
        check(c.get("/api/health").status_code == 200, "/api/health without login")
        check(c.get("/api/cluster").status_code == 401, "/api/cluster needs a session")
        check(c.post("/api/login", json={"password": "wrong"}).status_code == 401, "wrong password refused")
        r = c.post("/api/login", json={"password": PASSWORD})
        check(r.status_code == 200 and "tgen_session" in c.cookies, "login sets the session cookie")
        sc_hdr = r.headers.get("set-cookie", "").lower()
        check("httponly" in sc_hdr and "samesite=strict" in sc_hdr, "cookie is HttpOnly, SameSite=Strict")
        cl = c.get("/api/cluster").json()["nodes"]
        check(len(cl) == 6 and all(n["reachable"] and n["state"] == "idle" for n in cl), "6 agents reachable and idle")
        check(all(abs(n["clock_offset_ms"]) < 50 for n in cl), "clock offsets < 50 ms")
        check({"quick_check", "throughput_knee"} <= set(c.get("/api/presets").json()), "presets listed")
        duts = c.get("/api/duts").json()
        check("sim-asr" in duts and duts["sim-asr"]["password_set"] and "password" not in json.dumps(duts).replace("password_set", ""), "DUT inventory, no secrets")
        bad = c.post("/api/runs", json={"scenario": {"dut": {"ip": DUT_IP}, "phases": [{"type": "announce"}]}})
        check(bad.status_code == 422, "invalid scenario refused (first phase must be establish)")

        # --- run 1: quick check, followed live
        print("run 1: quick check", flush=True)
        live = Live(c.cookies["tgen_session"])
        live.start()
        check(live.ready.wait(5), "WebSocket connected with the session cookie")
        body = quick.model_dump()
        if snmp_port:   # U5: poll the SNMP agent every 2 s, community only in the request
            body["dut"] |= {"snmp": True, "snmp_host": "127.0.0.1", "snmp_port": snmp_port, "snmp_community": SNMP_COMMUNITY, "poll_s": 2}
        r = c.post("/api/runs", json={"scenario": body})
        check(r.status_code == 202, f"run accepted ({r.status_code})")
        rid = r.json()["id"]
        run = wait_state(c, rid, ("done", "failed", "stopped"), 240)
        live.stop = True
        live.join(3)
        check(run["state"] == "done", f"run 1 done ({run['state']}, {run.get('error')})")
        s = run.get("summary") or {}
        check(s.get("gate_ok") is True, "gate passed: " + "; ".join(f"{g['name']}={g['passed']}" for g in s.get("gate", [])))
        check(s.get("sessions") == f"{args.routers}/{args.routers}", f"sessions {s.get('sessions')}")
        types = [p["type"] for p in run["phases"]]
        check(types == ["establish", "announce", "steady", "teardown"], f"phases recorded {types}")
        check(all(p["end_ms"] for p in run["phases"]), "every phase has an end time")
        ticks = [m for _, m in live.msgs if m.get("type") == "tick" and m.get("run") == rid]
        check(len(ticks) >= 5, f"live ticks received ({len(ticks)})")
        check(any(t["sessions"].get("Established") == args.routers for t in ticks), "live: all Established seen")
        check(any((t["latency_ms"]["n"] or 0) > 0 for t in ticks), "live: latency joined from samples")
        check(any(t["nodes"] and t["nodes"][0].get("cpu_pct") is not None for t in ticks), "live: node CPU reported")
        states = [m["state"] for _, m in live.msgs if m.get("type") == "state"]
        check(states[:2] == ["preparing", "running"] and states[-1] == "done", f"state events {states}")
        check(any(m.get("type") == "event" for _, m in live.msgs), "events streamed")
        files = {f["name"] for f in c.get(f"/api/runs/{rid}/files").json()}
        need = {"scenario.json", "meta.json", "report.json", "summary.txt", "live.jsonl"} | {f"result-{n}.json" for n in NODES}
        check(need <= files, f"run folder complete (missing {sorted(need - files)})")
        check(c.get(f"/api/runs/{rid}/report").json()["sessions"]["established"] == args.routers, "report.json served")
        fg = c.get(f"/api/runs/{rid}/figures")
        fj = fg.json() if fg.status_code == 200 else {}
        check(fg.status_code == 200 and all(f"f{i}" in fj for i in range(1, 13)), f"figures F1-F12 written ({fg.status_code})")
        check(fj and max(fj["f2"]["all"]) > 99 and fj["f1"]["curve"][-1][1] == args.routers and fj["f3"]["announce"]["n"] > 0
              and len(fj["f8"]["rows"]) == args.routers and len(fj["f9"]["phases"]) == 4 and len(fg.content) < 400_000,
              f"figure data: F2 reaches {max(fj['f2']['all']) if fj else None} %, {len(fg.content)} bytes")
        check(any(e[2] == "up" for e in fj.get("f9", {}).get("sessions", [])), "session events from the agents (F9)")
        if snmp_port:
            sn = [json.loads(x) for x in c.get(f"/api/runs/{rid}/files/dut-snmp.jsonl").text.splitlines() if x.strip()]
            check(len(sn) >= 3 and all(x.get("if") and x["bgp"]["established"] == args.routers for x in sn),
                  f"U5 SNMP polls during the run ({len(sn)}, {sn[-1].get('bgp') if sn else None})")
            ds = c.get(f"/api/runs/{rid}/report").json().get("dut_snmp") or {}
            check(ds.get("answered", 0) >= 3 and ds.get("in_mbps_max") is not None, f"U5 SNMP summary in the report {ds}")
            check(len(fj["f10"]["snmp"]) >= 3 and fj["f10"]["source"] == "snmp" and fj["f10"]["rows"], "F10 from SNMP, F10b port and BGP")
            everything = json.dumps(c.get(f"/api/runs/{rid}").json()) + c.get(f"/api/runs/{rid}/files/scenario.json").text \
                + "".join(c.get(f"/api/runs/{rid}/files/{f}").text for f in ("meta.json", "report.json", "dut-snmp.jsonl"))
            check(SNMP_COMMUNITY not in everything and SNMP_COMMUNITY not in (work / "controller.log").read_text(),
                  "SNMP community not stored")
            t_ok = c.post("/api/dut/snmp", json={"dut": {"ip": DUT_IP, "snmp": True, "snmp_host": "127.0.0.1",
                                                          "snmp_port": snmp_port, "snmp_community": SNMP_COMMUNITY}}).json()
            check(t_ok["ok"] and t_ok["system"]["name"] == "tgen-snmp-test" and t_ok["poll"]["bgp"]["established"] == args.routers,
                  "U5 Test button: system and one poll")
            t_bad = c.post("/api/dut/snmp", json={"dut": {"ip": DUT_IP, "snmp_host": "127.0.0.1", "snmp_port": snmp_port,
                                                           "snmp_community": "wrong"}}).json()
            check(not t_bad["ok"] and "no answer" in t_bad["error"], "U5 wrong community reported")
            t_none = c.post("/api/dut/snmp", json={"dut": {"ip": DUT_IP}}).json()
            check(not t_none["ok"] and "community" in t_none["error"], "U5 missing community reported")
        else:
            print("  SKIP  U5 SNMP: snmpd not installed")
        check(c.get(f"/api/runs/{rid}/files/..%2Fcontroller.db").status_code == 404, "no path traversal")
        check(len(c.get(f"/api/runs/{rid}/ticks").json()) >= 5, "ticks stored in SQLite")
        st = [n["state"] for n in c.get("/api/cluster").json()["nodes"]]
        check(all(x == "idle" for x in st), f"agents idle after the run {st}")
        lo = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", "lo"], capture_output=True, text=True).stdout
        check(not any(r_["ip"] + "/32" in lo for r_ in meta["routers"]), "router addresses removed")
        h = c.get("/api/health").json()
        check(h["run_max"]["api_p95_ms"] < 500 and h["run_max"]["loop_lag_ms"] < 2000, f"AC6 figures {h['run_max']}")
        check(not h["violations"], f"no AC6 violations {h['violations']}")

        # --- run 2: stepped churn and a flap, stopped by the user
        print("run 2: churn + flap, then stop", flush=True)
        sc2 = quick.model_copy(deep=True)
        sc2.name = "e2e stop"
        sc2 = Scenario.model_validate(sc2.model_dump() | {"phases": [
            {"type": "establish"}, {"type": "announce", "timeout_s": 60},
            {"type": "churn", "rate": 5, "step": {"add": 5, "every_s": 3, "max": 15}, "duration_s": 9},
            {"type": "flap", "kind": "reset", "routers": 2, "down_s": 2, "duration_s": 6},
            {"type": "steady", "duration_s": 120}, {"type": "teardown"}]})
        rid2 = c.post("/api/runs", json={"scenario": sc2.model_dump()}).json()["id"]
        check(c.post("/api/runs", json={"scenario": quick.model_dump()}).status_code == 409, "second run refused (409)")
        t0 = time.time()
        while time.time() - t0 < 90:
            ph = [p["type"] for p in c.get(f"/api/runs/{rid2}").json()["phases"]]
            if "steady" in ph:
                break
            time.sleep(1)
        run2 = c.get(f"/api/runs/{rid2}").json()
        churn = [p for p in run2["phases"] if p["type"] == "churn"]
        check(bool(churn) and churn[0]["end_ms"] - churn[0]["at_ms"] >= 8500, "stepped churn ran its duration")
        flap = [p for p in run2["phases"] if p["type"] == "flap"]
        check(bool(flap) and len(flap[0]["params"].get("selected", [])) == 2, "flap selected 2 routers")
        t_stop = time.time()
        check(c.post(f"/api/runs/{rid2}/stop").status_code == 200, "stop accepted")
        st = [n["state"] for n in c.get("/api/cluster").json()["nodes"]]
        check(time.time() - t_stop < 2 and all(x in ("finished", "idle") for x in st),
              f"agents stopped within 1 s of the request ({st})")
        run2 = wait_state(c, rid2, ("done", "failed", "stopped"), 120)
        check(run2["state"] == "stopped", f"run 2 ended stopped ({run2['state']})")
        check(any("stopped" in e["text"] for e in run2["events"]), "stop recorded as an event")
        check((run2.get("summary") or {}).get("resets") == 0, "flap resets counted as planned, not unexpected")
        check(len(c.get("/api/runs").json()) == 2, "history lists both runs")
        check(c.delete(f"/api/runs/{rid2}").status_code == 200 and c.get(f"/api/runs/{rid2}").status_code == 404,
              "finished run deleted")

        # --- P6f: MRT import (upload, scan, preview) and a quick check on BIRD with the imported prefixes
        print("P6f: MRT import and quick check", flush=True)
        mrt_quick(c, quick, args.routers)

        # --- run 3: a Cisco DUT configured by the controller (netmiko mock: IOS config -> BIRD)
        print("run 3: Cisco DUT (mock) configured by the controller", flush=True)
        subprocess.run(["kill", (work / "bird.pid").read_text().strip()], check=False)   # frees port 179
        time.sleep(1)
        pv = c.post("/api/duts/sim-asr/preview", json={"routers": 6}).json()
        check(pv.get("ok") and "router bgp" in pv.get("config", ""), "DUT preview renders IOS config")
        sc3 = Scenario.model_validate({
            "name": "e2e cisco mock", "dut": {"profile": "sim-asr", "mrai": 0, "poll_s": 3},
            "routers": routers_block(6, 200),
            "phases": [{"type": "establish", "timeout_s": 60}, {"type": "announce", "timeout_s": 60},
                       {"type": "steady", "duration_s": 6}, {"type": "withdraw", "timeout_s": 60}]})
        rid3 = c.post("/api/runs", json={"scenario": sc3.model_dump()}).json()["id"]
        run3 = wait_state(c, rid3, ("done", "failed", "stopped"), 240)
        check(run3["state"] == "done", f"run 3 done ({run3['state']}, {run3.get('error')})")
        s3 = run3.get("summary") or {}
        check(s3.get("sessions") == "6/6" and s3.get("missing") == 0, f"Cisco mock: sessions {s3.get('sessions')}, "
              f"missing {s3.get('missing')}")
        check(any(g["passed"] is None for g in s3.get("gate", [])), "attribute checks are INFO on a real device")
        f3 = {f["name"] for f in c.get(f"/api/runs/{rid3}/files").json()}
        check({"dut-config.ios", "dut-sessions.jsonl", "dut-bgp.log"} <= f3, f"DUT files in the run folder {sorted(f3)}")
        check("advertisement-interval 0" in c.get(f"/api/runs/{rid3}/files/dut-config.ios").text, "MRAI 0 pushed")
        check("dummy" not in json.dumps(c.get(f"/api/runs/{rid3}").json()), "DUT password not stored")
        t = c.post("/api/duts/sim-asr/test", json={}).json()
        check(t.get("ok") and t.get("tgen_neighbours") == 0, f"tgen neighbours removed after the run ({t.get('tgen_neighbours')})")

        # --- run 4: a test scheme (P3c-2) on the Cisco mock: test, smoke, rate series, scale ladder
        print("run 4: test scheme on the Cisco mock", flush=True)
        live = Live(c.cookies["tgen_session"])
        live.start()
        live.ready.wait(5)
        pl = c.post("/api/schemes/plan", json={"devices": ["sim-asr"], "steps": ["test", "smoke", "series", "scale"],
                                              "pause_s": 2}).json()
        check(pl["sim-asr"]["estimate_total_s"] > 0 and pl["sim-asr"]["scale"] == [[12, 500], [24, 500]], "scheme plan and estimate")
        topo = c.get("/api/topology").json()
        check(len(topo["nodes"]) == 6 and topo["nodes"][0]["controller"] and topo["devices"][0]["bgp_ip"] == "10.100.0.111"
              and "password" not in json.dumps(topo), "topology: nodes, devices, no secrets")
        r = c.post("/api/schemes", json={"devices": [{"profile": "sim-asr", "password": "dummy"}],
                                         "steps": ["test", "smoke", "series", "scale"], "pause_s": 2, "stop_on_failure": True})
        check(r.status_code == 202, f"scheme accepted ({r.status_code} {r.text[:200]})")
        sid = r.json()["id"]
        check(c.post("/api/schemes", json={"devices": [{"profile": "sim-asr"}]}).status_code == 409, "second scheme refused (409)")
        time.sleep(3)
        check(c.post("/api/runs", json={"scenario": sc3.model_dump()}).status_code == 409, "single run refused during a scheme")
        t0 = time.time()
        while time.time() - t0 < 900:
            sd = c.get(f"/api/schemes/{sid}").json()
            if sd["state"] != "running":
                break
            time.sleep(3)
        live.stop = True
        live.join(3)
        check(sd["state"] == "done", f"scheme done ({sd['state']}, {sd.get('error')})")
        pg = sd["progress"]["sim-asr"]
        check({k: v["state"] for k, v in pg.items()} == {"conn": "passed", "smoke": "passed", "series_device": "passed",
                                                          "series_zero": "na", "scale": "passed"},
              "progress grid: " + ", ".join(f"{k}={v['state']} {v['detail']}" for k, v in pg.items()))
        res = sd["results"]["sim-asr"]
        check(len(res["series"]["default"]["rows"]) >= 1 and all("past_knee" in x for x in res["series"]["default"]["rows"]),
              "series rows judged by the knee rule")
        check(len(res["scale"]) == 2 and sd["compare"][0]["largest_scale"] == "24 × 500", f"scale ladder {sd['compare'][0].get('largest_scale')}")
        check(len(sd["runs"]) == 5 and all(c.get(f"/api/runs/{x}").json()["state"] == "done" for x in sd["runs"]),
              f"every scheme step is a run in History ({len(sd['runs'])})")
        check(sd["knee"] and sd["knee"][0]["points"], "knee chart series")
        check("dummy" not in json.dumps(sd) and "dummy" not in json.dumps(c.get("/api/schemes").json()), "scheme stores no password")
        check(any(m.get("type") == "scheme" for _, m in live.msgs), "scheme progress streamed on /ws/live")
        # stop a scheme in its smoke run
        sid2 = c.post("/api/schemes", json={"devices": [{"profile": "sim-asr", "password": "dummy"}],
                                            "steps": ["smoke", "scale"], "pause_s": 0}).json()["id"]
        time.sleep(8)
        check(c.post(f"/api/schemes/{sid2}/stop").status_code == 200, "scheme stop accepted")
        t0 = time.time()
        while time.time() - t0 < 120 and c.get(f"/api/schemes/{sid2}").json()["state"] == "running":
            time.sleep(1)
        sd2 = c.get(f"/api/schemes/{sid2}").json()
        check(sd2["state"] == "stopped" and sd2["progress"]["sim-asr"]["scale"]["state"] == "skipped",
              f"scheme stopped, rest skipped ({sd2['state']})")
        check(c.post("/api/runs", json={"scenario": sc3.model_dump()}).status_code == 202, "single runs allowed again")
        wait_state(c, c.get("/api/runs").json()[0]["id"], ("done", "failed", "stopped"), 240)

        # --- P3c-3: limits, report extras, password, node status and agent restart
        print("P3c-3: settings, report extras, password, agent restart", flush=True)
        lim = c.get("/api/settings/limits").json()
        check(lim["limits"]["max_routers"] == 180 and lim["limits"]["max_duration_s"] == 600, f"safety limits with defaults {lim['limits']}")
        r = c.put("/api/settings/limits", json=lim["limits"] | {"max_routers": 5, "subnet_allow": ["10.100.0.0/24"]})
        check(r.status_code == 200 and r.json()["limits"]["max_routers"] == 5, "limits saved")
        r = c.post("/api/runs", json={"scenario": sc3.model_dump()})
        check(r.status_code == 422 and "safety limit" in r.text, f"run above the router limit refused ({r.status_code})")
        check(c.put("/api/settings/limits", json=lim["limits"] | {"subnet_allow": ["not-a-net"]}).status_code == 422, "bad subnet refused")
        c.put("/api/settings/limits", json=lim["limits"])
        done = [x for x in c.get("/api/runs").json() if x["state"] == "done"][0]["id"]
        check(c.put(f"/api/runs/{done}/notes", json={"notes": "setup note ž"}).status_code == 200
              and c.get(f"/api/runs/{done}").json()["notes"] == "setup note ž", "report notes saved (X5)")
        csv_ = c.get(f"/api/runs/{done}/report.csv")
        check(csv_.status_code == 200 and "sessions.established" in csv_.text and "gate." in csv_.text and "setup note" in csv_.text, "report CSV export")
        rg = c.post(f"/api/runs/{done}/regenerate", timeout=120)
        check(rg.status_code == 200 and rg.json()["summary"]["sessions"], f"report regenerated (X6) ({rg.status_code})")
        check(any("regenerated" in e["text"] for e in c.get(f"/api/runs/{done}").json()["events"]), "regeneration recorded as an event")
        # P5: DUT log (L1-L6) — the mock DUT's BIRD log, an upload, the settings, removal
        dl = c.get(f"/api/runs/{done}/dutlog").json()
        check(not dl.get("missing") and dl["files"] and dl["files"][0]["file"] == "dut-bgp.log" and dl["platform"] == "bird",
              f"DUT log parsed ({dl.get('platform')}, {dl.get('events')} events, offset {dl.get('offset_source')} {dl.get('offset_s')})")
        check(dl.get("events", 0) > 0 and dl["offset_source"] == "auto" and abs(dl["offset_s"] - round(dl["offset_s"] / 900) * 900) < 2,
              f"DUT session events aligned to our clock (BIRD local time) {dl.get('counts')}")
        check(any(g["name"] == "DUT log" for g in c.get(f"/api/runs/{done}/report").json()["gate"]), "DUT log INFO row in the verdict")
        check(len(c.get(f"/api/runs/{done}/figures").json()["f9"]["dut_log"]) > 0, "F9 DUT log lane filled")
        up = c.post(f"/api/runs/{done}/dutlog/files", params={"name": "../evil syslog.log"}, content=b"Nov 12 20:00:00: %SYS-2-MALLOCFAIL: x\n", timeout=120)
        check(up.status_code == 200 and "evil_syslog.log" in up.json()["uploads"] and len(up.json()["files"]) == 2, f"DUT log uploaded (L1) ({up.status_code})")
        check(c.post(f"/api/runs/{done}/dutlog/files", params={"name": "x.exe"}, content=b"x").status_code == 422, "upload type checked")
        st = c.put(f"/api/runs/{done}/dutlog/settings", json={"platform": "bird", "offset": 12.5}, timeout=120).json()
        check(st["offset_source"] == "manual" and st["offset_s"] == 12.5 and st["settings"]["platform"] == "bird", "DUT log settings applied (L3, L4)")
        check(c.put(f"/api/runs/{done}/dutlog/settings", json={"platform": "junos", "offset": "auto"}).status_code == 422, "bad platform refused")
        c.put(f"/api/runs/{done}/dutlog/settings", json={"platform": "auto", "offset": "auto"}, timeout=120)
        rm = c.delete(f"/api/runs/{done}/dutlog/files/evil_syslog.log", timeout=120)
        check(rm.status_code == 200 and rm.json()["uploads"] == [], "uploaded DUT log removed")
        check(c.post("/api/password", json={"current": "wrong-password", "new": "another-password-1"}).status_code == 403, "password change needs the current password")
        check(c.post("/api/password", json={"current": PASSWORD, "new": "short"}).status_code == 422, "new password at least 10 characters")
        check(c.post("/api/password", json={"current": PASSWORD, "new": "another-password-1"}).status_code == 200, "password changed (S6)")
        c2 = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", timeout=30)
        check(c2.post("/api/login", json={"password": "another-password-1"}).status_code == 200, "login with the new password")
        c2.post("/api/password", json={"current": "another-password-1", "new": PASSWORD})
        check(c2.post("/api/login", json={"password": PASSWORD}).status_code == 200, "password changed back")
        check(c2.get("/api/runs").status_code == 200, "the browser that changed the password stays logged in")
        check(c.get("/api/runs").status_code == 401, "a password change ends the other sessions (P7c)")
        c.post("/api/login", json={"password": PASSWORD})
        # --- P7c: storage, pins, security headers, WebSocket origin
        sto = c.get("/api/settings/storage").json()
        check(sto.get("runs", 0) >= 3 and sto.get("disk_free", 0) > 0, f"storage usage ({sto.get('runs')} runs)")
        check(c.put(f"/api/runs/{done}/pin", json={"pinned": True}).json().get("pinned") is True
              and c.get(f"/api/runs/{done}").json().get("pinned") is True, "run pinned")
        lim = c.get("/api/settings/limits").json()["limits"]
        c.put("/api/settings/limits", json=lim | {"keep_runs": 1, "keep_runs_gb": 0, "keep_mrt": 1})
        before = {r["id"] for r in c.get("/api/runs?limit=500").json()}
        pr = c.post("/api/settings/storage/prune").json()
        after = {r["id"] for r in c.get("/api/runs?limit=500").json()}
        check(done in after and len(after) == len(before) - len(pr["runs"]) and pr["runs"],
              f"retention deleted {len(pr['runs'])} runs, kept the pinned one")
        c.put("/api/settings/limits", json=lim)
        hdr = c.get("/").headers
        check("script-src 'self'" in hdr.get("content-security-policy", "") and hdr.get("x-frame-options") == "DENY",
              "security headers (CSP, no framing)")
        try:
            from websockets.sync.client import connect as ws_connect
            try:
                with ws_connect(f"ws://127.0.0.1:{PORT}/ws/live", origin="https://evil.example",
                                additional_headers={"Cookie": f"tgen_session={c.cookies.get('tgen_session')}"}) as w:
                    w.recv(timeout=3)
                    cross = "open"
            except Exception as e:  # noqa: BLE001
                cross = str(e)
            check("4403" in cross or "HTTP 403" in cross, f"cross-site WebSocket refused ({cross[:80]})")
        except ImportError:
            print("  (websockets not installed: cross-site WebSocket check skipped)")
        cl = c.get("/api/cluster").json()["nodes"]
        check(all(n.get("host") and n["host"].get("mem_total_mb") and "link" in n["host"] for n in cl), "node status: memory, link (agent 0.4.2)")
        check(c.post("/api/nodes/CMNODE09/restart").status_code == 404, "restart of an unknown node refused")
        check(c.post("/api/nodes/CMNODE06/restart").status_code == 200, "agent restart accepted (S1)")
        try:
            rc = next(p for p in procs if f"127.0.0.1:{ports['CMNODE06']}" in p.args).wait(timeout=10)
        except subprocess.TimeoutExpired:
            rc = None
        check(rc == 75, f"agent exited with 75 for systemd to restart it ({rc})")

        # --- lock-out last: it blocks this address
        for _ in range(5):
            c.post("/api/login", json={"password": "wrong"})
        check(c.post("/api/login", json={"password": PASSWORD}).status_code == 429, "lock-out after 5 failures")
        c.post("/api/logout")
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=15)
            except subprocess.TimeoutExpired:
                p.kill()
        pid = work / "bird.pid"
        if pid.exists():
            subprocess.run(["kill", pid.read_text().strip()], check=False)
        subprocess.run(["pkill", "-f", f"bird -c {work}/"], check=False)
        for ip in (DUT_IP, "10.100.0.111"):
            subprocess.run(["ip", "addr", "del", f"{ip}/32", "dev", "lo"], check=False, capture_output=True)
    print(f"\n{'FAILED: ' + str(len(FAILS)) if FAILS else 'ALL PASSED'}  (logs in {work})")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
