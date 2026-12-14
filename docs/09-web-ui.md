# 09 — Web interface (P3c)

The browser interface at `https://bgp.elfak.net:8443`. It follows the frozen controls (doc 04 v1.2) and the locked design (`docs/design/`, v1.4 since 2026‑11‑18, §14), and talks only to the controller API (doc 08).

Status: confirmed 2026‑11‑03. **P3c‑1 built** (2026‑11‑03): login, header, Benchmark tab, live view. **P3c‑2 built** (2026‑11‑12): Test scheme tab with the scheme runner and the network topology (§10). **P3c‑3 built** (2026‑11‑12): History, Reports, Nodes & settings (§11). **P4 reports built** (2026‑11‑12): figures F1–F12, comparison, PDF and HTML export (§12). Browser test `tests/controller/ui_e2e.py` passes.

## 1. How it is built and served

- **Served by the controller**, same origin as the API: `/` is the interface, `/api` and `/ws` the API. One login cookie, no CORS, nothing else to install.
- **No build step.** Plain HTML, CSS and JavaScript modules in `ui/web/`, copied to `/opt/tgen/ui/web` by `services.yml`. Nothing to compile on the nodes; there is no npm on the cluster.
- **Libraries, kept in the repo (no CDN at run time; the lab works offline):**
  - **uPlot** (MIT) for the time charts, as the design says;
  - **Manrope** (OFL, since design v1.4) and **IBM Plex Mono** (OFL) as local font files.
- **Texts** come from `ui/i18n/labels.csv`, served as JSON by `GET /api/i18n` (no login needed, so the login page is translated too). The language choice is kept per browser (G9). Number formats follow the `_lang.*` rows.
- **Screens follow the design artboards one to one**: the same colours, sizes, explanations on hover and keyboard focus, and phone‑width stacking.

## 2. Delivery in three steps

| Step | Contents | Needs in the controller |
|---|---|---|
| **P3c‑1 Benchmark** | Login page; header with tabs, language, run badge, Start / Stop, log out. **Benchmark tab:** Device under test with the **device selector (U0)**, role, DUT IP / ASN; DUT configuration (U8–U18) with Test connection · Preview config · Push now · Remove · Status; emulated routers (count per node or total, prefixes per router, seed, ASN range); scenario presets and phase parameters (C). **Live view:** sessions, convergence, latency (uPlot, cursor, zoom, window), DUT output, **port and link use (M9)**, generator health, control‑plane health (AC6), events. | `GET /api/i18n`; static files; the scenario takes a memory‑guard value (U17); the live tick carries the DUT port and link use; the agent reports node temperature (agent 0.4.1) |
| **P3c‑2 Test scheme** | The whole Test scheme tab (K1–K11): instructions, devices with passwords and connection tests, steps, estimate, progress grid, comparison table, knee chart (three views). | a **scheme runner** in the controller (`POST /api/schemes`, `GET /api/schemes/{id}`, stop). It runs the same steps as `tgen_suite.py` as ordinary runs, one after another, with the knee rule from `tools/tgen/knee.py` |
| **P3c‑3 History and settings** | **History** (H1–H3, H5): list, open, re‑run, delete. **Reports** (X1, X5, X6): the run report page with header, verdict table, key figures and tables from `report.json`; export JSON / CSV. **Nodes & settings**: node status (S1), safety limits (S3), change password (S6). | `POST /api/password`; settings stored in the controller |

## 3. Left for later phases (as already planned)

- **P4 reports:** figures F1–F12, report comparison (X4) and PDF export.
- **P5:** DUT logs tab (L), SNMP polling (U5).
- **P6 data plane:** Traffic tab (T), H4 packet capture, router traffic.
- **Detailed router editing** (R3c–R3e paste and per‑router receive mode, R6–R11 attributes): the tab shows the generated routers; editing them needs planner and agent support. I propose P4, unless you want it earlier.
- **Profiles (G7):** saving whole configurations, in P3c‑3 if time allows.

## 4. Tests

- **Browser end to end** (Playwright, the same loopback setup as `tests/controller/test_e2e.py`):
  - log in;
  - run a quick check from the Benchmark tab and follow the live view;
  - run a two‑step scheme against the Cisco mock;
  - switch the language;
  - check the explanations, keyboard focus and phone width.
- **Screenshots** of every screen compared with the design previews by eye, in both languages.
- **On the cluster:** you run one benchmark and one scheme from the browser.

## 5. Open points

- **Password file for unattended schemes** (the earlier question 2). Until you decide, a scheme asks for each device's password when it starts, and keeps it in memory only.

## 6. P3c‑1 as built (2026‑11‑03)

- **Files:**
  - `ui/web/index.html`, `app.css`;
  - `js/app.js` (screens), `js/chart.js` (latency chart), `js/i18n.js`, `js/api.js`;
  - `vendor/uplot` (uPlot 1.6.31, MIT) and `vendor/fonts` (IBM Plex Sans and Mono, Latin and Cyrillic, OFL).
- **Not yet in P3c‑1:**
  - The BIRD stand‑in entry in the device list. The controller cannot start the stand‑in yet; a BIRD you run yourself works as *Custom* with platform BIRD.
  - Profiles (G7) and SNMP (U5).
  - The routers table shows the planned routers and their live session state; editing them comes later (§3).
- **Browser test**, against the loopback setup:
  - log in (wrong password, then right);
  - device selector and DUT buttons on the Cisco mock;
  - a quick check against BIRD, configured by hand: live sessions, convergence, chart, routers table, health, events, DONE with summary links;
  - Serbian, including after a reload;
  - a Cisco‑mock run with the port card, stopped from the browser;
  - phone width (390 px, no horizontal scroll), first visit in the browser's language;
  - Nodes & settings, and no browser errors.

## 7. Run strip (2026‑11‑12)

Requested by the user after the first cluster test: pressing Start gave no visible sign that a test was running (the header badge alone was too easy to miss). Added as **G10** (doc 04).
- **Behaviour:** see doc 04 G10.
- **Translations:** all texts in English and Serbian Cyrillic (`ui.strip.*`, `ui.starting`). The port line (duplex, up/down) is now translated too.
- **Browser test:** checks the strip in both languages at Start, while running (phase n of m, progress, spinner), finished (with the summary link) and stopped, plus the title marker.
- **Previews:** `docs/design/previews/run-strip-en.png`, `run-strip-sr-cyrl.png`.
- **Commits:** 0476bde (strip), and this change (Serbian checks, translated port line).

## 8. KPI tiles hold six‑digit values (2026‑11‑12)

Reported by the user: a five‑digit latency made the *Latency p99 (now)* value wrap to a second line, which pushed the chart and everything below it down and back up.
- **Fix:** every KPI tile is at least 190 px wide, enough for "999 999 ms" on one line (10 monospace characters at 24 px), and the value never wraps. The small line under the value always reserves two lines. The tiles sit two by two in the live column on a 1440 px screen, or four in a row when there is room.
- **Browser test:** puts "999 999 ms" into the tiles at 1440, 1280, 1024 and 390 px and checks that each stays on one line and the chart does not move.

## 9. P3c‑2 Test scheme — plan (2026‑11‑12)

The confirmed controls K1–K11 (doc 04 v1.2), plus **K12 Test network topology** (proposed 2026‑11‑12, at the user's request; design on the canvas, *Test scheme* artboards, English and Serbian).

- **Scheme runner (controller):**
  - `POST /api/schemes` `{devices: [{profile, password?, enable?}], steps: [test, smoke, series, scale], pause_s, stop_on_failure}` → `202 {id}`;
  - `GET /api/schemes/{id}`: progress grid, comparison rows and knee‑chart series;
  - `POST /api/schemes/{id}/stop`; `GET /api/schemes` (history).
  - It runs the same steps as `tools/tgen_suite.py` as ordinary runs (each one appears in History), one at a time, with the device sizes and MRAI variants from the device table (Nodes & settings) and the knee rule from `tools/tgen/knee.py`.
  - Passwords are kept in memory for the scheme only.
- **Topology (K12):** `GET /api/topology` (no secrets): nodes with management and test addresses and roles, devices with BGP and SSH addresses, model, AS and port, gateway, public address, emulated‑router range. The page draws it as one SVG and highlights the device in the running step.
- **Open point:** the physical wiring between the Super6C board port ETH0 and the three devices (one lab switch? which ports?) is drawn as "Lab switch" until confirmed.

K12 approved by the user on 2026‑11‑12 ("this is it"); doc 04 is now v1.3.

## 10. P3c‑2 as built (2026‑11‑12)

- **Controller** (`controller/tgen_controller/scheme.py`, `app.py`, `store.py`):
  - `SchemeRunner` runs, for each chosen device in turn: connection test → smoke → rate series (one per MRAI variant in the device table, rates from it, stops after the first rate past the knee, `tools/tgen/knee.py`) → scale ladder (stops at the first step that does not pass; timeouts from the measured delivery rate, as `tgen_suite.py`). Each step is an ordinary run (`establish → announce at the rate → withdraw`), so it appears in History with its own report.
  - A failed connection test or smoke skips the rest of that device when *Stop on failure* is on; the scheme goes on with the next device.
  - While a scheme runs, single runs and Push / Remove are refused (409). Stop scheme stops the running test within the usual 1.5 s and skips the rest. A controller restart marks an unfinished scheme failed.
  - Stored in SQLite (`schemes` table, one JSON document per scheme): plan, progress grid, results per device, comparison rows (K10), knee‑chart series (K11). **Passwords are not stored**: they are kept in memory for the scheme only, or come from `TGEN_DUT_PASSWORD_<PROFILE>` on the controller.
  - Progress is published on `/ws/live` as `{type: "scheme", scheme: {...}}` after every change.
- **API:**
  - `POST /api/schemes/plan {devices, steps, pause_s}`: sizes from the file and the estimate (K3, K7);
  - `POST /api/schemes {devices: [{profile, password?, enable?}], steps, pause_s, stop_on_failure}` → `202 {id}`;
  - `GET /api/schemes` (list), `GET /api/schemes/{id}`, `POST /api/schemes/{id}/stop`;
  - `GET /api/topology`: nodes (management and test address, controller, agent port), devices (BGP and SSH address, platform, AS, port, link speed), both subnets, gateway, public address, first emulated‑router address. No secrets.
  - `/api/health` also shows the active scheme.
- **Web page** (`ui/web/js/scheme.js`, view in `index.html`):
  - K1 instructions (can be hidden); K12 topology as one SVG built from `/api/topology`, the device under test highlighted (*testing now*, *waiting*, *done*), export SVG / PNG; K2 devices with password field and Test button; sizes and MRAI variants from the file; K3 steps, K5 pause, K6 stop on failure, K7 estimate (remaining and total, per device); K8 Start / Stop scheme; K9 progress grid with a link to the live view or to each run's summary; K10 comparison with CSV and Markdown export; K11 knee chart in three views (delivered vs offered log–log, time after last send with the limits, sustained bars), cursor and slider with readings, export SVG / PNG.
  - The run strip (G10) shows *Test scheme <id>: <device> · <step>* above the current run, and *Test scheme finished / stopped / failed* with a link to the results. The header Stop button stops the scheme.
  - All texts in English and Serbian Cyrillic (`scheme.*`, `ui.strip.scheme*`). Step details come from the controller as data and are translated on the page.
- **Settings** (optional, `controller.toml`): `public_url`, `gateway`, `board_switch`, `lab_switch` (once set, the "wiring not confirmed" note disappears).
- **Tests:**
  - `tests/controller/test_e2e.py` run 4: a full scheme on the Cisco mock (test, smoke, 2‑rate series, 2‑step scale = 5 runs), 409 for a second scheme and for a single run, progress, comparison, knee series, no password stored, live messages; then a scheme stopped during its smoke.
  - `tests/controller/ui_e2e.py`: the scheme page in the browser (topology, instructions, password check, Test, estimate, start, strip, highlight, progress, comparison, three chart views, CSV and SVG export, Serbian, phone width).
  - `tests/controller/test_units.py`: comparison and knee tables, scheme store, restart.
  - Results 2026‑11‑12: test_e2e all pass, ui_e2e 66 checks pass, units 13 pass. Screenshots: `docs/web-ui/scheme-*.png`.
- **Jira / Confluence:** DOC‑49 (done), DOC‑50 (execute the cluster test plan); Confluence page *TrafficGenerator — Test plan: Web interface P3c‑2 (Test scheme tab)*, 34 tests.

## 11. P3c‑3 as built (2026‑11‑12)

Controls H1–H3, H5 (History), X1, X5, X6 (Reports) and S1, S3, S6 (Nodes & settings), as planned in §2. Figures F1–F12, report comparison (X4) and PDF stay in P4; capture (H4), sink node (S2), IP pool (S4), workers (S5) and the control‑plane reservation form (S7) stay with their phases.

- **History** (`ui/web/js/history.js`): every run (up to 500), newest first: time and run id, name, run type (single run or *Test scheme s‑…*, linked), device, routers × prefixes, duration, key metric (initial convergence and p99), verdict chip (PASS, FAIL, running, stopped, failed). Every column sorts; search by name, run id or device; filters for run type and verdict. Actions: **Open report**, **Re‑run** (loads device, DUT settings, routers and phases into the Benchmark tab; nothing starts until Start), **Delete run** (asks first; refused while the run is active).
- **Reports** (`ui/web/js/report.js`), `#reports/<run id>`:
  - header: run id, date, duration, state, scheme it belongs to; title *device · name · routers × prefixes*; DUT role, nodes, controller and agent versions; a picker for other runs;
  - **Verdict** table from the analysis gate (PASS / FAIL / INFO with the measured result);
  - **Key figures** (sessions and setup time, initial convergence, after the last send, withdraw convergence, DUT output and prefixes per UPDATE, link use, missing / extra routes, resets, controller health), **latency** percentiles for announce and withdraw, **generator nodes** (routers, CPU p95, memory);
  - **latency and offered load over the run** from the samples stored during the run (uPlot, elapsed time, All / 5 min / 1 min, cursor and window sliders);
  - phases with start, duration and parameters; device under test; events; links to every run file;
  - **Notes** (X5), saved with the run and included in the CSV export; **Regenerate** (X6) runs the analysis again on the run folder; **Export CSV** (`/api/runs/{id}/report.csv`, metric,value), **Export JSON**, **summary.txt**.
  - The finished‑run strip now links to the report.
- **Nodes & settings** (`ui/web/js/settings.js`):
  - **Node status** (S1): reachable, agent version and state, link speed / duplex of the traffic interface, EEE (from `ethtool`, — when not available; ⚠ when on), CPU %, cores, RAM free / total, SoC temperature, clock offset; **Restart agent** per node (asks first; refused during a run or scheme). Needs **agent 0.4.2** (`host` block in `/v1/status`, `POST /v1/restart`, doc 07).
  - **Safety limits** (S3): max routers (180), max prefixes in total (2 000 000), max duration (from `controller.toml`, 3600 s), max data rate (1000 Mb/s, applies from P6), DUT subnet allow‑list. Saved in the controller's database; checked before every run and scheme step (`422` with the reason).
  - **Change password** (S6): current password, new one twice (at least 10 characters). The new hash is kept in the database (the controller cannot write `/etc`); `sudo -u tgen tgen-controller set-password` on CMNODE01 sets a new one in `controller.toml` and clears the one from the page.
- **All texts** in English and Serbian Cyrillic (`history.*`, `report.*`, `settings.*`).
- **Tests:** `test_e2e.py` (limits, notes, CSV, regenerate, password change and login, node facts, agent restart exits with 75), `ui_e2e.py` (history list, filter, search, sort, report page with every section, notes kept after reload, regenerate, CSV, re‑run, delete, node status, limits applied, password change, Serbian, phone width for every tab). All pass. Screenshots: `docs/web-ui/history-en.png`, `report-en.png`, `report-sr.png`, `settings-en.png`.
- **Update on CMNODE01:** rebuild the agent (`cmake --build agent/build -j4`, 0.4.2) before running the playbook; install `ethtool` on the nodes for the EEE column.

## 12. P4 reports as built (2026‑11‑12)

Spec §12 figures, controls X1–X4 (doc 04), the locked report design (F2, F3, F5, F7, F9 artboards).

- **Figure data** (`tools/tgen/figures.py`): at the end of every run the analysis also writes `figures.json` (about 15–20 kB) from the agents' results (per‑router times, the sampled prefixes), the per‑second live samples (`live.jsonl`), the DUT polls (`dut-sessions.jsonl`), the phases and the events. Served by `GET /api/runs/{id}/figures`; runs analysed before P4 get it with **Regenerate**.
- **Agent 0.4.2** also records every session up and down with its time (`session_events`), for F7 and F9.
- **Figures** (`ui/web/js/figs.js`, `repfigs.js`), drawn as SVG so they print, export and compare cleanly:

| Figure | Shows | Source |
|---|---|---|
| F1 Session establishment | established sessions over time; slowest routers' setup time | router times |
| F2 Initial convergence | % of expected routes, all receivers and the slowest, time to 100 % marked | sampled prefixes |
| F3 Latency CDF | announce and withdraw, log axis, p50/p99 | sampled prefixes |
| F4 Latency vs offered load | p50/p99 per second, offered rate on the right axis, lin/log | live samples |
| F5 Throughput knee | delivered vs offered, binned by offered rate, p99 (stepped‑load runs; otherwise a note pointing to the scheme's knee chart) | live samples |
| F6 Backlog | route copies sent but not yet received, routes held | live samples |
| F7 Heatmap | routers × time, % of expected routes, session‑down cells | sampled prefixes, session events |
| F8 Correctness | per receiver: expected, received, missing, extra, looped | router results |
| F9 Event timeline | phases, our sessions up/down, the DUT's established count, controller events (DUT log lines: P5) | session events, DUT polls, events |
| F10 DUT resources | free memory, CPU, established sessions (when the controller configured the DUT) | DUT polls |
| F11 Data‑plane convergence | placeholder: P6 | — |
| F12 Generator health | CPU per node with the 70 % limit, send lag p99 | live samples |

- **Interaction (X2):** value cursor by mouse and slider with a readout line on every figure; time figures have 1×/2×/4× zoom, a window slider and *zoom to a phase*; series shown or hidden from the legend; lin/log on F4.
- **Export (X3):** each figure as SVG, PNG and CSV; **Export PDF** prints a print layout (browser print → *Save as PDF*: no controls, two figures per row, cards not split); **Export HTML** downloads the report as one file with the figures inline; CSV / JSON as before.
- **Comparison (X4):** *Compare…* picks 2–5 finished runs → `#reports/compare:<id>,<id>…`: side‑by‑side metrics (device, role, size, sessions, convergence, withdraw, latencies, output, missing/extra, resets, lowest free memory, verdict; CSV) and overlaid F2, F3, F5, F10.
- **Texts** in English and Serbian Cyrillic (`fig.*`, `cmp.*`).
- **Tests:** `test_e2e.py` (figures.json for every run, F2 reaches 100 %, session events), `ui_e2e.py` (F1–F12 on the page, cursor, zoom, legend, heatmap, timeline, SVG export, HTML export, print layout screenshot, comparison of 3+ runs). All pass. Screenshots: `docs/web-ui/report-figures-en.png`, `compare-en.png`.

## 13. P5 DUT logs and SNMP as built (2026‑11‑13)

Full description in doc 10. In the page:

- **DUT logs tab** (`#logs/<run>`, `ui/web/js/dutlogs.js`): log files with upload and removal, platform and
  clock offset with *Apply and evaluate*, summary tiles, first error, events by phase, unexpected downs with
  cause, agreement, events table with search and filters and an *Unclassified lines* tab. Report page: *DUT log* button.
- **F9** gets the DUT log lane: DUT events shifted to our clock (green up, amber warnings, red errors), readout
  "DUT R03 Session down — hold time expired".
- **U5** on the Benchmark tab (Device under test card): SNMP checkbox, community, address, *Test SNMP*, status line.
- **F10** draws SNMP CPU and memory when the SSH polls give none; new **F10b** "DUT port and BGP over SNMP":
  port in/out Mb/s and BGP updates/s received from our peers (right axis). The report's DUT table gets an SNMP line.
- Labels `dl.*`, `snmp.*`, `fig.f10s*` in English and Serbian Cyrillic.

## 14. New look, design v1.4 (2026‑11‑18)

The user tried a restyle modelled on a reference dashboard ("SELLO") on the branch `ux/sello-test` and chose it for `main`. Design details in `docs/design/README.md` v1.4.
- **What changed:** `index.html` (left sidebar with icons, top bar with the page title, node rail, figures row at the top of the Benchmark tab), `app.css`, colours in the scripts, the latency chart colours (`chart.js`), Manrope font files in `vendor/fonts`. In `app.js`: the page title follows the tab, the node rail and the small figures on the *Sessions* card are filled from the same live data as *Generator health*.
- **Unchanged:** every control and its ID, texts and translations, the API, the language selector top right.
- **KPI rule (§8):** checked again with "999 999 ms" in every tile at 1440, 1280, 1024 and 390 px: one line each, no overflow.
- **Tests:** no page has a horizontal scroll at 390 px. `tests/controller/ui_e2e.py` selectors are unchanged (`#tabs a`, `header .langsel`, KPI IDs). Run it on the cluster after the update; its screenshots replace `docs/web-ui/*`.

## 15. Traffic tab and per‑node routers, P6c (2026‑12‑09)

- **Traffic tab** (`#traffic`, `ui/web/js/traffic.js`): senders (checkboxes), sink (S2, CMNODE01 not offered), next hop (empty = the sink), rate in Mbit/s L1 or kpps with the per‑node split and the IMIX L2 estimate, rate split (weighted keeps CMNODE01 at 0.7, or equal), duration and ramp‑up, shape (constant, on/off, ramp), packet size (IMIX, fixed, range), TCP/UDP/ICMP mix, flows per node, address order, subnets, ports, TCP flags, DSCP and TTL, payload, marker, TX and sink threads. Presets: smoke (190 Mbit/s, 60 s), AC2 IMIX (992 Mbit/s, 11 min), AC2 1518 B (955 Mbit/s), 64 B at 300 kpps. Warnings for TTL ≤ 1, a node above its cap, a high ICMP share and the marker off. The top bar's Start starts traffic while this tab is open.
- **M7 live view** on the same tab: sent and received L2 Mbit/s (with L1 and kpps), running loss, time, a sent/received chart and the per‑node table (role, rate, kpps, CPU, busiest core). When the run ends: the AC2/AC3 verdicts and a link to the report.
- **Reports:** a traffic run gets its own key figures (frames sent and received, steady and best‑10‑min rate, loss, reordering and ring drops), sink latency in µs, per‑node loss and CPU, and the sent/received chart instead of F1–F12. **History** shows "Traffic: n senders → sink" with rate and loss; *Re‑run* fills the Traffic tab.
- **R1 routers per node** (Benchmark, Emulated routers card): "Set routers per node" opens one field per node, filled from the automatic split; the DUT's own node is locked at 0; the total follows the sum.
- **Not yet:** T4 *Resolve* button (the agent resolves the next hop when the run loads and the event shows the MAC), T5 *scenario prefixes* and F11 (P6d), T12 refresh, T16 (P6e), T2 "0 = until Stop".
- Labels `traffic.*`, `routers.per_node.*` in English and Serbian Cyrillic.

## 16. Data‑plane traffic through the DUT and F11, P6d (2026‑12‑10)

- **Benchmark tab:** a card under Scenario, "Send data‑plane traffic through the DUT": total rate (Mbit/s L1), frame size (IMIX, 64, 512, 1518 B), destinations per router and the baseline before the next phase. A note says what the run changes on a Cisco DUT, or warns when the role is not Router. Re‑run fills it.
- **Live:** the hero card adds "Data plane: received Mbit/s · loss %".
- **Report F11:** packets/s delivered to each flapped router and the mean of the others, with the phases; a table per event and router with the blackhole, convergence time (back to ≥ 99 % for 3 s), loss‑derived time and baseline. The verdict gets INFO rows "data plane" and "F11 …".
- Labels `dp.*`, `fig.f11.*`.

## 17. BGP stateless on the Traffic tab, P6e (2026‑12‑10)

- **Traffic type** (TCP/IP or BGP stateless) above the packet settings. BGP stateless shows the message mix (T16: announce / withdraw / KEEPALIVE / OPEN / NOTIFICATION %) and prefixes per UPDATE, and hides packet size, protocol mix, TCP flags and payload, which it does not use.
- Presets "BGP stateless smoke" (190 Mbit/s, 60 s, 10 prefixes per UPDATE) and "AC2 BGP stateless" (992 Mbit/s, 11 min, 100 prefixes per UPDATE: frames of about 470 B, so a packet rate close to IMIX's).
- The report title names the type. Labels `traffic.mode*`, `traffic.bgp_*`, `traffic.preset.bgp_smoke`, `traffic.preset.ac2_bgp`.

## 18. MRT import in the routers section, P6f (2026‑12‑11)

- **Import MRT…** next to "Emulated routers" opens a dialog: earlier imports in a list (with Delete), **Upload file…** (any RIB dump: plain, .gz or .bz2; the upload shows its progress) or a URL that the controller downloads itself (e.g. `https://data.ris.ripe.net/rrc00/latest-bview.gz`). The scan runs on the controller and shows its progress.
- When ready: the dump's format, collector, view, time and counts, then the peers by IPv4 prefix count with "full table" marks. **Peers (routers)** with **Pick the largest** checks the N biggest; any peer can be ticked by hand. **Max prefixes in total** (empty = the safety limit) and **per router** (≤ 200 000).
- **Preview** fills R01… and the prefixes each router gets, and a line with what was left out: duplicates, lab subnets or reserved ranges, shorter than /8, over the caps. **Use these routes** closes the dialog.
- The routers card then shows "Prefixes from MRT: name, N peers · X prefixes" with **Use generated prefixes**; Routers (total) and Prefixes per router are locked to the import (N and the mean). Re‑run restores the import. The routers table shows each router's source peer next to its prefix count.
- **Settings › Safety limits:** "Never import these networks from MRT" and "Allow MRT routes on hardware DUTs" (off by default).
- Labels `mrt.*`, `settings.mrt_*`.

## 19. Acceptance and full load, P7a (2026‑12‑11)

- **Benchmark tab:** card "Full‑load traffic beside the run" (rate in Mbit/s L1, frame size, sink; every other node sends, CMNODE01 at 0.7 weight and never the sink). Preset **Acceptance (AC1–AC6)** sets 60 × 10 000, the paced announce, 620 s steady and the full load at 992 Mbit/s IMIX. Re‑run restores the card.
- **Live:** the hero card adds "Full load: received Mbit/s · loss %".
- **Report:** "Acceptance criteria (AC1–AC6)" under the verdict, one row per criterion with the evidence; a key‑figures row for the full load (steady L2, best 10 minutes, loss).
- Labels `load.*`, `acc.*`, `scenario.preset.acceptance`.
