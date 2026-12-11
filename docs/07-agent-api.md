# 07 — Agent service API (P3a)

The agent runs as a permanent service on every node, `tgen-agent serve`. The controller on CMNODE01 drives it over the **management network**. The one-shot CLI mode (`tgen-agent --plan … --out …`, used by `tgen_p2.py`) stays available.

```
tgen-agent serve --listen 192.168.100.12:7700 --token-file /etc/tgen/agent.token [--iface eth0]
```

**Conventions:**
- Every request carries `Authorization: Bearer <token>` (the shared token); without it the agent answers `401`.
- Bodies are JSON.
- Times are **absolute, in ms since the Unix epoch**. Node clocks agree within 1 ms (chrony), so "at" means the same moment on every node.
- One run at a time.

## Run states

`idle` → `loaded` (plan accepted, router addresses configured) → `running` (first phase started) → `finished` (ended, stopped, or controller lost) → `idle` (after `DELETE /v1/run`).

## Endpoints

| Method and path | Purpose | Answer |
|---|---|---|
| `GET /v1/status` | health, version, node, state, run id, clock; node facts (0.4.2) | `200 {version, node, state, run_id, now_ms, routers, sessions: {Established: n, …}, cores, host: {cpu_pct, mem_total_mb, mem_avail_mb, load1, uptime_s, temp_c, link: {iface, speed_mbps, duplex, state, eee}}}` |
| `POST /v1/restart` (0.4.2) | restart the agent (Nodes & settings, S1): it exits with code 75 and systemd (`Restart=on-failure`) starts it again; any loaded run is deleted and its addresses removed | `202` · `409` a run is loaded or running |
| `PUT /v1/run` | load a plan (same JSON as `plan-<node>.json` today, plus `iface` and `seed`); adds the routers' /32 addresses on `iface` | `200 {routers}` · `409` a run is loaded · `400 {error}` invalid plan |
| `POST /v1/run/phase` | schedule a phase at an absolute time (see below); may be called many times | `202 {id}` · `409` not loaded/finished |
| `GET /v1/run/stats` | live counters, plus the latency samples recorded since the previous call | `200 {seq, t_ms, totals, by_state, per_router[], samples{…}}` |
| `POST /v1/run/stop` | stop now: Cease to the DUT, close all sessions | `200` |
| `GET /v1/run/result` | full result (same shape as `result.json` today, plus churn and flap data) | `200` · `409` not finished |
| `DELETE /v1/run` | stop if needed, remove the router addresses, free memory | `200` |

**Watchdog:** while a run is `running`, every authenticated request counts as a heartbeat. If none arrives for **5 s** (`controller_timeout_s` in the plan), the agent stops the run by itself (spec §10, item 4). The controller polls `stats` every second anyway.

## Traffic (agent 0.6.0, P6c)

One sender or sink job per agent, separate from the BGP run (both can be loaded at once). Doc 11 §8.

**Agent 0.9.0 (P7a):** `GET /v1/clock` → `{now_us, node, chrony}`; `chrony` is `chronyc -c tracking` as `{ref, stratum, system_offset_s, last_offset_s, rms_offset_s, root_delay_s, root_dispersion_s, leap}` or null; `?chrony=0` skips it (for the timed samples). The HTTP server sets TCP_NODELAY (replies no longer wait ~40 ms).

**Agent 0.8.0 (P6e, BGP stateless):** `send.mode: "bgp"` with `send.bgp: {mix: [announce, withdraw, keepalive, open, notification] % (default 70/20/8/1/1), per_update (1–300, default 10), pool (NLRI /24s, default 10.0.0.0/8)}`. Every flow is a pseudo‑session to port 179 with its own ISN; every frame carries one whole BGP message (encoded by `bgp.cpp`, 64 pre‑encoded variants per type) and the sequence number advances by its length, so tshark decodes the stream. The marker moves into a TCP timestamp option (data offset 8): TSval = tx_us, TSecr = per‑flow frame counter, window = flow + 1, urgent pointer = group; the sink recognises both layouts. `size`, `mix`, `dports`, `tcp_flags` and `payload` do not apply; at most 65 535 flows per node.

**Agent 0.7.0 (P6d):** an agent holds one job **per role**, so a node can send and receive at once (router role through a DUT, doc 11 §9). Every call except `PUT` takes `?role=send|sink`; without it, `start`, `stop` and `DELETE` act on every loaded job, and `stats` and `result` answer the only job or `{"send": {…}, "sink": {…}}` when both are loaded. `PUT` answers `409` only when a job of the same role is loaded, and its answer adds `destinations`. `send.dst_group` (one group 0–65535 per `dst` prefix) tags each destination with its receiving router; with it, `dst` may hold up to 65 535 prefixes instead of 64. `GET /v1/status` → `traffic: {state, role ("send", "sink" or "both"), run_id, jobs: {role: {state, run_id}}}`.

| Method and path | Purpose | Answer |
|---|---|---|
| `PUT /v1/traffic` | load a job: `{run_id, role: "send"\|"sink", iface?, duration_s, controller_timeout_s, node?, send: {…} \| sink: {…}}`. A sender resolves `next_hop` through ARP (or takes `dst_mac`), checks the rate against link − `reserve_mbps` and opens its TX ring | `200 {state, role, node, dst_mac, threads}` · `409` a job is loaded · `400` invalid or unsafe spec · `500` ring or ARP failure |
| `POST /v1/traffic/start` | `{at_ms}`: senders start at that wall-clock time; a sink starts listening at once and counts its series from `at_ms` | `202` |
| `GET /v1/traffic/stats` | the last 1 s sample: `{state, role, t, l2_mbps, l1_mbps, pps, cpu, cpu_core_max, frames, l2_bytes, ring_full?}` | `200` |
| `POST /v1/traffic/stop` | stop now (a sender also ends by itself after `duration_s`; a sink after `duration_s` + 60 s) | `200` |
| `GET /v1/traffic/result` | the same JSON as `traffic send|sink --json`, plus `role, run_id, at_ms, cpu_p95, cpu_core_max_p95, cpu_per_core_p95, series`; a sink adds `rx_path` | `200` · `409` not finished |
| `DELETE /v1/traffic` | stop and free the rings | `200` |

`send` takes the CLI's options as JSON: `rate_l1_bps` or `rate_pps`, `next_hop` or `dst_mac`, `size` (`"imix"`, `64`, `"64-1518"`), `mix` [TCP, UDP, ICMP], `src`, `dst` (string or list), `flows`, `addr`, `tcp_flags`, `sport` ("LO-HI"), `dports`, `dscp`, `ttl`, `payload`, `marker`, `seed`, `ramp_up_s`, `shape`, `threads` or `cores`, `reserve_mbps`. `sink`: `dst` (or `"any"`), `threads`, `cores`, `bin_ms`. The lab subnets are refused as in the CLI (spec §10.1). The watchdog also stops a running traffic job after `controller_timeout_s` without contact. `GET /v1/status` gains `traffic: {state, role, run_id}`.

## Phases (`POST /v1/run/phase`)

```json
{"type": "churn", "at_ms": 1792530000000, "params": {"rate": 50, "mix": {"announce": 40, "withdraw": 40, "attr": 20}}}
```

Each phase starts at `at_ms` on every router of the node. A new announce, churn or withdraw phase replaces the running one. Steps (for example churn 100 → 2 000 /s in steps) are separate phase calls from the controller, each with its own `at_ms`.

| Type | Params | What every router does |
|---|---|---|
| `establish` | `per_s` (stagger, 0 = all at once) | opens its BGP session; retries 1 s, 2 s, then every `connect_retry_s` |
| `announce` | `rate` (prefixes/s, 0 = max) | sends its whole prefix set (initial load) |
| `steady` | — | nothing new; sessions and keepalives only (a marker for the timeline) |
| `churn` | `rate` (operations/s per router), `mix` {announce, withdraw, attr} % | random operations on its own prefixes: **withdraw** an announced prefix, **announce** a withdrawn one, or re‑announce one with a changed **attribute**. Operations in the same 10 ms tick and of the same kind share an UPDATE, up to `per_update` |
| `flap` | `routers` [names], `kind`: `reset` · `silent` · `withdraw_all`, `down_s` | only the named routers:<br>• **reset** sends NOTIFICATION Cease (6/4), closes, reconnects after `down_s` and re‑announces;<br>• **silent** sends nothing at all (no keepalives, UPDATEs or churn, since any message resets the hold timer), so the DUT's hold timer expires;<br>• **withdraw_all** withdraws everything and re‑announces after `down_s`.<br>Resets in a flap are counted as **planned**, not unexpected |
| `withdraw` | `rate` (0 = max) | withdraws all its announced prefixes |
| `teardown` | `rate`, `close` (bool, default false) | withdraws everything. Closing is normally left to `end`, scheduled a grace period later, so every router first receives everyone's withdrawals. `close: true` closes right after its own withdrawals |
| `end` | — | stops: Cease, close, state `finished` |

**Generation tag (churn latency):** each churn announcement carries one large community `(router ASN, 0x7467, generation)`, numbered per UPDATE. Receivers record (prefix, generation, arrival), so latency is joined per announcement, not only per prefix.
- The initial load carries no tag, so P2 behaviour is unchanged.
- One tag per UPDATE, not per prefix, so the DUT can still pack the prefixes of one UPDATE together.

## Live statistics (`GET /v1/run/stats`)

```json
{"seq": 1842, "t_ms": 1792530001000,
 "by_state": {"Established": 10}, "node_cpu_pct": 23.4, "node_temp_c": 58.4, "agent_cpu_s": 41.2,
 "totals": {"prefixes_sent": 100000, "prefixes_withdrawn": 0, "updates_sent": 1000, "nlri_rx": 590000,
            "withdrawn_rx": 0, "routes_held": 590000, "converged": 10, "resets": 0, "planned_resets": 0,
            "looped_rx": 0, "bytes_sent": 2400000, "bytes_rx": 9100000, "send_lag_p99_ms": 0.4},
 "per_router": [{"name": "R01", "state": "Established", "held": 59000, "sent": 10000, "rx": 59000, "resets": 0}],
 "samples": {"tx": [[key, gen, kind, t_ns]], "rx": [[key, gen, kind, t_ns]]}}
```

- Counters are cumulative; the controller derives rates from the difference between polls.
- `node_cpu_pct` is the whole node's CPU busy % since the previous `stats` call, from `/proc/stat` (`null` on the first call); `agent_cpu_s` is the agent's own CPU time (user + system); `node_temp_c` is the SoC temperature from `/sys/class/thermal/thermal_zone0` (`null` where there is none, agent 0.4.1). Agent 0.4.0; they feed F12 / AC3 and the live node view.
- `bytes_sent` / `bytes_rx` are BGP bytes (TCP payload) to and from the DUT (agent 0.3.1). The controller turns `bytes_rx` into the DUT's output in Mb/s and compares it with the DUT port's speed (`link_mbps` in the DUT inventory), so a full 100 Mb/s port is not mistaken for a slow DUT. The result also has `bytes_rx_at_converged` per router.
- `samples` are the latency samples recorded since the previous `stats` call (each call hands them over once), for prefixes with `hash % live_sample_mod == 0`. `kind`: 1 announce, 2 withdraw, 3 attribute change; `gen` 0 = initial load. The default is `live_sample_mod` = 1 000, about 0.1 % of prefixes, a few kB/s per node.
- The full sample set (`sample_mod`, default 100) is in the final result.

## Security
- The API listens on the management address only, never on the traffic network.
- The shared token lives in `/etc/tgen/agent.token`, mode 0600, created by the installer.
- The service user has only `CAP_NET_ADMIN`, needed to add and remove the routers' /32 addresses.

## Tests
- `tests/agent/test_serve.py` (root, BIRD): six agents on one box against BIRD on loopback. It drives establish → initial load → steady → churn (40 ops/s, mix 40/40/20) → flap (reset, silent, withdraw_all on three routers) → teardown → end, and checks:
  - live stats and latency join;
  - churn latency per (prefix, generation);
  - planned versus unexpected resets;
  - address cleanup, the watchdog, and token / plan validation.
- Unit tests: plan without `timing`, interface‑name validation, phase parsing (`agent/tests/test_plan.cpp`).
- The CLI mode used by `tools/tgen_p2.py` is unchanged; the simulation regression passes.

## Implementation notes
- `Run` (`agent/src/run.cpp`) owns a node's plan, io threads and routers. Phases, stats, results and stop are posted to each router's thread; nothing is shared between threads.
- The final NOTIFICATION is written non‑blocking, so an overloaded DUT that has stopped reading cannot block a router thread.
- HTTP: cpp‑httplib 0.18.3, single header vendored in `agent/third_party/httplib/` (MIT). The agent binary stays self‑contained (only libc).
- Reconnect after a failure: 1 s, 2 s, then every `connect_retry_s`. Before, it was a flat 5 s, which likely explains the 11 s session setup p90 in the cluster P2 run, where BIRD refused the first attempts.
