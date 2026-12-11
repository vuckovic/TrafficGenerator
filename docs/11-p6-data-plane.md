# 11 — P6 data plane: build plan

Status: plan **approved 2026‑12‑08** (Q1–Q4 as recommended). **P6a built** (agent 0.5.0, §6); not yet run on the cluster.

Spec references: §8 BGP stateless, §9 data plane, §10.1 safety, §10.2 CMNODE01 reservation, F11, D4 (MRT), D6 (shapes), D7 (L2 and L1, gate on L2). Controls: doc 04, G1, S2, T1–T16, M7, H4.

**Gate for P6 (spec §13):**
- **AC2:** ≥ 940 Mbit/s L2 (L1 also reported) of TCP/IP or BGP‑stateless traffic for 10 min, sink loss < 0.1 %.
- **AC3:** generator CPU, node average ≤ 70 % (p95 over the run) on every node.

## 1. Where we start from

- **Agent 0.4.2** (C++20, Asio): BGP routers on 1–3 pinned threads, the service API (doc 07), GARP for router addresses. It has no data‑plane code yet.
- **Controller 0.1.0:** scenario engine, reports F1–F12, with F11 as a placeholder ("comes with P6"). The Traffic tab is not built.
- **Cluster baseline (doc 02, T09):** 5 senders → CMNODE06 reached 945 Mbit/s with iperf3 TCP at 0 % loss, with the receiver at 66 % CPU. That was kernel TCP with 1500 B packets; P6 crafts its own frames.
- **Today's runs (2026‑12‑08):** the P3 and P5 gates passed. In BIRD's route‑server role, the 60 × 10k run converged in 18.5 s with node CPU ≤ 8 %, so the cores have plenty of room for data‑plane workers.

## 2. Design

### 2.1 Transmit engine (agent, `dataplane.cpp`)

- **Socket:** `AF_PACKET` with a `PACKET_TX_RING` (TPACKET_V2), one ring per TX thread, and `PACKET_QDISC_BYPASS`. Frames are written into the ring and flushed with one `send()` per batch.
- **Templates:** built once at load time, one per flow (T12, default 10,000 flows per node), covering Ethernet, IPv4 and TCP/UDP/ICMP. Per packet only the marker, IP ID and checksums change, with checksums updated incrementally (RFC 1624).
- **Sizes (T11):** fixed, range, or IMIX 7:4:1 (64 / 594 / 1518 B frames). The order is a precomputed shuffled cycle, so the mix holds within every 12 frames.
- **Pacing:** a token bucket on L1 bytes (frame + 20 B preamble/IFG), refilled every 100 µs and sent in batches of at most 32 frames. That keeps bursts smaller than the switch's per‑port buffer.
- **Shapes (T15, D6):** constant, on/off (ms/ms) and ramp, as a rate function the bucket follows.
- **Marker (T14):** 24 bytes at the start of the payload: magic, run id, node, flow, group, a sequence number per flow, and the TX time in ns. The marker is what makes loss, reordering, latency and F11 measurable.
- **Threads:** 1 TX thread per node by default, pinned to the highest core in the plan's core list, with a second one if the rate needs it. On CMNODE01 the thread stays inside cores 1–3 and the 280 % quota (§10.2).
- **Safety (§10.1):**
  - The next hop must be a resolved unicast MAC (ARP done by the agent at load); the agent refuses to start without one.
  - It never sends on the management subnet.
  - Each node's rate is capped at link − 20 Mbit/s (S7).
  - The existing watchdog stops TX within 5 s of losing the controller, and Stop within 1 s.

### 2.2 Receive side and sink (agent)

- **Socket:** `AF_PACKET` with a `PACKET_RX_RING` (TPACKET_V3, block‑based) and `PACKET_FANOUT_HASH` over 2–3 threads. A cBPF filter accepts only frames that carry our marker magic.
- **Counting** happens per 100 ms bin, per (source node, group): frames, L2 bytes, sequence gaps (loss), reordering and duplicates, plus one‑way latency (RX time − TX time; node clocks agree within 1 ms with chrony).
- **Sink node (S2):** a node that only receives, used for AC2. CMNODE01 can never be a sink (§10.2).
- **Router role:** every node that hosts receiving routers runs the RX side, so traffic towards router B's prefixes is counted on B's node. The kernel drops these frames afterwards (forwarding is off), which is harmless; the agent has already counted them.

### 2.3 Destinations (T5)

- **Subnets** (T6, default 198.18.0.0/16 → 198.19.0.0/16): the next hop is the DUT or the sink (T4). This mode is for AC2 and for a DUT's forwarding rate.
- **Scenario prefixes**, for the Router role only (U1 = Router): sources come from router A's prefixes and destinations from router B's prefixes, sent to the DUT's MAC.
  - The DUT forwards them to B's /32, so they arrive on B's node.
  - Each destination prefix belongs to a **group**, by default one group per receiving router, which F11 draws.

### 2.4 F11 — data‑plane convergence (RFC 7747)

- For each group: delivered packets/s over time, with phase and flap markers.
- **Around a withdrawal or flap**, the report gives:
  - the **convergence time** (event → rate back to ≥ 99 % of offered);
  - the **loss‑derived convergence time** (packets lost ÷ offered rate);
  - the **blackhole duration** (the longest gap with no packets).
- These go into a table per event and into the verdict as INFO rows.

### 2.5 BGP stateless (§8, T16)

- The same TX engine with a different frame builder. It sends TCP/179 segments carrying whole BGP messages built by the existing encoder (`bgp.cpp`, D1). The message mix (T16) defaults to 70 % UPDATE announce, 20 % withdraw, 8 % KEEPALIVE, 1 % OPEN and 1 % NOTIFICATION.
- **Pseudo‑sessions:** each one has its own 4‑tuple and consistent sequence and ack numbers, so tshark decodes every message.
- **Validation:** a 1,000‑packet capture (H4) must decode in tshark with 0 malformed packets.
- Stateless traffic can count toward AC2, as the spec allows.

### 2.6 MRT import (D4)

- **Parser:** on the controller, in pure Python with no new package. It reads TABLE_DUMP_V2 (RFC 6396) RIB files such as RIPE RIS and RouteViews `bview`/`rib` dumps, plain or `.gz`/`.bz2`.
- **Mapping:** pick N peers from the dump, and each becomes an emulated router with that peer's prefixes. Duplicates are removed, prefixes that overlap the lab subnets are dropped, and the count is capped at the DUT's `max_routes`.
- **AS paths:** the first version imports prefixes only, and the routers keep their own ASN and generated paths. Keeping the real AS_PATH per prefix needs a per‑prefix attribute store in the agent (R6–R11), so it waits for P7 unless you want it now (Q3).
- **UI:** an "Import MRT…" button in the routers section, with a preview of the peers, prefix counts and memory needed.

### 2.7 Controller, API and UI

- **Agent API (doc 07):**
  - `PUT /v1/traffic` loads a traffic plan: templates, rate, next‑hop IP, RX groups.
  - The existing `POST /v1/run/phase` gets `traffic_start` and `traffic_stop` phase types.
  - `GET /v1/run/stats` gains `tx{}` and `rx{}` blocks, and `result` gains the per‑bin series.
- **Scenario:** a `traffic` block (T1–T16) and the run types of G1:
  - BGP benchmark (today's behaviour);
  - TCP/IP traffic;
  - BGP stateless;
  - benchmark + data‑plane traffic.
- **Planner:** splits the rate by node weight (CMNODE01 at 0.7), with the per‑node cap of link − 20 Mbit/s. It also leaves out the DUT's own node, as for routers, and the sink.
- **Traffic tab (T1–T16)**, plus S2 for the sink, **M7** in the live view (L2/L1 rate chart, a per‑node table, sink loss and latency) and **H4** for a capture sample.
- **Report:**
  - a data‑plane section: offered and delivered L2/L1, loss, latency p50/p99 and reordering;
  - F11;
  - verdict rows for **AC2** (≥ 940 Mbit/s L2 for ≥ 10 min, loss < 0.1 %) and **AC3**, which already exists as the CPU row.
- **Also:** per‑node router counts (R1). The page only offers "total, auto‑distribute" today, which is what caught us in today's BIRD run.

## 3. Build steps

| Step | What | Done when |
|---|---|---|
| **P6a** | Agent TX engine and sink (§2.1–2.2), driven by a test CLI `tgen-agent traffic …`. Unit tests for templates, checksums, IMIX and the marker. Capture checked in tshark. | One node at 190 Mbit/s IMIX into a sink with 0 loss, tshark clean |
| **P6b** | AC2/AC3 on the cluster: 5 senders → CMNODE06 sink, 10 min, IMIX | ≥ 940 Mbit/s L2, loss < 0.1 %, every node ≤ 70 % CPU |
| **P6c** | Controller and UI: traffic plan, run type "TCP/IP traffic", Traffic tab, M7, report section, AC2 row, R1 per‑node routers | P6b repeated from the browser, report PASS |
| **P6d** | Router‑role data plane through a DUT: scenario prefixes, RX on router nodes, F11 with flap/withdraw | ASR‑920 run with a 3‑router flap: F11 drawn, blackhole time per group |
| **P6e** | BGP stateless (§2.5) | 10‑min stateless run at the AC2 rate; 1,000‑packet capture decodes with 0 malformed |
| **P6f** | MRT import (§2.6) | A RIPE RIS bview imported as 12 routers; Quick check PASS on BIRD |

P6a and P6b come first, because AC2 decides whether `AF_PACKET` is enough or whether we need AF_XDP. After every step I push and send you the cluster commands, as in P2 to P5. Jira gets one issue per step under the *Simulator (C++)* and *Middleware* epics, created once you approve this plan.

## 4. Risks

- **AC2 at IMIX is tight.** IMIX 7:4:1 averages 362 B per frame, so L2 is at most 94.8 % of L1. 940 Mbit/s L2 therefore needs **992 Mbit/s L1, 99.2 % of the sink's port**, with five senders converging on it through the board switch. Small bursts can overflow the switch's port buffer and break the 0.1 % loss limit. Mitigations are the fine‑grained pacing above (100 µs, ≤ 32 frames) and a measured switch buffer test in P6b. If IMIX can't hold < 0.1 % loss at 99.2 %, the options are in Q2.
- **The DUTs can't all forward 1 Gbit/s.** The ASR‑920 forwards in hardware. The CRS106 routes on its 400 MHz CPU (likely tens of Mbit/s, as today's 100 % CPU at BGP load suggests). The 1841 has a 100 Mb port and a software forwarding path. P6d therefore uses the ASR‑920 as the main router‑role DUT, and the other two are measured for their own forwarding limits.
- **Receive cost on the sink.** About 330 kpps at IMIX into one CM5. Fanout over 3 cores should hold that, but if it doesn't, P6b shows it, and the fallback is AF_XDP in copy mode.
- **Clock sync for one‑way latency.** chrony keeps the nodes within 1 ms, which is fine for convergence (seconds) but coarse for forwarding latency (µs). The report will give latency with the measured clock offset next to it, and loss and convergence don't depend on it.

## 5. Questions for you

- **Q1. Order:** P6a → P6b first (prove AC2 on the cluster), then the UI, router role, stateless and MRT. OK?
- **Q2. AC2 frame size:** gate on IMIX as the spec says (99.2 % of line rate), or on 1518 B frames (L2 is then 98.7 % of L1, so 940 Mbit/s L2 needs 952 Mbit/s L1)? I suggest measuring both and keeping IMIX as the gate if it holds.
- **Q3. MRT:** prefixes only now and real AS paths in P7 (recommended), or AS paths now?
- **Q4. Sink for AC2:** CMNODE06 with no DUT in the path, as in T09, is what I recommend. Through the ASR‑920 is the alternative, which would also measure its forwarding.

## 6. P6a — what is built (agent 0.5.0, 2026‑12‑08)

**Decisions (2026‑12‑08):** Q1 P6a → P6b first · Q2 measure IMIX and 1518 B, gate on IMIX if it holds · Q3 MRT prefixes only · Q4 AC2 into CMNODE06 without a DUT.

| Part | File | What |
|---|---|---|
| Frame builder | `agent/src/dataplane.cpp` | one template per flow; IPv4 + TCP/UDP/ICMP echo; fixed, range or IMIX 7:4:1 sizes; zeros/random/incrementing payload with precomputed checksum prefix sums; marker (see the header of `dataplane.hpp`) |
| Sender | `agent/src/dp_io.cpp` | `AF_PACKET` TX ring (TPACKET_V2, 1 024 slots, `PACKET_QDISC_BYPASS`); token bucket on L1 bits or frames, 100 µs ticks, ≤ 32 frames per `send()`; ramp‑up, on/off and ramp shapes; absolute start time; one thread per core |
| Sink | `agent/src/dp_io.cpp` | `AF_PACKET` RX ring (TPACKET_V3, 32 × 1 MiB), cBPF filter (IPv4, our ID tag, destination subnets), `PACKET_FANOUT_HASH` over N threads; per (node, flow) sequence tracking (gaps = loss, late = reordered), one‑way latency histogram, 100 ms bins per (node, group), ring drops |
| CLI | `agent/src/dp_cli.cpp` | `tgen-agent traffic send · sink · compare`; refuses the lab subnets, multicast and broadcast MACs, and rates above link − 20 Mbit/s; resolves the next hop by ARP; per‑second rate and node CPU |
| Cluster test | `tools/tgen_traffic_test.sh` | from CMNODE01: sink on CMNODE06, senders on the others at one start time, rate split by weight (CMNODE01 0.7); collects the JSON files and prints loss, AC2 and AC3 |
| Tests | `agent/tests/test_dataplane.cpp` | 9 tests: checksums for every protocol and size, IMIX mix and mean (361.8 B), marker round trip and per‑flow sequence, loss/reorder accounting, latency quantiles, shapes, the BPF filter (run in a small interpreter), bad specs |

**Local check (veth pair in a container):**
- 100 Mbit/s L1 IMIX for 10 s: 309 994 frames sent and received, 0 loss, L2/L1 = 94.8 % as expected for IMIX.
- 900 Mbit/s L1, 2 TX threads: 2 199 234 frames, 0 loss, 0 ring drops.
- A 1 000‑frame capture in tshark: every IPv4, TCP, UDP and ICMP checksum good, 0 malformed at L2–L4. The DNS and TLS dissectors flag our payload on ports 53 and 443 as malformed, which is expected for crafted payload.

**On the cluster (P6a "done when", then P6b):**
```bash
tools/tgen_traffic_test.sh --senders 2 --rate 190M --duration 60       # P6a: one node -> CMNODE06
tools/tgen_traffic_test.sh --rate 992M --duration 660                  # P6b: AC2 at IMIX
tools/tgen_traffic_test.sh --rate 952M --size 1518 --duration 660      # P6b: AC2 at 1518 B
```

## 7. P6b — first AC2 runs (2026‑12‑08)

| Run | Offered (sum of senders) | Received at CMNODE06 | Loss | Sink latency p99 | CPU p95 (max node) |
|---|---|---|---|---|---|
| P6a: CMNODE02 → CMNODE06, 190 Mbit/s L1 IMIX, 60 s | 172.5 Mbit/s L2 | all 3 576 362 frames | 0 % | 232 µs | 21.8 % |
| IMIX, 992 Mbit/s L1, 5 senders, 660 s | 936.5 Mbit/s L2 (988.2 L1) | best 10 min 772.8 Mbit/s L2 | **14.4 %** | 29.7 ms | 25.6 % |
| 1518 B, 952 Mbit/s L1, 5 senders, 660 s | 936.0 Mbit/s L2 (948.4 L1) | best 10 min **939.8** Mbit/s L2 | **0 %** | 992 µs | 20.9 % |

**Reading:**
- **1518 B:** no loss at 99.0 % of line rate. The 0.2 Mbit/s short of 940 comes from the rate we asked for: 952 Mbit/s L1 is 939.6 Mbit/s L2 at 1518 B, and 940 needs 952.4. Rerun at 955M.
- **IMIX:** the loss is in the sink's receive path, not on the wire or in the switch. It received about 815 Mbit/s L1 (≈ 285 kpps of the 330 kpps offered), its own RX ring dropped nothing, and the 29.7 ms p99 latency points to a long queue before our ring. That fits one core doing all the per‑packet work for the NIC's single RX queue and falling behind at small frames.
- **Agent 0.5.1:** the sink now records the NIC's RX counters, the per‑CPU softnet counters (processed, dropped, squeezed) and per‑core CPU, and `compare` prints them. That shows where frames are lost.
- **Test script:** `tools/tgen_traffic_test.sh` turns on RPS on the sink (cores 1–3 by default, `--rps off` to skip) for the run and restores it afterwards.

**Rerun with RPS (2026‑12‑09, agent 0.5.1) — P6b passed:**

| Run | Offered | Received at CMNODE06 | Loss | Sink latency p99 | CPU p95 (max node) |
|---|---|---|---|---|---|
| IMIX, 992 Mbit/s L1, 5 senders, 660 s, RPS mask e | 940.4 Mbit/s L2 | best 10 min **940.4** Mbit/s L2 | **0 %** | 1.1 ms | 22 % |
| 1518 B, 955 Mbit/s L1, 5 senders, 660 s | 942.8 Mbit/s L2 | best 10 min **942.8** Mbit/s L2 | **0 %** | — | ≤ 22 % |

AC2 and AC3 are met. Softnet work spread evenly over cpu1–3 on the sink; the busiest sender core was about 60 %. RPS is now set at boot on every node by `tgen-rps.service` (installed by `services.yml`, mask from `TGEN_RPS_MASK`, default `e`).

## 8. P6c — traffic from the web interface (agent 0.6.0, 2026‑12‑09)

- **Agent:** `/v1/traffic` API (doc 07): one sender or sink job, `TrafficJob` in `dp_job.cpp` (JSON parsing with the same limits as the CLI, 1 s sampling of rates and CPU, result with series). A TX thread error now ends the job with an error instead of the process. The CLI shares the helpers. Watchdog as for BGP runs.
- **Boot tuning:** `deploy/systemd/tgen-rps.service`.
- **Controller:** `run_type: "traffic"` (doc 08 §4.1), `traffic.py`; report and gate rows AC2 throughput, AC2 loss, AC3. `routers.per_node` (R1).
- **Web UI:** Traffic tab with M7 live view, traffic report, R1 (doc 09 §15).
- **Tested here:** two agents on a veth pair (one in its own network namespace) driven by the controller and the page in Chromium: 200 Mbit/s IMIX, 0 loss, stop mid‑run with 0 loss, the watchdog stopping a sender after 2 s without contact. Unit tests: agent 31 (GTest), controller 36.
- **On the cluster (2026‑12‑10):** AC2 IMIX from the Traffic tab passed (r‑20261210‑113105: 940 Mbit/s L2, 0 of 213.5 M frames lost, sender CPU p95 ≤ 22 %).

## 9. P6d — traffic through the DUT and F11 (agent 0.7.0, 2026‑12‑10)

**Decision (Dule, 2026‑12‑10):** for these runs the Cisco DUT gets temporary data‑plane settings in its running config, removed at the end: `no ip redirects` on the test port (traffic leaves the port it came in on, which otherwise sends every packet to the CPU), a Null0 discard route for the router prefix pool 10.0.0.0/8 (AD 254, named `tgen-discard`) and `no ip unreachables` on Null0. The ASR‑920 has no default route and no other 10/8 routes, so the pool stays 10.0.0.0/8.

**How it works**
- A BGP run with a `dataplane` block (doc 08 §4.1), DUT role Router. Every router node runs a sink and a sender; senders send to the DUT's MAC, destinations are sampled from every router's prefixes (8 per router by default), each tagged with its router's number as the group. The DUT forwards each frame to the receiving router's /32, so it arrives on that router's node.
- Traffic starts when the initial announcement has converged (plus a 5 s baseline) and stops before teardown.
- **F11** (`tools/tgen/f11.py`), per flap or withdraw and per affected router, from the sinks' 100 ms bins and the baseline just before the event: blackhole (longest run of empty bins), convergence time (first point where the 1 s mean is back at ≥ 99 % and stays there for 3 s) and loss‑derived time (lost ÷ baseline rate), plus the frames the other routers lost. A withdraw affects every router and does not recover; it shows "not reached".

**Tested here:** two node namespaces and a Linux router running BIRD 2 (Router role, next hop self) on one bridge, driven by the controller. Resilience preset with 4 routers × 100 prefixes, 60 Mbit/s IMIX, 3 routers reset for 10 s: blackhole 9.9 s, convergence 10.4 s, loss‑derived 10.0 s for R01–R03, 69 frames lost by the router that was not flapped. A withdraw run showed every router "not recovered", as it should. Unit tests: agent 33, controller 31; agent serve test and controller e2e pass.

**On the cluster** (after the agent rebuild): Benchmark tab, device ASR‑920, role Router, preset Resilience (3‑router flap), data‑plane traffic on at 100–200 Mbit/s. Keep routers × prefixes within the ASR‑920's hardware FIB, for example 12 routers × 500 prefixes; a route the FIB cannot hold is forwarded in software or not at all, which would show up as loss.

**First ASR‑920 run (r‑20261210‑141533, 2026‑12‑10):** 12 routers × 500 prefixes, Resilience, R01/R05/R09 reset. R09: blackhole 8.9 s, convergence 13.5 s, loss‑derived 10.8 s. R01 and R05 showed "blackhole 0.0 s" because 3 of R01's and 1 of R05's 8 sampled destinations overlapped another router's prefix (a covering /24–/27 of R03, R08, R10 or R06): during the flap the ASR‑920 rightly forwarded that part to the other router, and the frames still carried R01's group. Fixed in the controller: destinations that overlap another router's prefix are no longer sampled, and F11 counts a group's frames only on its router's node (others are reported as "frames on the wrong node"). Groups that are no router (a few frames whose IP ID happens to look like ours, e.g. ICMP errors quoting our packets) are left out of F11 and of the "others" mean, which had been 10 % low because of one such group.

**Clean rerun, P6d closed (r‑20261210‑143208):** 200 Mbit/s IMIX, 12 × 500, R01/R05/R09 reset for 10 s. Blackhole 8.9 / 9.2 / 8.9 s, convergence 12.3 / 12.3 / 12.2 s, loss‑derived 10.3 / 10.4 / 10.3 s; the other nine routers lost 104 frames in total; every gate passed.

## 10. P6e — BGP stateless (agent 0.8.0, 2026‑12‑10)

**How it works:** the TX engine gets a second frame builder (`send.mode: "bgp"`, doc 07). Each flow is a pseudo‑session (its own source address and port → port 179, its own ISN); each frame carries one whole BGP message from `bgp.cpp`. 64 variants of each type are encoded once: UPDATE announce (random /24s from 10.0.0.0/8, AS_PATH of two 4‑byte ASNs, NEXT_HOP), UPDATE withdraw, KEEPALIVE, OPEN with capabilities, and NOTIFICATION Cease. The TCP sequence number advances by the message length, so each stream reassembles cleanly. The default mix is T16: 70/20/8/1/1 % with 10 prefixes per UPDATE. The marker moves into a TCP timestamp option, so the sink still counts loss, reordering and latency per flow. The controller, Traffic tab and report take the traffic type; the AC2/AC3 gate is the same.

**Frame sizes:** at 10 prefixes per UPDATE the mean frame is about 140 B, 3–4 times IMIX's packet rate at the same bit rate. At 100 prefixes per UPDATE it is about 470 B (L2 = 95.9 % of L1), close to IMIX. The AC2 preset therefore uses 100 prefixes per UPDATE at 992 Mbit/s L1, which gives about 951 Mbit/s L2.

**Tested here (veth pair, network namespaces):**
- **Capture:** 1,000 frames captured in tshark: all decode as BGP (900 UPDATE, 80 KEEPALIVE, 10 OPEN, 10 NOTIFICATION), 0 malformed, 0 expert warnings. A first capture showed one "TCP Zero Window" warning for flow 0, so the window now carries flow + 1.
- **11‑minute run through the controller:** 1 sender at 900 Mbit/s L1, 100 prefixes per UPDATE: 148,095,252 frames sent and received, 0 loss, 0 reordering, 0 ring drops, 846 Mbit/s L2 steady, CPU p95 15 %.
- **Unit tests:** agent 35, controller 33.

**On the cluster (P6e "done when"):**
- Traffic tab, preset "AC2 BGP stateless", 5 senders → CMNODE06.
- While it runs, on CMNODE06: `sudo tcpdump -i eth0 -c 1000 -w /tmp/bgp.pcap tcp port 179`, then `tshark -r /tmp/bgp.pcap -Y _ws.malformed | wc -l`. It should print 0.

## 11. P6f — MRT import (controller, 2026‑12‑11)

**How it works:** `tools/tgen/mrt.py` reads RFC 6396 dumps in pure Python: TABLE_DUMP_V2 (including the ADD‑PATH subtypes of RFC 8050) and the older TABLE_DUMP, plain, gzip or bzip2 (by magic bytes). A **scan** reads the dump once and writes an index next to it: each IPv4 prefix with a bitmap of the peers that hold it, plus the peer table with IPv4 and IPv6 counts. A **selection** reads the index for N chosen peers:
- drops prefixes shorter than /8, the non‑unicast ranges (0/8, 127/8, 169.254/16, 224/4, 240/4: routers ignore them as bogus, so they would count as missing), and anything that overlaps the lab: 10.100.0.0/16, the /24 of every node's management and traffic address, reserved addresses, and the user's `mrt_exclude`;
- removes duplicates: a prefix that several chosen peers hold goes to the one with the fewest so far, so full tables split evenly;
- caps the total at `max_total` or the safety limit (a seeded uniform sample, not the first prefixes of the sorted dump) and each router at `max_per_router`.

Prefixes only (Q3): the routers keep their generated ASN, AS paths and addresses. The planner takes the lists instead of generated prefixes; the run records the selection (`meta.json` → `mrt`, `routers.json` → `source` per router, an event with what was left out) and the mean per router as `routers.prefixes`.

**Safety:** MRT prefixes are real public addresses. A data‑plane block is refused with them, and a DUT that is not BIRD, FRR or Quagga needs "Allow MRT routes on hardware DUTs" in the safety limits, because a hardware router installs them in its FIB and its own traffic to those addresses would go to the emulated routers during the run.

**Speed (x86 container):** a synthetic dump of 1 M prefixes with about 31 peers each (similar to a RIPE RIS collector with 30 full tables): scan 10 s, selection of 12 peers 3 s. A CM5 is about 3–4 times slower; the scan runs in the background, and the run reuses the preview's cached selection.

**Tested here:**
- **Parser:** unit tests with dumps built in the test (plain, gz, bz2, ADD‑PATH, TABLE_DUMP, a file that is not MRT); the same dump read by the independent `mrtparse` library gives the same peers and counts.
- **Controller e2e (`tests/controller/test_e2e.py`, BIRD route server on loopback):** upload of a 14‑peer dump (3,003 IPv4 prefixes, 1 IPv6), scan, preview of the 12 largest peers (2,985 prefixes, 25,930 duplicates and 17 overlaps or bogons left out), refusal with data‑plane traffic, refusal on an unknown DUT until the hardware switch is set, then **Quick check PASS: 12/12 sessions, 0 missing**; the user's exclusions applied; delete. All 111 checks pass.
- **UI (Chromium):** upload, preview, use, lock of the routers fields, re‑open with the same peers ticked, back to generated prefixes, settings saved.

**On the cluster (P6f "done when"):** Benchmark tab, device BIRD (CMNODE06), Import MRT…, URL `https://data.ris.ripe.net/rrc00/latest-bview.gz` (or an uploaded file), Pick the largest with 12 peers, Preview, Use these routes, preset Quick check. Keep the total within what BIRD on CMNODE06 holds comfortably, e.g. Max prefixes in total 120 000 at first.
