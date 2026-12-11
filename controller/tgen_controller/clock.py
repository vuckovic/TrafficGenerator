# SPDX-License-Identifier: MIT
"""AC5 (P7a, doc 12): how well the cluster's clocks agree, recorded in every BGP run.

Two figures per node:
* chrony's own estimate of the node's offset from NTP time (`chronyc -c tracking` on the
  node, through the agent's GET /v1/clock, agent 0.9.0);
* the controller's estimate of the node's offset from the controller's clock: the request is
  timed and the sample with the shortest round trip is used, offset = agent time - midpoint,
  uncertainty = half the round trip.

AC5 passes when every chrony offset (controller included) and every measured offset, less its
uncertainty, is below 1 ms. Latencies are then stated with ± 1 ms.
"""
from __future__ import annotations

import asyncio
import subprocess
import time

AC5_MS = 1.0
SAMPLES = 7


def controller_chrony() -> dict | None:
    try:
        out = subprocess.run(["chronyc", "-c", "tracking"], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return parse_tracking(out)


def parse_tracking(line: str) -> dict | None:
    f = line.strip().split(",")
    if len(f) < 14:
        return None

    def num(s):
        try:
            return float(s)
        except ValueError:
            return None
    return {"ref": f[1], "stratum": num(f[2]), "system_offset_s": num(f[4]), "last_offset_s": num(f[5]),
            "rms_offset_s": num(f[6]), "root_delay_s": num(f[10]), "root_dispersion_s": num(f[11]), "leap": f[13]}


async def node_clock(agent) -> dict:
    best = None
    chrony = None
    for i in range(SAMPLES):
        t0 = time.time_ns()
        try:
            r = await agent._req("GET", "/v1/clock" + ("" if i == 0 else "?chrony=0"), timeout=3)
        except Exception as e:  # noqa: BLE001 - an agent before 0.9.0 has no /v1/clock
            return {"error": str(e)[:160]}
        t1 = time.time_ns()
        if i == 0:
            chrony = r.get("chrony")
            continue           # the first call runs chronyc and is slow: not a timing sample
        rtt = (t1 - t0) / 1e6
        off = (r["now_us"] * 1000 - (t0 + t1) / 2) / 1e6
        if best is None or rtt < best[0]:
            best = (rtt, off)
        await asyncio.sleep(0.01)
    return {"offset_ms": round(best[1], 3), "uncertainty_ms": round(best[0] / 2, 3), "rtt_ms": round(best[0], 3),
            "chrony": chrony}


async def measure(agents) -> dict:
    res = await asyncio.gather(*(node_clock(a) for a in agents))
    return {"t_ms": int(time.time() * 1000), "controller": await asyncio.to_thread(controller_chrony),
            "nodes": {a.node.name: r for a, r in zip(agents, res)}}


def ac5(clock: dict | None) -> dict:
    """{passed, detail, max_offset_ms, max_chrony_ms} over the samples taken (start and end).
    FAIL if anything measured is >= 1 ms; INFO if a node (or chrony) could not be measured."""
    if not clock or not clock.get("samples"):
        return {"passed": None, "detail": "no clock samples"}
    meas, chrony, missing = [], [], set()
    for s in clock["samples"]:
        c = s.get("controller")
        if c and c.get("system_offset_s") is not None:
            chrony.append((abs(c["system_offset_s"]) * 1000, "controller"))
        else:
            missing.add("controller chrony")
        for n, r in s["nodes"].items():
            if r.get("error") or r.get("offset_ms") is None:
                missing.add(n)
                continue
            meas.append((max(0.0, abs(r["offset_ms"]) - r["uncertainty_ms"]), n))
            ch = r.get("chrony")
            if ch and ch.get("system_offset_s") is not None:
                chrony.append((abs(ch["system_offset_s"]) * 1000, n))
            else:
                missing.add(f"{n} chrony")
    if not meas:
        return {"passed": None, "detail": "agents without /v1/clock (need agent 0.9.0)"}
    wm, wc = max(meas), max(chrony, default=(0.0, "-"))
    detail = (f"largest offset to the controller {wm[0]:.3f} ms beyond its uncertainty ({wm[1]}); "
              f"largest chrony offset {wc[0]:.3f} ms ({wc[1]}); needs < {AC5_MS:g} ms; latencies are given with ± 1 ms")
    if missing:
        detail += "; not measured: " + ", ".join(sorted(missing))
    ok = wm[0] < AC5_MS and wc[0] < AC5_MS
    return {"passed": False if not ok else (None if missing else True), "detail": detail,
            "max_offset_ms": round(wm[0], 3), "max_chrony_ms": round(wc[0], 3)}
