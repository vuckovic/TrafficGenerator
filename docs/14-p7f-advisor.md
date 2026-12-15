# P7f — Advisor: RFC 2544 sweep on the Traffic tab

Status: **built 2026‑12‑14** (Dule chose the offline sweep over an LLM on 2026‑12‑14; the design was agreed for "later" on 2026‑12‑09 while planning P6c).

## 1. What it does

The Advisor answers "which traffic does this DUT forward best, and where does it break?" without anything leaving the lab. It varies one or two Traffic‑tab settings and, for every combination (a **profile**), finds the **throughput**: the highest offered rate the DUT carries without loss, by the RFC 2544 §26.1 binary search.

| Setting | Values (comma separated) | Default values |
|---|---|---|
| Packet size | `imix`, `64`, `64-1518` | 64, 128, 256, 512, 1024, 1518, imix |
| Flows per node | integer | 1, 16, 256, 10000 |
| Protocol mix | `TCP/UDP/ICMP` %, adding up to 100 | 0/100/0, 100/0/0, 60/35/5 |
| Address selection | `random`, `seq` | random, seq |
| DSCP | 0–63 | 0, 46 |
| Traffic shape | as the Shape field (`constant`, `onoff:ON/OFF`, `ramp:…`) | constant, onoff:100/100 |

Everything else (senders, sink, next hop, subnets, ports, TTL, threads, BGP stateless) comes from the Traffic form at the moment the sweep starts. At most 24 profiles.

## 2. Search

Per profile, with top rate *T*, resolution *r* (% of *T*), lowest rate *m* and loss allowed *L* (RFC 2544: 0):

1. Trial at *T*. No loss → throughput ≥ *T* ("no loss at the top rate"), next profile.
2. Otherwise the interval is (highest pass, lowest fail); trial at its middle, until it is narrower than *r* · *T* or the middle is below *m*.
3. Throughput = the highest rate that passed.

A trial is one traffic run of the trial duration (ramp‑up 2 s, 2 s pause after), so at most `1 + ceil(log2(100 / r))` trials per profile: 7 at 2 %. A trial passes when the run ends normally, no sender reports an error and `lost == 0` (or `lost / sent ≤ L`). A run that fails for another reason is retried once at the same rate, then the profile is given up.

**Flags per profile:**
- **senders fell short:** the senders' steady L2 rate was below 97 % of the offered rate (constant shape, TCP/IP). The generator set the limit, so the profile's throughput is what was really sent.
- **the sink also dropped frames:** in a failing trial the sink's ring, softnet backlog or NIC dropped frames, so part of the loss may be the sink's.

## 3. Advice rules

Computed on the controller from the finished profiles; the page translates them.

| Advice | When |
|---|---|
| generator set the worst result | the worst profile is flagged "senders fell short"; it is then left out of the comparisons below |
| best / worst profile | always (worst when there are 2+ profiles and their throughputs differ); ranked by throughput in Mbit/s L1, then p99 latency |
| no profile passed | the best throughput is 0 |
| DUT not the bottleneck | every profile the senders could drive passed at the top rate |
| profile matters | worst < 90 % of best |
| packet‑rate limit | size varied, and the kpps at throughput of the profiles below the top are within ±15 % of their median |
| small frames | size varied, and 64/128 B average < 90 % of the best size |
| few / many flows | flows varied, and the fewest / most flows average < 80 % of the best value |
| shape, DSCP, addresses, mix | that setting varied, and its worst value averages < 90 % of its best |
| generator / sink limited | any profile flagged |
| fair reporting | always: report best and worst together, with the same trial duration |

## 4. Interfaces

- `POST /api/advisor/plan` `{name, base, dims, search}` → profiles, trials at most, estimate (no run).
- `POST /api/advisor` → `{id}` (`a-YYYYMMDD-HHMMSS`); 409 while a run, test scheme or sweep is active.
- `GET /api/advisor`, `GET /api/advisor/{id}`, `POST /api/advisor/{id}/stop`.
- WebSocket message `{"type": "advisor", "sweep": {...}}` after every trial.
- `search`: `max_mbps` (992), `min_mbps` (5), `resolution_pct` (2), `loss_pct` (0), `trial_s` (30, 10–600), `ramp_s` (2), `pause_s` (2).
- Sweeps are kept in the `sweeps` table of `controller.db`; trials are normal runs (History, retention, reports). The sweep holds the engine like a test scheme (`engine.owner`), so nothing else starts meanwhile. A controller restart marks a running sweep failed.

Code: `controller/tgen_controller/advisor.py`, `ui/web/js/advisor.js`, tests `tests/controller/test_advisor.py`.

## 5. Tested here (2026‑12‑14)

- Unit tests: 8 (value parsing, plan checks, the binary search, L2 shares, trial verdicts and flags, the runner against a model DUT that forwards 200 kpps: 64 B ≈ 134 Mbit/s, 512 B ≈ 851, 1518 B at the top rate; the packet‑rate advice at 200 kpps).
- Browser end to end: agents for CMNODE01–05 in the container, CMNODE06 (sink) in its own network namespace, a model DUT in a third namespace (Linux forwarding, `tbf` 100 Mbit/s), controller and Chromium. Sweep of size 64/512/1518, top 300 Mbit/s, 10 % resolution, 10 s trials: 512 B and 1518 B found 93.8 Mbit/s (the tbf limit, 5 trials each); 64 B was limited by the veth senders (flagged, 140 Mbit/s actually sent). A second sweep, size × flows, worked the same. Start buttons are disabled during the sweep, other runs get 409, Apply sets the form, English and Serbian checked.
- **Not yet run on the cluster.** Suggested first check: next hop = the ASR‑920 (10.100.0.200), senders CMNODE01–05, sink CMNODE06, vary packet size 64, 512, 1518, imix, top 992, 30 s trials (about 30 min). The DUT needs a static route for the destination subnet (198.19.0.0/16 by default) towards CMNODE06 (10.100.0.16), and one back for the source subnet is not needed. Without that route every trial loses everything and the advice says "no profile passed".

## 6. First cluster sweep (2026‑12‑15)

`a-20261215-092844`: ASR‑920 as next hop, senders CMNODE01–05, sink CMNODE06, packet size 64 / 512 / 1518 / IMIX, top 992 Mbit/s L1, 2 % resolution, 0 loss, 30 s trials.

| Profile | Throughput (Mbit/s L1) | L2 | kpps | Latency p50 / p99 (µs) | Trials |
|---|---|---|---|---|---|
| 64 B | 325.5 (senders fell short) | 248.0 | 484.4 | 84 / 1 728 | 7 |
| 512 B | ≥ 992 | 954.7 | 233.1 | 136 / 232 | 1 |
| 1518 B | ≥ 992 | 979.1 | 80.6 | 248 / 336 | 1 |
| IMIX | ≥ 992 | 940.0 | 324.7 | 184 / 272 | 1 |

The ASR‑920 forwards line rate with no loss at 512 B, 1518 B and IMIX. At 64 B the five senders reach about 484 kpps together, a third of the 1.49 Mpps line rate, so this sweep does not measure the ASR‑920's 64 B limit. The advice at the time said "small frames lower the throughput"; that was the generator's limit, so since then a profile flagged "senders fell short" is left out of the comparisons.

Second sweep `a-20261215-100242` (ASR‑920, IMIX, flows per node 1 / 16 / 256 / 10 000, top 992): every profile passed at the top rate on the first trial (940.0 Mbit/s L2, 324.7 kpps), p99 latency 184–216 µs. The ASR‑920 forwards IMIX at line rate whatever the flow count, from 5 to 50 000 flows in total. With every throughput equal, the page now marks no worst profile.
