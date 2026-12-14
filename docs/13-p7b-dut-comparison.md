# 13 — P7b: comparison of the three hardware DUTs

Measured 2026‑12‑14 on the cluster (agent 0.9.0, controller after PRs 16–19). All three devices in the **Router** role (each adds its AS and sets itself as next hop). Knee rule: `tools/tgen/knee.py` (output below 0.9 × offered, or receivers incomplete more than 5 s + MRAI after the last send).

| Run | What |
|---|---|
| `s-20261214-131233` | Test scheme, all steps, all three DUTs (ASR‑920 series 20–400/s) |
| `s-20261214-164055` | Rate series again: MikroTik (hold allowed for, PR 17) and 1841 with 6 × 500 |
| `s-20261214-210650` | 1841 rate series up to 512/s per router (PR 18) |
| `r-20261214-232131` | MikroTik, Resilience + data plane 10 Mbit/s IMIX, 12 × 500 |
| `r-20261214-233140` | 1841, Resilience + data plane 10 Mbit/s IMIX, 6 × 500 |
| `r-20261210-143208` | ASR‑920, Resilience + data plane 200 Mbit/s IMIX, 12 × 500 (P6d) |

## 1. Control plane

| Device | MRAI | Sustainable /router | Knee /router | Sustainable deliveries/s | Max output /s | Largest scale passed |
|---|---|---|---|---|---|---|
| ASR‑920 (IOS‑XE 17.15.05), 12 × 1 000 | device default 30 s | ≥ 400 | not reached | ≥ 52 800 | 81 399 | 60 × 1 600 |
| ASR‑920 | 0 s | 100 | **200** | 13 200 | 23 731 | — |
| 1841 (IOS 15.1(4)M10), 6 × 500 | device default 30 s | 16 | **32** | 480 | 495 | 30 × 1 000 |
| 1841 | 0 s | ≥ 512 | not reached (whole table in ~1 s) | ≥ 15 360 | 18 557 | — |
| MikroTik CRS106 (RouterOS 7.11.2), 12 × 100 | none (hold 15–26 s, see §3) | 8 | **10** | 1 056 | 1 034 | 20 × 1 000 |

Findings:
- **The default MRAI, not the CPU, sets the limit on both Ciscos, in opposite directions.** The 1841 keeps up with ≥ 15 k deliveries/s without MRAI but only 480/s with its 30 s default: its batching path is about 30 × slower. The ASR‑920's batching hides its processing limit (knee 200/s per router, about 13–24 k deliveries/s, only visible with MRAI 0).
- **The MikroTik's ceiling is its output rate, about 1 050 prefixes/s**, the same in every run since 2026‑10‑20 (1 053–1 075/s at max rate). The earlier "moving knee" was not a moving limit (§3).
- **Scale:** every ladder step passed; the MikroTik now passes 20 × 1 000, which timed out in October (300 s fixed timeout, since raised by the scheme's estimate).

## 2. Data plane under a 3‑router reset (Resilience preset, F11)

| Device | Traffic | Blackhole (max) | Loss‑derived convergence | BGP convergence | Collateral loss (other routers' traffic) | Run loss |
|---|---|---|---|---|---|---|
| ASR‑920 | 200 Mbit/s IMIX | 8.9–9.2 s | 10.3–10.4 s | 12.2–12.3 s | **104 frames** | — |
| 1841 | 10 Mbit/s IMIX (100 Mb/s port) | 9.8 s | 10.3 s | 11.4–11.6 s | **0** | 2.74 % (all on the 3 reset routers) |
| MikroTik | 10 Mbit/s IMIX | 13.5–18.8 s | 22.3–25.4 s | 44.7–100.5 s | **26 712 frames** (more than the 19 124 lost by the reset routers) | 7.43 % |

Findings:
- On both Ciscos the blackhole is the 10 s the routers are down plus under a second: withdrawal and re‑announcement are fast, the Null0 discard route drops the traffic meanwhile, and nobody else is hurt (ASR‑920 forwards in hardware, the 1841 in its CEF fast path).
- **The MikroTik forwards in software on its single 400 MHz core.** While it reprocesses BGP after the resets it stops forwarding for every destination: collateral loss exceeds the direct loss, and latency p99 reaches 205 ms (1841: 10.8 ms). Its BGP convergence after the reset (45–100 s) includes the update hold of §3.
- The data‑plane safety settings (Null0 / blackhole route for 10/8, ICMP redirects off) were applied and restored on all three devices.

## 3. The MikroTik knee explained

RouterOS 7 has no MRAI setting, but it **holds every update for a fixed time** before sending it: 0.6 s on 2026‑10‑20, 25.7 s on 2026‑10‑22/23, about 15 s on 2026‑12‑14 (`r-20261214-131643`: latency p50 15.1 s, p99 16.7 s at 2/s per router, while the output when it sends is the usual ~1 060/s). The knee rule assumed MRAI 0 and allowed 5 s after the last send, so any run counted as past the knee and the knee appeared at the lowest rate, apparently moving from day to day. With the hold allowed for (`device_mrai_s = 30` in the inventory, PR 17) the knee is stable at 10/s per router = 1 320 offered deliveries/s, just above the ~1 050/s output ceiling. Open: why the hold changes between days (not reset by a reboot on 2026‑12‑14? to check), and why RouterOS sends about 45 % of the announcements twice (96 000 received for 66 000 routes; final tables correct).

## 4. Notes for the paper

- Symmetry angle: announce and withdraw paths, and the behaviour of the same DUT with and without MRAI, are the natural pairs; the 1841 (×30 slower with MRAI) and the ASR‑920 (limit hidden by MRAI) are opposite cases.
- The generator was never the limit: node CPU ≤ 5 % in every P7b run, send lag p99 ≤ 2.9 ms where paced.
