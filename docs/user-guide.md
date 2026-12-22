# TrafficGenerator user guide

TrafficGenerator emulates up to 600 BGP routers and up to 1 Gbit/s of crafted traffic on a six-node Raspberry Pi CM5 cluster (DeskPi Super6C). It benchmarks a device under test (DUT), such as a router or a route server: how fast it takes in and passes on routes, how it behaves when sessions flap, and what happens to traffic through it meanwhile.

This guide is for the person who runs it. The design and the measurements are described in `docs/03`–`docs/14`.

Contents: 1 Install and update · 2 First login · 3 The tabs · 4 Running a benchmark · 5 Traffic modeler (5.1 Advisor) · 6 MRT import · 7 Multi-device testing · 8 Reading a report · 9 Safety limits · 10 Backup, storage and versions · 11 Troubleshooting

---

## 1. Install and update

The cluster is CMNODE01–CMNODE06: management addresses 192.168.100.11–16 on `eth0`, test addresses 10.100.0.11–16. CMNODE01 is the control node. It runs the controller, the web interface and Ansible, and drives the other nodes over SSH.

**First install** (once, on CMNODE01, as your own user):

```bash
git clone https://github.com/vuckovic/TrafficGenerator.git ~/TrafficGenerator
bash ~/TrafficGenerator/deploy/controller-bootstrap.sh            # SSH keys to all nodes, node checks
bash ~/TrafficGenerator/deploy/controller-bootstrap.sh --install --test
cmake -S ~/TrafficGenerator/agent -B ~/TrafficGenerator/agent/build -DCMAKE_BUILD_TYPE=Release
cmake --build ~/TrafficGenerator/agent/build -j4
cd ~/TrafficGenerator/deploy/ansible && ansible-playbook services.yml -e ansible_user=$USER -K
sudo -u tgen tgen-controller set-password                          # the admin password for the web interface
```

`services.yml` installs the agent on all six nodes and the controller, Caddy (HTTPS) and the Debian packages on CMNODE01. Run it from `deploy/ansible`. It asks for your sudo password (`-K`).

**Update** (after a change is merged to `main`):

```bash
cd ~/TrafficGenerator && git pull
# only when agent/ changed (the release note says "needs agent rebuild"):
cmake -S agent -B agent/build -DCMAKE_BUILD_TYPE=Release && cmake --build agent/build -j4
cd deploy/ansible && ansible-playbook services.yml -e ansible_user=$USER -K
```

Then reload the page in the browser with **Ctrl+Shift+R**, so that no old scripts stay cached.

**Devices under test** are managed in the *Devices under test* table on the **Nodes & settings** page: *Add device*, *Edit* and *Remove*. Changes apply to the next run; no playbook or restart is needed. The table is kept in `/var/lib/tgen/duts.json` (part of every backup). The first time the controller starts without it, it copies `deploy/duts.toml` (or `deploy/duts.example.toml`) into it; after that the table is the configuration. The one exception: a device newly added to `deploy/duts.example.toml` by an update (such as the Cisco 4300) is added to the table once, when the controller restarts; if you remove it, it stays removed. Passwords and SNMP communities are never in the table: type them at start, or put `TGEN_DUT_PASSWORD_<NAME>=…` / `TGEN_DUT_SNMP_<NAME>=…` in `/etc/tgen/dut-passwords.env` and restart the controller. The command-line tools read the same table when run with `sudo`; without it they fall back to `deploy/duts.toml`.

**The lab devices** are all on the lab switch, with one port for both networks:

| Device | Name in the table | BGP (test) address | SSH address | Port |
|---|---|---|---|---|
| MikroTik CRS106 (RouterOS 7) | `mikrotik` | 10.100.0.111 | 192.168.100.111 | 1 Gb/s |
| Cisco ASR-920 (IOS-XE) | `asr920` | 10.100.0.200 | 192.168.100.200 | 1 Gb/s |
| Cisco 1841 (IOS 15.1) | `c1841` | 10.100.0.100 | 192.168.100.100 | 100 Mb/s |
| Cisco 4300 (IOS-XE) | `c4300` | 10.100.0.220 | 192.168.100.220 | 1 Gb/s, GE0/0/0; forwards at most 100 Mbit/s (licence) |

All use AS 64500. A new router needs its base configuration once, from the console: addresses, an SSH user and `router bgp 64500`. For the Cisco 4300 it is in `deploy/cisco-4300.cfg`. The BGP neighbours are added and removed by the controller for each run.

## 2. First login

Open **https://bgp.elfak.net:8443** (from the lab: the same address; Caddy holds the Let's Encrypt certificate). Log in with the admin password.

![Login](user-guide/login.png)

- The session lasts 12 hours. Changing the password ends all other sessions.
- Five wrong passwords from one address within 15 minutes block that address for 15 minutes.
- The flag in the top-right corner switches between English and Serbian (Cyrillic).

## 3. The tabs

| Tab | What it is for |
|---|---|
| **Benchmark** | One BGP run against a DUT: device, routers, scenario, optional traffic. The live view appears here while a run is active. |
| **Multi-device testing** | The same BGP benchmark run automatically on several devices with fixed steps (connection test, smoke, rate series, scale), one after another, with a comparison and a knee chart. |
| **Traffic modeler** | A data-plane run (TCP/IP or BGP stateless packets, no BGP sessions) from chosen senders through the DUT into a sink node, e.g. the AC2 1 Gbit/s test, and the Advisor sweep. |
| **Reports** | The report of a finished run: verdict, key figures, figures F1–F12, export. |
| **DUT logs** | The DUT's own log lines for a run, aligned to our timeline. |
| **History** | Every run: open the report, re-run with the same settings, pin, delete. |
| **Nodes & settings** | Node status, restart an agent, the devices under test, safety limits, storage, password. |

The three test pages start with a box that says **what is tested**, **what kind of test** it is and **which device** is under test:

| Page | What is tested | Kind of test | Device |
|---|---|---|---|
| Benchmark | How one device takes in BGP routes and passes them on, converges, and copes with flaps | Control plane (BGP sessions), one run with the load you set | The device chosen in *Device under test* |
| Multi-device testing | The same, on several devices, to compare sustainable rate, knee and scale | Control plane, fixed steps for every device; the Benchmark settings are not used | The devices you tick |
| Traffic modeler | How the device forwards packets: throughput, loss, latency | Data plane (packets, no BGP sessions) | The same device as on Benchmark (one shared choice) |

Only one run (or multi-device test) is active at a time. The top bar shows its state (IDLE, RUNNING, STOPPED) and the **Stop** button. Stop ends a run within about one second: every emulated router closes its session, the DUT configuration is removed and the report is still written.

## 4. Running a benchmark

![Benchmark tab](user-guide/benchmark.png)

### 4.1 Device under test

1. **Device:** pick one from the list (the *Devices under test* table on Nodes & settings), or *Custom (enter by hand)*.
2. **DUT role:**
   - **Route server:** passes routes on unchanged. BIRD can do this; IOS needs the Route Server feature.
   - **Route reflector:** iBGP.
   - **Router:** adds its own AS and itself as next hop. Use this role for data-plane traffic and for the MikroTik, which cannot act as a transparent route server.
3. **DUT configuration** card:
   - **Platform:** MikroTik RouterOS 7, Cisco IOS / IOS-XE, BIRD 2/3 or Quagga/FRR.
   - **SSH address:** the management address, e.g. 192.168.100.16 for BIRD on CMNODE06. The DUT IP above is the test address the routers peer with, e.g. 10.100.0.16.
   - **User:** the field shows the platform's default (`admin` or `root`) when it is empty. Fill in your own user when the default is not allowed to log in; for BIRD on CMNODE06 that is `vuckovic`.
   - **Password:** asked for at Start, used for this run only, never stored.
   - **Enable secret:** Cisco only, if your user is not at privilege 15.
4. **Configure the DUT before each run** (on by default): the controller adds one passive BGP neighbour per emulated router over SSH before the run, and removes exactly those afterwards (everything is tagged `tgen`). Cisco changes go to the running configuration only.
5. The buttons **Test connection**, **Preview config**, **Push now**, **Remove** and **Status** do the same steps by hand. Use Test connection before the first run on a new device.

### 4.2 Emulated routers

- **Routers (total)** and **Prefixes per router.** The controller spreads the routers over the nodes (CMNODE01 at weight 0.7, the DUT's own node gets none). *Set routers per node* fixes the split by hand.
- **Prefixes per UPDATE** (0 = as many as fit), **Seed** (the same seed gives the same prefixes), **Hold time.**
- **Import MRT…** replaces the generated prefixes with real ones from a RIB dump (section 6).
- The route limit of the device (from the device table, or *Route limit* in the form) is checked before the run: routers × prefixes must fit.

### 4.3 Scenario

Pick a **preset**, then adjust the phases if needed:

| Preset | Phases | Use |
|---|---|---|
| **Quick check** | establish, announce, steady 60 s, teardown | first run on a device; does everything arrive? |
| **Initial convergence** | establish, announce, teardown | time to full tables |
| **Throughput knee** | establish, announce, churn 600 s, teardown | sustained update load |
| **Resilience** | establish, announce, steady, flap (3 routers reset for 10 s), steady, teardown | recovery after session loss; use it with data-plane traffic |
| **Acceptance (AC1–AC6)** | establish, paced announce 1 000/s per router, steady 620 s, teardown; sets 60 × 10 000 and the full load | the acceptance test (BIRD on CMNODE06, Route server) |
| **Full IXP day** | churn, flaps, steady | a long mixed run |

### 4.4 Traffic during a BGP run (optional)

- **Send data-plane traffic through the DUT** (Router role): traffic from every router's node to the prefixes it announces, through the DUT.
  - Settings: rate (Mbit/s L1), frame size (IMIX, 64, 512 or 1518 B), destinations per router, and the baseline time before the next phase.
  - Rate guide: the ASR-920 is fine at 100–200 Mbit/s; use 10 Mbit/s for the MikroTik (it forwards in software) and for the 1841 (100 Mb/s port). The Cisco 4300 (an ISR 4331) has a 1 Gb/s port but its licence limits what it forwards to 100 Mbit/s, so use at most 90 Mbit/s; `show platform hardware throughput level` prints the limit.
  - For the run, the DUT gets a discard route for 10.0.0.0/8 (Null0 on Cisco, a blackhole on MikroTik) and ICMP redirects off. Both are removed afterwards. They keep traffic to withdrawn prefixes from leaking out through the DUT's default route.
  - **Turn the switch on after choosing the device and preset, and check it is still on before Start.** A Re-run of a run that had no traffic leaves it off.
- **Full-load traffic beside the run:** crafted traffic from every other node into a sink node while the BGP run is active (AC6). It does not go through the DUT.

### 4.5 Start and the live view

Press **Start run** and enter the password. The live view shows:
- sessions;
- initial convergence;
- propagation latency (p50/p99) against the offered load;
- the DUT's output and CPU/memory;
- generator health per node;
- control-plane health (API delay, live delay);
- data-plane or full-load figures when on;
- the events list.

When the run ends, the strip at the top links to the report.

## 5. Traffic modeler

![Traffic modeler](user-guide/traffic.png)

The **Traffic modeler** tab sends crafted packets through the DUT, without BGP sessions.

- **Device under test** (box at the top): the same choice as on the Benchmark page, so changing it on either page changes both. Choosing a device fills **Next-hop IP** with its address. The line under it says where the traffic goes; it warns when the next hop is not the chosen device, and when the next hop is empty (traffic goes straight to the sink, which tests only the generator). The device's name is kept with the run and shown in History and the report.

- Presets: smoke (190 Mbit/s, 60 s), **AC2 IMIX** (992 Mbit/s L1, 11 min), AC2 1518 B, 64 B at 300 kpps, BGP stateless smoke, **AC2 BGP stateless**. All of them send more than the Cisco 4300 (100 Mbit/s licence) and the 1841 (100 Mb/s port) can forward: for those two, lower the rate to 90 Mbit/s or less after choosing the preset.
- **Senders and sink:** CMNODE06 is the usual sink, and CMNODE01 is never offered as one.
- **Traffic type:** TCP/IP (frame size, protocol mix, flows, DSCP, TTL, ports, burst shape) or **BGP stateless** (UPDATE/WITHDRAW/KEEPALIVE mix, prefixes per UPDATE).
- The report shows sent and received rates, loss, the best 10-minute window, latency at the sink and CPU per node, with the AC2/AC3 verdict. AC2 is 940 Mbit/s L2 over 10 minutes with less than 0.1 % loss.

### 5.1 Advisor (RFC 2544 sweep)

The **Advisor** card under the Traffic form finds which traffic profile the DUT handles best and worst. It runs entirely in the lab; see `docs/14-p7f-advisor.md`.

1. Set up the Traffic form as for a normal run through the DUT: senders, sink, next hop. A sink is required, because loss is counted there.
2. Under **Vary**, pick one setting (packet size, flows per node, protocol mix, address selection, DSCP or traffic shape) and the values to try, comma separated. Optionally pick a second setting; every combination becomes a profile (at most 24).
3. Set the **top rate** (or press **From form**; about 100 Mbit/s for the Cisco 4300 and the 1841), the lowest rate, the resolution, the loss allowed (RFC 2544: 0) and the trial duration. The line under the fields shows how many trial runs that means and roughly how long it takes.
4. Press **Start sweep**. For each profile the controller runs a trial at the top rate; if frames are lost it halves the interval until it is narrower than the resolution. Every trial is an ordinary traffic run in History. Other runs and multi-device tests wait until the sweep ends, and **Stop sweep** (or Stop in the header) ends it.
5. The table shows each profile's throughput (the highest rate without loss), latency at that rate and the number of trials, with the best row green and the worst amber. When every profile reaches the same throughput (for example all at line rate), no row is marked worst and the best is the one with the lowest p99 latency. A profile flagged *senders fell short* is only a lower bound for the DUT and is left out of the comparisons. **Advice** explains the result: a packet-rate limit, too few or too many flows, bursts, DSCP queues, and when the senders or the sink rather than the DUT set the limit.
6. **Apply** (or **Apply the best profile to the form**) loads a profile with its throughput as the rate into the Traffic form.

For published figures, use trials of at least 60 s and report the best and the worst profile together.

![Advisor after a sweep](user-guide/advisor.png)

## 6. MRT import (real routing tables)

**Import MRT…** next to *Emulated routers*:
1. **Upload file…** or give a URL, e.g. `https://data.ris.ripe.net/rrc00/latest-bview.gz`. The controller downloads only from public addresses.
2. The scan runs on the controller. Then pick the peers (*Pick the largest* takes the N biggest) and caps for total and per router.
3. **Preview** shows what each router gets and what was left out: duplicates, lab subnets, reserved ranges, very short prefixes.
4. Click **Use these routes**.

MRT prefixes are real public addresses. They are refused together with data-plane traffic, and on hardware DUTs unless *Allow MRT routes on hardware DUTs* is on in the safety limits.

## 7. Multi-device testing

![Multi-device testing](user-guide/scheme.png)

This page runs the Benchmark page's BGP test on several devices with the same fixed steps, so they can be compared side by side. Unlike Benchmark, you do not set the load: every device gets the steps and sizes shown below, and the Benchmark settings are not used.

1. **Devices:** tick the devices (they run in the order shown) and type each one's SSH password. *Connection* turns green when the login works.
2. **Sizes** shows what each step uses, from the device table (*Multi-device test sizes* in its Edit dialog): smoke size, rate-series size and rates, MRAI variants, scale ladder.
3. **Steps:**
   - Connection test;
   - Smoke (one run at max rate);
   - Rate series (paced runs from the lowest rate up until the knee; on Cisco once with the device's own MRAI and once with MRAI 0);
   - Scale (larger and larger tables until one fails).
4. **Pause between runs** (30 s) and **Stop on failure** (a failed connection test or smoke skips the rest of that device).
5. **Start multi-device test.** The estimate gives the expected duration (about four and a half hours for all four lab devices with every step on; untick devices or steps for a shorter test). Don't log in to the DUTs while it runs: the MikroTik's CPU is small.

The result is a **comparison table** (sustainable rate, knee, deliveries/s, largest scale), exportable as CSV or Markdown, and a **knee chart** (delivered against offered, log/log). The knee is where the DUT falls behind: its output drops below 90 % of what is offered, or routes are still missing more than 5 s plus the device's MRAI after the last send.

## 8. Reading a report

![Report](user-guide/report.png)

- **Verdict table:** PASS / FAIL / INFO per check (sessions, convergence, missing/extra routes, resets, attributes for the role, send lag, node CPU, DUT log, data plane, F11). INFO means the check is reported but cannot fail, e.g. attributes on a real device.
- **Acceptance criteria (AC1–AC6)** on every BGP run. INFO when the run cannot show a criterion; for example, AC2 needs the full load for 10 minutes.
- **Key figures:** convergence, latency p50/p99, DUT output (prefixes/s, prefixes per UPDATE), correctness counts, controller health and its peaks.
- **Figures F1–F12:** sessions, convergence per receiver, latency CDF, latency over time, DUT output, CPU per node, DUT CPU/memory, port counters (SNMP), and **F11**: packets per second to each flapped router during a flap. F11 shows the blackhole time, the convergence back to ≥ 99 %, and the collateral loss on the other routers.
- **Notes, Export** (CSV, JSON, PDF, HTML) and **Regenerate** (re-runs the analysis, e.g. after a DUT log was uploaded).
- **DUT logs** tab: the device's BGP lines aligned to our clock. The offset is found automatically; a time zone such as CET is read from the time stamp. It also flags unexpected session downs and whether the device's up/down counts agree with ours.

Common readings:
- **Missing 0, extra 0** is the main correctness result.
- **looped_rx** on Cisco is normal: IOS sends a router's own routes back to it, and the router drops them.
- **Convergence ≈ 30 s on a Cisco** is its default MRAI (advertisement interval), not slowness. Run with MRAI 0 to see the device's own speed.
- **MikroTik** (RouterOS 7) holds every update for about 15–26 s and sends about 1 050 prefixes/s at most (see doc 13).

## 9. Safety limits

**Nodes & settings › Safety limits** are checked before every run and scheme step. A run above a limit is refused with the reason.
- Max routers (180) and max prefixes in total (2 000 000).
- Max duration (3 600 s; `max_duration_s` in `/etc/tgen/controller.toml`).
- Max data rate (1 000 Mbit/s).
- **Subnet allow-list:** the DUT address must be in one of these; empty means any.
- MRT: networks never to import, and whether MRT routes may go to hardware DUTs.

Per device: the **route limit** and the **memory guard** (minimum % free on the DUT before a run) in the device table on Nodes & settings.

## 10. Backup, storage and versions

- **Backup:** `sudo tgen-controller backup` writes `/var/backups/tgen-<time>.tar.gz`. It contains runs, MRT dumps, the database, the session key, the DUT host keys, the device table and `controller.toml`, and works while the controller runs. Add `--no-mrt` to leave out large dumps.
- **Restore:**
  ```bash
  sudo systemctl stop tgen-controller
  sudo tgen-controller restore /var/backups/tgen-<time>.tar.gz
  sudo systemctl start tgen-controller
  ```
  The current data is moved to `/var/lib/tgen.before-restore-<time>`, and nothing is deleted.
- **Storage** (Nodes & settings): disk use, and the limits keep newest N runs (0 = no limit), runs at most N GB (10) and keep newest N MRT dumps (5). Old runs are deleted after each run, oldest first. **Pin** a run in History to keep it for ever. Runs that belong to a multi-device test are always kept.
- **Versions:** `sudo -u tgen tgen-controller versions` lists the installed packages. If they differ (major.minor) from the versions the acceptance run passed with, the controller warns in its log and on the settings page.

![Nodes & settings](user-guide/settings.png)

## 11. Troubleshooting

| Message or symptom | Cause | What to do |
|---|---|---|
| `DutError: … Permission denied` (SSH user named in the message) | The SSH user was empty, so the platform default (root/admin) was tried and refused | Fill in **User** in the DUT configuration card (BIRD on CMNODE06: `vuckovic`) |
| `Could not create directory '/opt/tgen/.ssh' (Read-only file system)` | An old controller (before P7c) | Update; host keys now live in `/var/lib/tgen/ssh/known_hosts` |
| `… is not in the allowed subnets` | The DUT address is outside the subnet allow-list | Add the subnet under Safety limits, or correct the DUT IP |
| `… routes is above the route limit of …` | routers × prefixes exceeds the device's route limit | Fewer routers or prefixes, or raise the device's *Route limit* on Nodes & settings if the device can take it |
| `MRT prefixes are real public addresses …` | MRT import to a hardware DUT | Use BIRD/FRR, or allow it under Safety limits |
| `Another run is active` / `A multi-device test is running` | Only one run at a time | Wait, or Stop it |
| Sessions stay Idle on a Cisco after the routers moved nodes | The Cisco kept old ARP entries | The agents send gratuitous ARP; if it persists, `clear arp-cache` on the DUT |
| No data-plane section in the report | The data-plane switch was off at Start | Turn on *Send data-plane traffic through the DUT*, check it before Start |
| Report says "BIRD logged no session-up lines" | BIRD's `log` setting does not include trace messages | Put `log syslog all;` in `/etc/bird/bird.conf` |
| Run marked **stopped** after `systemctl restart tgen-controller` | A clean restart stops the run like Stop does; the report is kept | Start the run again; only a crash marks it *failed* |
| Download (MRT) fails: `… is not a public address` | The controller refuses URLs into the lab | Use a public URL, or set `mrt_fetch_private = true` in `controller.toml` for a local mirror |
| Version warning on the settings page | A Debian package update changed a major.minor version | Run the Acceptance preset once; if it passes, update `tested-versions.json` |
| Page looks broken after an update | Old scripts cached | Ctrl+Shift+R |

Logs: `journalctl -u tgen-controller` on CMNODE01, `journalctl -u tgen-agent` on any node. Settings › **Restart agent** restarts one node's agent; it is refused during a run.
