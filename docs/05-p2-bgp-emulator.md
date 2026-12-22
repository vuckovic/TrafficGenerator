# 05 — P2: BGP router emulator (tgen-agent) — runbook and results

Milestone P2 (spec §14): the C++ BGP router emulator, measured against BIRD 2 as a stand‑in DUT.

## What is built

| Part | Path | Notes |
|---|---|---|
| BGP encoder/decoder | `agent/include/tgen/bgp.hpp`, `agent/src/bgp.cpp` | OPEN (4‑octet AS, MP‑BGP IPv4, route refresh), UPDATE (ORIGIN, AS_PATH, AS4_PATH merge, NEXT_HOP, MED, LOCAL_PREF, COMMUNITIES, LARGE_COMMUNITY, ORIGINATOR_ID/CLUSTER_LIST decode), KEEPALIVE, NOTIFICATION; packing to 4096 B; stream parser |
| Router emulator | `agent/src/router.cpp` | RFC 4271 FSM (active side), hold/keepalive, max‑rate or paced announce, withdraw phase, re‑announce after a reset, receive store, sampled send/arrival timestamps, End‑of‑RIB, per‑role correctness counters |
| Agent | `agent/src/main.cpp` | runs N routers on 1–3 pinned threads; absolute timeline from the plan; watchdog; JSON result |
| Unit tests | `agent/tests/` | 16 tests incl. a hand‑computed UPDATE byte vector, fragmentation, AS_TRANS/AS4_PATH |
| Planner, analysis | `tools/tgen/` | prefix/ASN generator (seeded), RAM‑weighted split (CMNODE01 0.7), BIRD config, metrics of spec §6.1, P2 gate |
| Cluster run | `tools/tgen_p2.py` | build, deploy, router addresses, BIRD on CMNODE06, synchronized start, CPU sampling, collect, analyse, gate, cleanup |
| Local test | `tests/bgp/local_bird_test.py` | one box, BIRD 2 on loopback |
| Cluster simulation | `tests/bgp/sim/run_sim.sh` | runs `tgen_p2.py` unchanged against 6 simulated nodes on one box |
| systemd units | `deploy/systemd/` | P3 daemon units; CMNODE01 limits drop‑in (spec §10.2) |

## Run it on the cluster (CMNODE01)

```bash
cd ~/TrafficGenerator && git pull
sudo apt-get install -y libasio-dev libcpp-httplib-dev   # or: bash deploy/controller-bootstrap.sh --install
tools/tgen_p2.py --routers 12 --prefixes 1000 --converge-timeout 60      # quick check (~2 min)
tools/tgen_p2.py                                                          # P2 gate: 60 x 10 000 (~8 min)
```

Options: `--role route_reflector|router`, `--rate N` (prefixes/s per router, paced), `--per-update N`, `--nodes CMNODE01,CMNODE02`, `--dut-node CMNODE06`, `--seed N`, `--converge-timeout S`, `--withdraw-timeout S`.

**Layout used:**
- BIRD 2 runs on **CMNODE06** at 10.100.0.16, AS 64500, as `rs client` for every emulated router.
- The **60 routers run on CMNODE01–05**, split 9/13/13/13/12 (CMNODE01 at 0.7 weight), using addresses 10.100.0.20 and up as /32s on eth0, removed afterwards.
- On CMNODE01 the agent runs in a cgroup scope: `AllowedCPUs=1-3`, `CPUQuota=280%`, `MemoryMax=11200M`.

**Timeline:**
1. start +15 s: sessions open;
2. +20 s: all routers announce;
3. after the convergence timeout: all withdraw;
4. after the withdraw timeout: Cease and close.

**Output:** `~/tgen-test-results/p2-<timestamp>/` contains:
- `summary.txt` (gate) and `report.json` (all metrics);
- `result-<node>.json`, `agent-<node>.log`, `cpu-<node>.txt`;
- `bird.conf`, `bird.log` (also sample input for the P5 log parser), `bird-mid.txt`.

## External DUT: MikroTik, Cisco, BIRD, Quagga/FRR

`tgen_p2.py --dut <platform>` configures a real device over SSH before the run and cleans it up afterwards. `--dut bird`, the default, is still the managed BIRD stand‑in on CMNODE06.

| `--dut` | Platform | Transport | What is deployed | Default user |
|---|---|---|---|---|
| `mikrotik` | RouterOS 7 | ssh + scp + `/import` | one `/routing bgp connection` per router, comment `tgen`; plus a `/system logging` rule added by a separate command after the import (topics `"bgp,!packet,!raw"`, i.e. including debug, because RouterOS 7.11 logs BGP session changes only at debug level; falling back to `bgp`; tagged with `prefix=tgen`, because logging rules have no `comment` in 7.11; a refused rule is only a warning), because RouterOS 7 does not log BGP by default | admin |
| `cisco` | IOS 15.x, IOS‑XE 16.x/17.x (2015 and later) | Netmiko (`python3-netmiko`) | `router bgp` neighbours with description `tgen …`, **running‑config only** | admin |
| `bird-ssh` | BIRD 2/3 on any Linux host | ssh + scp, `birdc configure` | protocols `tgen_R..` in their own include file (default `/etc/bird/tgen.conf`) | root |
| `frr` / `quagga` | FRRouting, Quagga | ssh, `vtysh -c …` | neighbours with description `tgen …` + route‑map `TGEN-ALL` (permit) in/out | root |

```bash
export TGEN_DUT_PASSWORD='…'        # or leave unset: asked interactively; SSH keys work too (--dut-key)
export TGEN_DUT_ENABLE='…'          # Cisco only, if the user is not privilege 15
tools/tgen_p2.py --dut mikrotik --dut-ip 10.100.0.111 --routers 12 --prefixes 100 --converge-timeout 60
tools/tgen_p2.py --dut cisco    --dut-ip 10.100.0.1 --dut-ssh-host 192.168.100.1 --routers 12 --prefixes 1000
tools/tgen_p2.py --dut frr      --dut-ip 10.100.0.30 --role router
tools/tgen_dut.py --dut cisco --dut-ip 10.100.0.1 --routers 12 preview     # show the config, change nothing
tools/tgen_dut.py --dut cisco --dut-ip 10.100.0.1 test|push|status|remove
```

**Options:**

| Option | Purpose |
|---|---|
| `--dut-ssh-host`, `--dut-port` | management address and SSH port, if different from the peering address |
| `--dut-user`, `--dut-key` | SSH user and private key |
| `--dut-no-sudo` | run `birdc` / `vtysh` without sudo (otherwise root or passwordless sudo is needed) |
| `--dut-bird-include`, `--dut-bird-conf`, `--dut-bird-socket` | BIRD include file, main config file and control socket |
| `--dut-max-routes` | route‑limit guard; default 20 000 for MikroTik, none for the others |
| `--keep-dut-config` | leave the neighbours on the device after the run |
| `--dut-poll N` | read the DUT's BGP session list every N s during the run into `dut-sessions.jsonl` (default 10, 0 = off). This is the DUT's own view of each session, for the event timeline; each poll is an SSH login on the DUT, cut off after 15 s, and polling stops after 2 failures in a row |
| `--role` | default **router** for `mikrotik` (RouterOS cannot be a transparent route server), `route_server` otherwise |

**What the tool does:**

1. **Before the run:**
   - reads the device's facts (platform, version, CPU, memory) and refuses unsupported versions (RouterOS 6, IOS before 15, IOS‑XR, NX‑OS);
   - applies the route‑limit guard;
   - removes tgen leftovers of an earlier run;
   - pushes the configuration (saved as `dut-config.<rsc|ios|conf|vtysh>`) and checks the neighbour count.
2. **During the run:** `dut-sessions-mid.txt`, `dut-resources-mid.json`.
3. **After the run:** `dut-bgp.log` (P5 parser input), `dut-resources-end.json`, then removes the tgen neighbours.

**Role mapping:**

| Role | MikroTik | Cisco | BIRD | FRR / Quagga |
|---|---|---|---|---|
| route_server | `local.role=ebgp`, NH propagate (**adds its AS**) | `route-server-client` | `rs client` | `route-server-client` |
| route_reflector | `local.role=ibgp-rr` | `route-reflector-client` | `rr client` | `route-reflector-client` |
| router | `nexthop-choice=force-self` | `next-hop-self` | `next hop self` | `next-hop-self` |

**Loop detection:** the emulated routers drop routes that carry their own AS (eBGP) or their own ORIGINATOR_ID (iBGP), like a real router does. These are counted as `looped_rx` in `report.json`. FRR sends every route back to its originator, so this is normal there: one route back per announced prefix.

**Verified in the simulation, all gate checks passing, cleanup checked:**

| DUT | route_server | router | route_reflector |
|---|---|---|---|
| MikroTik (mock RouterOS 7 → BIRD) | 12/12 PASS | — | — |
| Cisco (mock Netmiko + IOS‑XE → BIRD) | 6/6 PASS, transparent | 6/6 PASS, DUT AS + NH self | 6/6 PASS |
| BIRD 2.14, real daemon via `bird-ssh` | 12/12 PASS | 6/6 PASS | 6/6 PASS |
| FRR 8.4.4, real bgpd in its own netns | 12/12 PASS, transparent, 3 600 looped back | 6/6 PASS | 6/6 PASS |

Commands: `tests/bgp/sim/run_sim.sh --dut mikrotik …` and `tests/bgp/sim/run_dut.sh bird-ssh|frr|cisco …`.

Real hardware since then: ASR‑920 and 1841 runs on 2026‑10‑23/24 and 2026‑11‑03/17, MikroTik CRS106 throughout, BIRD on CMNODE06 for the gates (P3, P5, P6, P7a acceptance 2026‑12‑11). The comparison of all three hardware DUTs is P7b (doc 12).

## Rate series: finding the knee (`tools/tgen_series.py`)

```bash
tools/tgen_series.py --rates 2,4,6,8,10,12 -- --dut mikrotik --routers 12 --prefixes 100 --withdraw-timeout 30
```

**What it does:**
- Runs `tgen_p2.py` once per paced rate (prefixes/s per router). Everything after `--` goes to every run.
- Asks for the DUT password once, for the whole series.
- Sets each run's convergence timeout to prefixes ÷ rate × 1.5 + 60 s, unless you give one.
- Stops one run after the knee (`--stop-after-knee`).
- Withdrawals are paced too, so it raises `--withdraw-timeout` when a rate needs more (prefixes ÷ rate × 1.3 + 20 s).

**Knee rule:** the DUT falls behind, i.e. its output is below 0.9 × offered deliveries (`--knee-ratio`), or receivers are still incomplete more than 5 s after our last send (`--knee-backlog-s`). Offered deliveries = rate × routers × (routers − 1). Announce p99 above 1 s (`--slo-p99-ms`) is reported as "latency OK: no" but is **not** a knee: a high but stable latency is not falling behind. (The first version used the p99 limit as the knee and stopped too early on the CRS106.)

**Output:** `~/tgen-test-results/series-<timestamp>/series.md|csv|json`. Each run keeps its own `p2-*` folder.

**Columns:**
- offered prefixes/s, offered deliveries/s, DUT output /s;
- convergence: from the first announcement, and **after the last send** (the DUT's lag);
- announce latency p50 / p99, our send lag p99, DUT CPU mid‑run, missing routes, resets, gate.

**Pacing:** works per UPDATE message. Without `--per-update`, a paced run packs **10 prefixes per UPDATE** (user decision 2026‑10‑20; real routers pack many prefixes per message). Before the pacing fix, all of a router's prefixes went out in one UPDATE, so "paced" runs were not paced. Use `--per-update 1` for the hardest case.

**Unexpected attributes:** the agent records every path‑attribute type it receives (`attrs_rx`) and every type our routers send (`attrs_sent`). The report flags types the DUT added beyond the role: a route server and a router may add nothing new; a reflector may add LOCAL_PREF, ORIGINATOR_ID and CLUSTER_LIST. This is PASS/FAIL for the BIRD stand‑in and INFO for a real DUT. Example: CRS106 reflector → `ATOMIC_AGGREGATE(6)` on every route. FRR 8.4 as reflector in our configuration advertises MED 0 to the clients (`Metric 0` in `advertised-routes`, none on the stored path); possibly caused by our outbound route‑map.

## Test devices and the test scheme (`deploy/duts.toml`, `tools/tgen_suite.py`)

Four real devices sit on the test network next to the BIRD stand‑in. Each has a **profile** in the DUT inventory, `deploy/duts.toml` (the tools fall back to `deploy/duts.example.toml`, which already describes the four devices). A profile fills in the command‑line defaults; any option given explicitly wins. Every `peer_ip` in the inventory is kept out of the emulated routers' address pool.

| Profile | Device | Peering / SSH | Port | Role | Route limit | Memory guard | Notes |
|---|---|---|---|---|---|---|---|
| `mikrotik` | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 10.100.0.111 / 192.168.100.111 | 1 Gb/s | router | 20 000 | off | knees measured: ~690–1 060 deliveries/s |
| `asr920` | Cisco ASR‑920‑24SZ‑M, IOS‑XE | 10.100.0.200 (secondary on Gi0/0/23) / 192.168.100.200 | 1 Gb/s | router | 100 000 | 10 % | route‑server role may work: try `--role route_server` |
| `c1841` | Cisco 1841, IOS 15.1 | 10.100.0.100 / 192.168.100.100 | **100 Mb/s** | router | 10 000 | 15 % | old SSH (SHA‑1), no Route Server feature |
| `c4300` | Cisco ISR 4331/K9, IOS‑XE 17.6.4 | 10.100.0.220 (secondary on Gi0/0/0) / 192.168.100.220 | 1 Gb/s | router | 100 000 | 10 % | Boost on (no licence limit); first run 2026‑12‑22 clean, knee and scale not measured yet; base configuration `deploy/cisco-4300.cfg` |

```bash
tools/tgen_dut.py   --dut-profile c1841 test                          # login, version, memory, port speed/duplex/errors
tools/tgen_p2.py    --dut-profile asr920 --routers 12 --prefixes 1000  # one run
tools/tgen_series.py -- --dut-profile c1841                            # rate series with the profile's rates and size
tools/tgen_suite.py --duts mikrotik,asr920,c1841,c4300                 # the whole scheme on all four, one after another
```

**Passwords:** `TGEN_DUT_PASSWORD_<PROFILE>` (e.g. `TGEN_DUT_PASSWORD_ASR920`), else `TGEN_DUT_PASSWORD`, else a prompt (the suite asks once per device, at the start). SSH keys work too. Nothing is stored.

**The scheme** (`tgen_suite.py`; sizes and rates per device from the profile):

| Step | What | Stops the device's scheme when |
|---|---|---|
| `test` | SSH login, version, memory, existing `router bgp` AS, the port carrying `peer_ip`: speed, duplex, error counters. Changes nothing | login or version check fails |
| `smoke` | one small run at full speed (`smoke.routers × smoke.prefixes`) | — |
| `series` | rate series up to the knee (`series.rates`, `series.routers × series.prefixes`) | — |
| `scale` | full‑speed runs of growing size (`scale.steps`) | a gate fails, the memory guard stops a run, or a step exceeds `max_routes` |

The devices are tested **one after another, never at the same time**: they share the cluster's routers, and each result must belong to one device. The suite writes `suite.md` / `suite.json`, one comparison row per device (port, version, smoke convergence and output, Mb/s and port use, sustainable rate and knee, largest scale step passed, lowest free memory, port errors during the runs). Every run keeps its own `p2-*` / `series-*` folder.

**New in every external‑DUT run** (`tgen_p2.py`):
- **Port check.** Before and after the run the tool reads the DUT port that carries `peer_ip` (Cisco: found in the running config, or `interface` in the profile): speed, duplex and error counters. A measured speed different from the profile wins and is logged. Half duplex is flagged. Errors and drops that grew during the run are in the summary (`DUT port` line) and in `report.json` → `dut_port`.
- **Link use.** The agent now counts the BGP bytes it receives (agent 0.3.1). The summary shows the DUT's output in Mb/s and as a share of its port (TCP/IP/Ethernet overhead estimated at 6 %). If the port is close to full, the DUT's output is limited by the link, not by its CPU. Before the run the tool also estimates how long the port needs for the whole fan‑out, and notes it if that is more than 10 % of the convergence timeout.
- **Memory guard** (`min_free_mem_pct`, or `--dut-min-free-mem-pct`). At every `--dut-poll` the tool reads the DUT's free memory; below the limit it **stops the run**: every agent receives SIGTERM, sends Cease, closes, and still writes its result (marked `aborted`). The gate then fails with the reason. The run also refuses to start if the DUT is already below the limit.

**The Cisco 4300 in particular:**
- **Ours:** ISR4331/K9, IOS‑XE 17.6.4, Boost enabled on 2026‑12‑22: the throughput level was 100 000 kb/s (the 4331's default) and now reads `unthrottled`. The real forwarding rate is not measured yet; an Advisor sweep on the Traffic modeler page gives it.
- **First run on the real router, 2026‑12‑22** (`r-20261222-105108`, Quick check, 12 × 1 000, router role, the device's own MRAI): 12/12 sessions, 0 resets, convergence 31.3 s, 0 missing and 0 extra routes, no port errors. The 31 s is the 30 s eBGP advertisement interval, as on the other Ciscos, not the router's speed. 12 000 routes came back to their sender and were dropped, also normal for IOS. The router logs in CET, so its log sits 3 600 s ahead of ours; the offset was found automatically from 12 session pairs and all 12 routers' up/down counts agree.
- **Throughput licence.** The ISR 4300 shapes everything it sends out of its physical ports to the licensed level: 50 / 100 / 200 Mbit/s on the 4321 / 4331 / 4351 by default, 100 / 300 / 400 with a performance licence; the boost licence removes the shaper ([Cisco](https://www.cisco.com/c/en/us/support/docs/routers/4000-series-integrated-services-routers/217135-performance-license-on-cisco-isr4000.html)). Data‑plane results above that level show the licence, not the router. `show platform hardware throughput level` prints it.
- **Sizes** are those of the ASR‑920, so the two can be compared; adjust them after the first scheme run.

**The Cisco 1841 in particular:**
- **100 Mb/s port.** BGP alone will not fill it in our sizes: 12 × 800 routes fanned out to 11 routers is about 1 MB of BGP. The port matters (1) for the link‑use figure, (2) for duplex problems, which the port check shows (late collisions, CRC), and (3) later for data‑plane traffic, which must be capped at `link_mbps`.
- **Old SSH.** IOS 15.1 offers only SHA‑1 key exchange, `ssh-rsa` host keys and CBC ciphers. A manual login from CMNODE01 needs `ssh -oKexAlgorithms=+diffie-hellman-group14-sha1 -oHostKeyAlgorithms=+ssh-rsa -oCiphers=+aes256-cbc` (or the same three lines in a `Host` block in `~/.ssh/config`); the tool itself uses paramiko, which still offers CBC. `ssh_legacy = true` makes the adapter check that the controller's paramiko still supports them (Debian's `python3-paramiko` 3.x does; paramiko 4+ does not, and the tool says so). It also keeps key authentication on `ssh-rsa` and allows twice the time per command.
- **No Route Server feature** in IOS 15.1(4)M, so `--role route_server` is refused by the device. The tool removes the half‑applied neighbours and says to use `--role router`.
- **Memory.** 128–384 MB DRAM for IOS, BGP table and RIB together: hence the 10 000‑route limit and the 15 % memory guard. Raise both only after the scale steps show headroom.

**Verified in the simulation** (`tests/bgp/sim/run_suite.sh`, two mock Cisco devices: an IOS‑XE router at .111 and a "1841" at .100 with a 100 Mb/s port, 2026‑10‑22): all four steps on both, scale ladder stopped by `max_routes` on the 1841 as intended; memory guard stopped a run within one poll and every agent still wrote its result; `route_server` refused on the 1841 with the hint, half‑applied neighbours removed; a run whose output pipe closed and which then got SIGHUP still removed the addresses, agents and DUT neighbours. `tests/agent/test_serve.py`: ALL PASS with agent 0.3.1.

**First real suite, 2026‑10‑23** (`suite-20261023-124333`, CMNODE01):

| Device | Smoke 12 × 1 000 | Series | Scale | Notes |
|---|---|---|---|---|
| MikroTik CRS106 | PASS, 131 s, ~1 050 deliveries/s | "knee ≤ 2/s" (output 187 of 264 offered, 25.7 s after the last send) — inconsistent with the earlier knee (~870/s at 10 per UPDATE), under investigation | 12 × 500, 12 × 1 000 PASS; 20 × 1 000 hit the fixed 300 s timeout (380 000 deliveries need ~360 s at ~1 050/s) | idle CPU 24–33 % before every run; SSH polls time out at 100 % CPU |
| Cisco ASR‑920, IOS‑XE 17.15.05 | PASS, 18.1 s (another identical run 31.4 s) | "knee ≤ 5/s" — false: announce and withdraw latency 15–31 s, uniformly spread = the **eBGP advertisement interval (MRAI) of 30 s**, IOS default | 12 × 1 000 PASS; 30 × 1 000: only **20 of 30 sessions** came up, no resets — stale ARP entries on the ASR, fixed (see below) | sends every route back to its originator (12 000 looped, dropped by our routers); memory poll timed out once (`show processes memory` too slow under load) |
| Cisco 1841 | SSH login refused (authentication) | — | — | key exchange worked, so the legacy SSH settings are right |

Fixes after this run:
- **Two rate series per Cisco** (user decision 2026‑10‑23): profile `series.mrai = ["default", 0]` makes the suite run one series with the device's own advertisement interval (30 s, the device as deployed) and one with MRAI pushed to 0 (processing capacity without batching). `suite.md` has a table "Rate series per advertisement interval".
- **MRAI.** `device_mrai_s` in the profile (30 s for both Ciscos): the series knee rule allows MRAI + 5 s after the last send, and timeouts include it. `mrai_s` / `--dut-mrai N` pushes `neighbor X advertisement-interval N`, e.g. 0 to measure processing capacity without batching.
- **Scale timeouts.** Each scale step's convergence timeout is now derived from the delivery rate measured in the smoke run (or the previous step): deliveries ÷ rate × 1.5 + 60 s + MRAI, at least 300 s.
- **Cisco polling.** Per poll only `show processes cpu` and `show memory statistics` (one line per pool); `show version` and the running config are no longer read at every poll; the neighbour list is cached.
- Link use under 1 Mb/s is shown in kb/s.

**Sessions that never came up on the Ciscos (1841: 7 of 12, ASR‑920: 20 of 30) — cause and fix (2026‑10‑23).** Router addresses move between nodes from run to run, because the plan spreads routers by count (6 routers: one per node; 12: two per node). Cisco IOS keeps ARP entries for 4 hours, so it sent its SYN‑ACKs for the moved addresses to the node that had them before, and those sessions never came up. On the 1841 exactly the routers that stayed on their node (.20) or were new (.26–.31) came up: 7. The MikroTik refreshes ARP much sooner and was not affected. Fix (agent 0.3.2): right after adding the router addresses, every node sends gratuitous ARP for them (`tgen-agent garp --iface eth0 IP…`, request and reply form, twice; the service does the same when a plan is loaded). Workaround for older agents: `clear arp-cache` on the DUT before a run.

**Cisco 1841 after the ARP fix, 2026‑10‑23** (`suite-20261023-190702`, smoke + scale, device MRAI 30 s): **all clean** — every session up in every step, 0 missing, 0 resets, no port errors.

| Step | Sessions | Convergence | Free memory (min) |
|---|---|---|---|
| smoke 6 × 200 | 6/6 | 30.3 s | 101 MiB |
| scale 6 × 500 | 6/6 | 31.0 s | 99 MiB |
| scale 12 × 500 | 12/12 (7/12 before the fix) | 31.3 s | 94 MiB |
| scale 12 × 800 (profile limit, 9 600 routes) | 12/12 | 33.0 s | 89 MiB of 137 |

Every step converges in about one advertisement interval: with MRAI 30 s the 1841's processing time is hidden by the timer up to this size. Memory: about 1.5 KB per route (BGP + RIB), so the 15 % guard would leave room for roughly 40 000 routes. One session poll took longer than 15 s under load; polls on old IOS now get 30 s.

**Cisco ASR‑920 after the ARP fix, 2026‑10‑24** (runs `p2-20261024-000413` … `-011237`, `series-20261024-000806`): **all clean** — every session up in every run, 0 missing, 0 resets, no port errors, no attributes beyond the router role, free memory steady at 75 %.

| Run | Sessions | Convergence | Note |
|---|---|---|---|
| series MRAI 0, 12 × 1 000 at 5 / 10 / 20 / 50 / 100 prefixes/s per router | 12/12 each | complete ≤ 0.2 s after our last send | delivered = offered up to 13 200 deliveries/s; latency p50 78–197 ms, p99 ≤ 360 ms; **no knee reached** |
| 12 × 1 000 at 100/s, device MRAI 30 s | 12/12 | 30.1 s (20.2 s after the last send) | keeps up under the MRAI-aware rule; the rest of this series was not in the archive |
| scale 12 × 1 000 | 12/12 | 32.5 s | one MRAI cycle |
| scale 30 × 1 000 | **30/30** (20/30 before the fix) | 36.0 s | |
| scale 60 × 1 000 | 60/60 | 50.2 s | 70 700 deliveries/s |
| scale 60 × 1 600 (96 000 routes) | 60/60 | 73.7 s | 78 100 deliveries/s, 3.1 Mb/s |

With MRAI 0 the ASR‑920 delivers in about 0.1–0.2 s; its processing limit is above 13 200 deliveries/s (next series: higher rates). With the default 30 s MRAI, convergence is one or two timer cycles regardless of load.

**Rate series per device and MRAI, 2026‑10‑23/24** (knee chart: `docs/results/knee-20261024.html` / `.png`, every point re‑judged with the current rule):

| Device | MRAI | Series | Highest rate kept up with | Note |
|---|---|---|---|---|
| ASR‑920 | 0 (pushed) | `series-20261024-000806`, 12 × 1 000 | ≥ 13 200 deliveries/s, no knee | done ≤ 0.2 s after our last send, p99 ≤ 360 ms, DUT CPU 54 % at the top rate |
| ASR‑920 | 30 s (default) | `series-20261023-233242`, 12 × 1 000 | ≥ 13 200 deliveries/s, no knee | 10–24 s after the last send = one MRAI cycle |
| 1841 | 0 (pushed) | `series-20261023-222540`, 6 × 50 | ≥ 480 deliveries/s, no knee | done ≤ 0.1 s after the last send, p99 ≤ 55 ms, CPU ≤ 10 % |
| 1841 | 30 s (default) | `series-20261023-220312`, 6 × 50 | ≥ 480 deliveries/s, no knee | 10–26 s after the last send = one MRAI cycle |
| MikroTik CRS106 | — | `series-20261023-125217`, 12 × 100 | below 264 deliveries/s | see DOC‑33: 2026‑10‑20 series kept up to 528/s; since 2026‑10‑22 a constant 25.7 s tail at 2/s |

Neither Cisco reached its knee: the next series need higher rates (ASR‑920 above 100 prefixes/s per router; 1841 above 16 per router or more routers).

**MikroTik regression (open):** the same 2/s run (12 × 100, 10 per UPDATE) took 0.6 s after the last send on 2026‑10‑20 and exactly 25.7 s on both 2026‑10‑22 and 2026‑10‑23, while its p99 latency stayed at ~2 s, so a small part of the routes or one receiver is held back ~25 s. The device also idles at 24–33 % CPU since then. To investigate with the run folders (`p2-20261023-125219`) and `/tool profile`.

**The ASR‑920:** the BGP table fits easily in its memory. The hardware forwarding table is smaller and depends on the SDM template (`show sdm prefer current`). In router role every best path is installed, so a scale step can overflow the hardware table before BGP struggles. That would be a finding, not a tool failure; check the log (`dut-bgp.log`) and `show platform hardware pp active feature cef …` if a scale step behaves oddly.

## Knee chart (`tools/tgen_knee_chart.py`)

One self-contained HTML page comparing the rate series of all tested devices (no network needed to open it):

```bash
tools/tgen_knee_chart.py                               # newest series per device and MRAI setting
tools/tgen_knee_chart.py ~/tgen-test-results/suite-...  # the series of one suite (the suite also writes knee.html itself)
```

1. **Delivered vs offered** (log-log): a device that keeps up stays on the diagonal; the knee is where its line bends away (hollow rings = past the knee).
2. **Seconds still incomplete after our last send**, with the knee limits (5 s, and 35 s for a device with a 30 s MRAI).
3. **Highest offered rate each device kept up with** (log bars): the comparison.

Colour follows the device (MikroTik blue, ASR-920 orange, 1841 aqua); dashed lines and lighter bars = the device's own 30 s advertisement interval. Every point is re-judged with the current knee rule (`tools/tgen/knee.py`, shared with `tgen_series.py`), so series measured with an earlier rule are shown correctly. Hover a point for its numbers; the table of all runs is at the bottom.

## P2 gate (spec §14)

| Check | Pass when |
|---|---|
| Sessions | 60/60 Established |
| Initial convergence | every receiver holds every expected route (59 × 10 000 = 590 000 each) |
| Correctness | 0 missing, 0 extra; per role: route server adds no AS, keeps the next hop; reflector adds ORIGINATOR_ID |
| Stability | 0 unexpected session resets |
| Generator validity | send lag p99 < 10 ms (paced mode) |
| CPU | node‑average p95 ≤ 70 % on every generator node |

## Results on the cluster (CM5, real hardware)

### P2 gate on the cluster: **PASSED** (2026‑10‑20, `p2-20261020-233819`)

60 routers × 10 000 prefixes against the BIRD 2 stand‑in on CMNODE06. Routers on CMNODE01–05 (CMNODE01 at 0.7 weight).

| Check | Result |
|---|---|
| Sessions | **60/60 Established**, setup p90 11.2 s, 0 resets |
| Initial convergence | **18.8 s**: all 60 receivers hold 590 000 routes each (35.4 M routes) |
| Correctness | 0 missing, 0 extra, 0 attribute violations, nothing added beyond the role |
| Announce latency p50 / p99 | 9.4 s / 18.6 s (n = 349 103): BIRD's queue under a 600 k burst |
| Withdraw convergence | 9.2 s (latency p50 / p99 4.6 s / 9.1 s) |
| DUT output | **1.88 M prefixes/s** (BIRD on one CM5) |
| Generator CPU (node average p95) | CMNODE01 2 %, CMNODE02 4 %, CMNODE03–05 2 %. Large headroom. CMNODE06 (BIRD) p95 25 % |

**Compared with the development machine** (x86, everything on one box): convergence is faster on the cluster (18.8 vs 28.6 s), because BIRD has its own node.

**Open observation:** session setup p90 is 11.2 s (2.7 s on the development machine). Likely BIRD bringing 60 passive protocols up on a CM5, or our connect retry after early refusals. It does not affect the gate. To look at in P3, where sessions start in the Establish phase.


| Date | Run | DUT | Sessions | Initial convergence | Announce latency p50 / p99 | Withdraw convergence | DUT output | Gate |
|---|---|---|---|---|---|---|---|---|
| 2026‑10‑20 | `p2-20261020-194352`: 12 × 100, route server, max rate | MikroTik CRS106‑1C‑5S, RouterOS 7.11 | 12/12, setup p90 2.4 s | 13.5 s | 6.8 s / 13.5 s | 2.4 s | **1 062 prefixes/s** | PASS |
| 2026‑10‑20 | `p2-20261020-200115`: same, repeat (DUT CPU 100 % mid‑run) | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.3 s | 13.4 s | 11.4 s / 13.4 s | 2.4 s | **1 070 prefixes/s** | PASS |
| 2026‑10‑20 | `p2-20261020-200829`: same, with BGP logging on the DUT | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 1.8 s | 13.3 s | 9.1 s / 13.3 s | 2.3 s | **1 075 prefixes/s** | PASS |
| 2026‑10‑20 | `p2-20261020-202630`: same, BGP debug logging on the DUT | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.5 s | 13.6 s | 8.9 s / 11.5 s | 2.4 s | **1 053 prefixes/s** (logging cost ≤ 2 %) | PASS |
| 2026‑10‑20 | `p2-20261020-214235`: 12 × 100, **router** (new default), polling 10 s | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.7 s | 14.7 s | 11.9 s / 14.3 s | 2.4 s | **966 prefixes/s** | PASS; AS + next‑hop‑self on 13 200/13 200 ✔ |
| 2026‑10‑20 | `p2-20261020-214711`: 12 × 100, **route reflector** | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.7 s | 14.9 s | 7.4 s / 14.8 s | 2.4 s | **957 prefixes/s** | PASS; **no ORIGINATOR_ID on 13 200/13 200** (INFO) |
| 2026‑10‑20 | `p2-20261020-220302`: route reflector, repeat (DUT view: 18 polls, 0 failed; sessions up 22:03:32–35) | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.7 s | 15.3 s | 11.9 s / 14.6 s | 2.6 s | **933 prefixes/s** | PASS; no ORIGINATOR_ID on 13 200/13 200 (INFO), repeatable |
| 2026‑10‑20 | `p2-20261020-221105`: route reflector, with packet capture on CMNODE02 | MikroTik CRS106‑1C‑5S, RouterOS 7.11.2 | 12/12, setup p90 2.7 s | 15.0 s | 8.5 s / 14.9 s | 2.5 s | **970 prefixes/s** | PASS; capture confirms the missing ORIGINATOR_ID |

**Reading:**
- **The CRS106 is the bottleneck.** 13 200 route deliveries (1 200 prefixes × 11 receivers) at about 1 060/s matches the 13.5 s convergence.
- **The latency is queueing.** All routers sent at once, so prefixes waited in the DUT's queue.
- **Generator CPU was about 0 %.** The cluster was not a factor.
- **Repeatable:** three runs within 1 % (1 062 / 1 070 / 1 075 prefixes/s; convergence 13.5 / 13.4 / 13.3 s). The DUT's CPU was still at 43–65 % a few minutes after the previous run.
- **RouterOS is not a transparent route server.** In the `route_server` role it added its AS (64500) to **all 13 200** delivered routes and kept the next hop (0 changed). RouterOS 7 has no route‑server mode and no filter that removes its own AS, so this is a property of the device. The gate reports it as INFO for real DUTs.
- **DUT clock:** synced by NTP from CMNODE01 since 2026‑10‑20 20:50: status `synchronized`, offset 23.5 ms at first sync. RouterOS logs with 1 s resolution. Before that the clock was unsynchronised (its log showed `01-02 00:40` / `06:11` while CMNODE01 showed 20:26).
- **Where the delay is (all in the DUT):**
  - session setup, about 2.5 s: connections are accepted one after another (its own log: 12 × OpenConfirm over 2 s);
  - distribution, about 13 s: 13 200 deliveries at about 1 070/s on one core at 100 % CPU, so prefixes queue;
  - withdrawals, 2.3 s: no attributes to process.

  Generator send lag and node CPU were negligible.
- **BGP log on RouterOS 7.11:** only "Entering OpenConfirm" (topics `route,bgp,debug,state`); sample in `tests/fixtures/dut-logs/`. Up/down times come from `--dut-poll`.
- **Decision (user, 2026‑10‑20):** the MikroTik is tested as a **router** by default. No idle wait before runs: the point is to load the router.
- **Router role:** correct (AS added and next hop = DUT on every route). It is about 10 % slower than in the route‑server role (966 vs about 1 060 prefixes/s): rewriting the next hop costs work, and polling may add a little.
- **Route‑reflector role, confirmed by a packet capture:** every route was reflected (0 missing), but RouterOS 7.11.2 adds **neither ORIGINATOR_ID (type 9) nor CLUSTER_LIST (type 10)**, both of which RFC 4456 §8 requires. It also adds **ATOMIC_AGGREGATE (type 6)** to every reflected route, without aggregating.
  - Capture: `tcpdump` on CMNODE02, all BGP traffic with 10.100.0.111.
  - UPDATEs **sent by the DUT** (`ip.src == 10.100.0.111`): 102 with attributes, each carrying types 1, 2, 3, 5 **and 6**, none carrying 9 or 10; 6 without attributes (withdrawals / End‑of‑RIB). Our own 2 announcements carry 1, 2, 3, 5 only.
  - Command: `tshark -r rr.pcap -Y "bgp.type == 2" -T fields -e bgp.update.path_attribute.type_code | tr "," "\n" | sort -n | uniq -c`.
- **DUT view:** `dut-sessions.jsonl` gives per‑session `E` flag, `last-started` and `prefix-count` (format: `tests/fixtures/dut-sessions/`). Summarised as `dut_view` in `report.json` and in the summary.
- **First rate series** (`series-20261020-224843`, router role, 12 × 100, **1 prefix per UPDATE**):

  | rate /router | offered deliveries/s | DUT output /s | convergence | after last send | p50 / p99 | DUT CPU |
  |---|---|---|---|---|---|---|
  | 2 | 264 | 264 | 50.1 s | 0.6 s | 611 / 943 ms | 100 % |
  | 4 | 528 | 516 (98 %) | 25.7 s | 0.9 s | 1 430 / 1 967 ms | 100 % |

  - At 4/s it kept up (98 % delivered, 0.9 s after the last send). The series stopped there only because of the old p99 rule.
  - *(Corrected below: 264/s was what we offered, not a limit. The router's CPU reads 100 % mid‑run in every run, so it does not show saturation.)*
  - Withdrawals at 2/s did not finish within `--withdraw-timeout 30` (100 prefixes take 50 s), so withdraw convergence was n/a. The series now raises the timeout itself.
- **Knee of the CRS106, router role, 12 routers** (`series-20261020-230313`, `series-20261020-231033`):

  | prefixes per UPDATE | keeps up at | falls behind at | delivered when overloaded |
  |---|---|---|---|
  | 1 | 528 deliveries/s (4/s per router): 98 %, 1.0 s after the last send | 792/s (6/s): 87 %, backlog 2.9 s | **686/s** |
  | 10 | 528/s (4/s): 100 %, 1.8 s | 1 056/s (8/s): 83 %, backlog 6.7 s | **872/s** |
  | about 100 (max‑rate runs) | — | — | **about 1 060/s** |

  - **Most of the cost is per route.** Packing more prefixes per UPDATE raises the ceiling by about 25 % (1 → 10) and 20 % more (10 → about 100).
  - The earlier reading "the limit is per message" was wrong: 264/s at 2/s was what we offered, not a ceiling.
  - **DUT CPU reads 100 % mid‑run in every run**, even when the router keeps up easily. RouterOS averages over the last second, measured inside our SSH login, so CPU does not show saturation; delivered rate and backlog do.
- **Next:** narrow the knees (1 prefix: 4.5–5.5/s; 10 prefixes: 5–7/s).

**Syncing the DUT clock with CMNODE01 (NTP):**
```bash
# on CMNODE01
echo "allow 10.100.0.0/24" | sudo tee /etc/chrony/conf.d/tgen-dut.conf && sudo systemctl restart chrony
# MikroTik (RouterOS 7)
ssh admin@10.100.0.111 '/system clock set time-zone-name=Europe/Belgrade'
ssh admin@10.100.0.111 '/system ntp client set enabled=yes mode=unicast servers=10.100.0.11'
ssh admin@10.100.0.111 '/system ntp client print'      # status: synchronized
sudo chronyc clients | grep 10.100.0.111               # on CMNODE01
```

## Results so far (development machine, x86, 2 cores, BIRD 2.14 on loopback)

| Run | Sessions | Initial convergence | Announce latency p50 / p99 | Withdraw convergence | BIRD output | Agent |
|---|---|---|---|---|---|---|
| 60 × 10 000, route server, max rate | 60/60 in 2.7 s | **28.6 s** (35.4 M routes) | 13.9 s / 28.2 s | 19.2 s | 1.24 M prefixes/s | 34 s CPU, 1.46 GB (all 60 routers in one process) |
| 12 × 5 000, route server | 12/12 | 0.34 s | — / 330 ms | — | 1.96 M prefixes/s | |
| 6 × 2 000, paced 1 000/s per router | 6/6 | 1.7 s | — | — | — | send lag p99 **1.4 ms** |
| 6 × 2 000, route reflector | 6/6 | 0.06 s | — | — | — | ORIGINATOR_ID on 100 % |
| 6 × 2 000, router (next‑hop‑self) | 6/6 | 0.04 s | — | — | — | NH = DUT, DUT AS prepended on 100 % |
| `tgen_p2.py` simulated 6‑node cluster, 12 × 2 000 | 12/12 | 0.2 s | 97 ms / 181 ms | 0.1 s | 1.5 M prefixes/s | gate PASS |

With every router sending at maximum rate at once, the latency figures are BIRD's queueing under a burst of 600 000 prefixes. That is a DUT property, which is exactly what the benchmark should expose. The real numbers come from the CM5 cluster.

## Known limits (P2)
- IPv4 only (D3). Receive mode `full` behaves like `timestamps`: full attribute storage and the exact diff come with the P4 analysis.
- Our routers do not answer ROUTE‑REFRESH (the DUT rarely asks; the Adj‑RIB‑Out is static).
- The agent runs per benchmark (CLI). The daemon with an HTTP API for the controller comes in P3.
