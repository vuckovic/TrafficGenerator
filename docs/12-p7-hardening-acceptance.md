# 12 — P7 hardening and acceptance: plan

Status: **approved 2026‑12‑11** (Q1–Q4 as recommended: P7a → P7c → P7b → P7d, P7e optional; AC6 full load = 60 × 10k against BIRD with 1 Gbit/s traffic into CMNODE06 at the same time; guide in English). **P7a built** (§6).

Spec references: §2 acceptance criteria AC1–AC6, §10 safety, §14 milestone P7 ("hardening, user guide, validation on the real DUTs → final acceptance"), D4 (MRT; real AS paths deferred to P7 by Q3 of doc 11).

## 1. Where we stand (2026‑12‑11)

P1–P6 are closed. Evidence per acceptance criterion:

| AC | What it asks | Evidence so far | Gap |
|---|---|---|---|
| AC1 | every node takes part | every BGP run plans routers on CMNODE01–05 (CMNODE06 is the BIRD DUT); traffic runs use 5 senders + the CMNODE06 sink | no single report shows all six nodes working in one run |
| AC2 | ≥ 940 Mbit/s L2 for 10 min, loss < 0.1 % | r‑20261210‑113105 (IMIX 940 Mbit/s, 0 of 213.5 M lost); r‑20261210‑150356 (BGP stateless 952 Mbit/s, 0 lost) | — |
| AC3 | node CPU p95 ≤ 70 % | same runs: senders 21–22 %, sink 19–30 % | — |
| AC4 | 60 × 10 000 established and measured; send lag p99 < 10 ms | P2 gate (60 × 10k, tools) and P3 gate r‑20261208‑132630 (via the controller, conv 18.5 s) | send lag is "n/a (max‑rate mode)" in max‑rate runs; a paced full‑scale run proves the lag figure |
| AC5 | chrony offset < 1 ms, latency ± 1 ms stated | the controller refuses to start when an agent's clock differs by more than 50 ms | the report does not record the chrony offsets nor state the uncertainty |
| AC6 | UI p95 < 500 ms, live delay < 2 s, CMNODE01 ≤ 70 % CPU and 11.2 GB **under full load** | P3 gate: API p95 103 ms at 60 × 10k | "full load" with BGP and 1 Gbit/s at the same time was never run |

**Real DUTs:** all three were benchmarked (P2–P5, P6d on the ASR‑920). Open from the 2026‑12‑08 evaluation: the MikroTik knee is inconsistent between series, the Cisco knees were not reached (the generator's top rate was below them), and the Resilience preset with data plane ran on the ASR‑920 only.

**Small things seen in P6:** an empty SSH user on a Custom device silently becomes `root` (Dule's MRT run, 2026‑12‑11); SSH tries to write `known_hosts` into the read‑only `/opt/tgen/.ssh` under the service sandbox; doc 05 still says the Cisco DUTs are untested; MRT dumps and runs are never cleaned up.

## 2. Sub‑phases

| Step | What | Done when |
|---|---|---|
| **P7a Acceptance run** | An **Acceptance** preset and an acceptance section in the report: one BGP run at full scale (60 × 10k, paced so send lag is measured) with data‑plane traffic through the DUT at the highest rate it forwards, every node working, the chrony offset of every node recorded in the report header with the ± 1 ms statement (AC5), AC6 measured during the run. One row per AC with PASS/FAIL and the evidence. | A report with AC1–AC6 all PASS (AC2/AC3 may cite the P6 runs if the DUT cannot forward 1 Gbit/s) |
| **P7b Real‑DUT validation** | A test scheme on MikroTik, ASR‑920 and 1841: smoke, rate series with knee, Resilience (3‑router flap) with data plane where the DUT forwards. Find why the MikroTik knee moves (repeat series, CPU on the DUT, MRAI). Push the Cisco series past its knee (higher rate, more routers, smaller UPDATEs). Comparison report for the paper. | A comparison report of all three DUTs with knees and F11, and a written explanation of the MikroTik knee |
| **P7c Hardening** | `known_hosts` in `/var/lib/tgen`; the default SSH user shown in the DUT form and checked before a run starts; retention for runs and MRT dumps (keep the last N or N GB, pinned runs kept); a backup/restore command for `/var/lib/tgen`; controller and agent restart during a run tested on the cluster; the Debian package versions the controller was tested with recorded, and a startup check that warns on others; a security pass (login, lock‑out, cookies, upload limits, path checks, URL fetch); doc 05 and README brought up to date. | Every item ticked in this doc, the e2e and UI tests extended and passing |
| **P7d User guide** | `docs/user-guide.md`: install and update (Ansible), first login, each tab with screenshots, running a benchmark, traffic, MRT, reading the report and F1–F12, the safety limits, troubleshooting (the errors seen so far). | Dule can run every preset from the guide alone |
| **P7e Real AS paths for MRT (optional)** | A per‑prefix attribute store in the agent (AS_PATH and ORIGIN per prefix from the dump, the router's ASN prepended), so imported routes look like the real Internet table. | MRT Quick check on BIRD with the dump's paths visible in `birdc show route` |

## 3. Risks

- **Full load through a real DUT.** Only the ASR‑920 forwards near 1 Gbit/s, and its hardware FIB holds far fewer than 600 000 routes. AC6 "full load" therefore either uses BIRD on CMNODE06 for the 60 × 10k control plane plus traffic into CMNODE06's own sink (BIRD forwarding in software is not needed: the sink counts what arrives), or the ASR‑920 at a smaller scale. Q2 decides.
- **The Cisco knees may be above what one router per node can send.** Then the series needs more routers per node and smaller UPDATEs, and the report says where the generator's limit was.
- **AS paths (P7e)** change the agent's memory per prefix (about 40 B more on average); 600 000 routes stay well within the nodes' RAM, but the agent tests and the P2 gate must be repeated.

## 4. What changes where

- Agent: only P7e (attribute store) and possibly a higher top rate for P7b.
- Controller: Acceptance preset and report section, chrony offsets per node (the agents already report `now_ms`; the offset estimate comes from `chronyc tracking` over the agent API or SSH), retention, backup command, SSH defaults.
- UI: acceptance section in the report, retention settings, DUT form hints.
- Docs: 05, 08, 09, README, this doc, the user guide.

## 5. Questions for you

- **Q1. Order:** P7a → P7c → P7b → P7d, with P7e last and optional. P7a first, because it closes the spec's acceptance and shows what else is missing. OK?
- **Q2. AC6 full load:** (a) BGP 60 × 10k against BIRD on CMNODE06 in the route‑server role, with a traffic run into CMNODE06's sink **at the same time** (the engine would allow one BGP run plus one traffic run together) — recommended, it is the heaviest load the cluster can generate; or (b) one Router‑role run through the ASR‑920 at the scale its FIB holds, with data‑plane traffic at the rate it forwards.
- **Q3. Real AS paths for MRT (P7e):** build it in P7 (useful if the paper compares DUT behaviour with Internet‑like paths), or leave it out?
- **Q4. User guide language:** English only (recommended; the UI is already bilingual), or English and Serbian?

## 6. P7a — what is built (agent 0.9.0, 2026‑12‑11)

- **Full‑load traffic beside a BGP run** (scenario `load`, the same fields as a traffic run): the senders send into the sink from the moment every session is Established until teardown (or the end of the phases, or Stop). It uses the agents' traffic API like a traffic run, writes `load-send-*.json` / `load-sink-*.json`, and the report gets `report.load` (totals, per node, sink, AC2 rows) and two gate rows "full load: AC2 …". Not together with `dataplane` (they share the agents' traffic slots). This is the AC6 full load of Q2 (a): BGP 60 × 10k against BIRD on CMNODE06 and 992 Mbit/s IMIX into CMNODE06's sink.
- **Clocks (AC5):** agent 0.9.0 has `GET /v1/clock` (µs time and `chronyc -c tracking`). The controller samples every agent at the start and the end of each BGP run: chrony's offset per node and its own, plus the offset to the controller from the fastest of 6 timed requests (± half its round trip). `meta.clock`, `report.clock`, an event per sample.
- **Agent API latency:** the agent's HTTP server now sets TCP_NODELAY. Before, every reply waited about 40 ms (Nagle + delayed ACK on headers and body), on the cluster too; status and stats calls are now sub‑millisecond on the LAN.
- **`report.acceptance`** on every BGP run: one row per AC1–AC6 with PASS / FAIL / INFO and the evidence (`controller/tgen_controller/acceptance.py`). INFO means the run cannot show it: AC2 needs the full load and ≥ 10 minutes, AC4 the target scale and a paced announce (send lag), AC6 the full load.
- **Acceptance preset:** establish, announce at 1 000 prefixes/s per router (paced, so the send lag is measured), steady 620 s, teardown. In the UI it also sets 60 routers × 10 000 prefixes and turns on full‑load traffic at 992 Mbit/s IMIX into CMNODE06.
- **UI:** a "Full‑load traffic beside the run" card under the data‑plane card (rate, frame size, sink; the other nodes send, CMNODE01 never sinks), a "Full load" figure in the live hero card, the acceptance table in the report, and a full‑load row in the key figures.

**Tested here:** controller e2e 114 checks pass (now with the acceptance rows); a run with full load in network namespaces (3 agents, BIRD as router, 200 Mbit/s IMIX into the third node): 0 of 3.8 M frames lost, AC1/AC3/AC5/AC6 PASS, AC2/AC4 INFO (short run, small scale); agent unit tests 35/35; browser check of the card, the preset and the report section.

**On the cluster (P7a "done when"):** rebuild the agents (0.9.0), deploy, then Benchmark tab: device BIRD on CMNODE06 (SSH host 192.168.100.16, user vuckovic), role Route server, preset **Acceptance (AC1–AC6)**, Start. About 12 minutes. The report's acceptance table should show six PASS rows.
