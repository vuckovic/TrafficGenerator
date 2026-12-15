// Traffic tab (P6c, doc 04 T1-T15, S2, M7): crafted TCP/UDP/ICMP traffic from the senders to a sink,
// started as a run of type "traffic" (POST /api/runs), with its own live view (rates, loss, per-node table).
import { t, num } from "./i18n.js";
import { get, post } from "./api.js";

const $ = (id) => document.getElementById(id);
const el = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") e.className = v; else if (k === "text") e.textContent = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v); else e.setAttribute(k, v === true ? "" : v);
  }
  kids.flat().forEach((k) => k !== null && k !== undefined && e.append(k));
  return e;
};
const SVGNS = "http://www.w3.org/2000/svg";
const svg = (tag, attrs = {}) => { const e = document.createElementNS(SVGNS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); return e; };

const ALL = ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05", "CMNODE06"];
const IMIX_L2 = (() => { const m = (7 * 64 + 4 * 594 + 1518) / 12; return m / (m + 20); })();   // 94.76 %
const ACTIVE = ["created", "preparing", "running", "finishing"];
// presets: the P6b acceptance runs (doc 11 §7) and a short smoke test
const PRESETS = {
  smoke: { label: "traffic.preset.smoke", v: { rate: 190, unit: "mbps", dur: 60, ramp: 5, size: "imix" } },
  ac2_imix: { label: "traffic.preset.ac2_imix", v: { rate: 992, unit: "mbps", dur: 660, ramp: 5, size: "imix" } },
  ac2_1518: { label: "traffic.preset.ac2_1518", v: { rate: 955, unit: "mbps", dur: 660, ramp: 5, size: "fixed", sizeArg: "1518" } },
  small_64: { label: "traffic.preset.small_64", v: { rate: 300, unit: "kpps", dur: 60, ramp: 5, size: "fixed", sizeArg: "64" } },
  // P6e: BGP stateless; 100 prefixes per UPDATE keeps the frames near 470 B (about IMIX's packet rate)
  bgp_smoke: { label: "traffic.preset.bgp_smoke", v: { rate: 190, unit: "mbps", dur: 60, ramp: 5, size: "imix", mode: "bgp", pu: 10 } },
  ac2_bgp: { label: "traffic.preset.ac2_bgp", v: { rate: 992, unit: "mbps", dur: 660, ramp: 5, size: "imix", mode: "bgp", pu: 100 } },
};

let C = null;            // context from app.js: S, loadRun, renderAll, addEvent
const FINAL = { id: null, rep: null, busy: false };   // report of the last finished traffic run (final figures)
let senders = new Set(ALL.slice(0, 5));
let lastDev;              // the shared DUT at the last render (undefined until the device list is loaded)

export function initTraffic(ctx) {
  C = ctx;
  const ps = $("trPreset");
  // the page's texts are applied before this runs, so the new options get their text here too
  ps.append(el("option", { value: "", "data-t": "traffic.preset.custom", text: t("traffic.preset.custom") }));
  Object.entries(PRESETS).forEach(([k, p]) => ps.append(el("option", { value: k, "data-t": p.label, text: t(p.label) })));
  ps.addEventListener("change", (e) => { if (PRESETS[e.target.value]) applyPreset(PRESETS[e.target.value].v); });
  ["trSize", "trShape", "trMode"].forEach((id) => $(id).addEventListener("change", () => { argFields(); renderForm(); }));
  $$("#trForm :is(input,select)").forEach((x) => x.addEventListener("input", () => { if (x.id !== "trPreset" && x.id !== "trName") $("trPreset").value = ""; renderForm(); }));
  // one shared DUT (Dule, 2026-12-15): the selector here is the Benchmark page's device; picking one fills the next hop
  $("trDevice").addEventListener("change", (e) => {
    C.pickDevice(e.target.value);
    const p = C.S.duts[e.target.value];
    if (p && p.peer_ip) $("trNextHop").value = p.peer_ip;
    C.renderAll();
  });
  $("trStart").addEventListener("click", startTraffic);
  $("trStop").addEventListener("click", stop);
  argFields();
}
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function applyPreset(v) {
  $("trRate").value = v.rate; $("trUnit").value = v.unit; $("trDur").value = v.dur; $("trRamp").value = v.ramp;
  $("trSize").value = v.size; $("trSizeArg").value = v.sizeArg || "";
  $("trMode").value = v.mode || "ip"; if (v.pu) $("trBgpPu").value = v.pu;
  argFields(); renderForm();
}

function argFields() {
  const sz = $("trSize").value, sh = $("trShape").value, bgp = $("trMode").value === "bgp";
  document.querySelectorAll("[data-view=traffic] .ipOnly").forEach((x) => { x.hidden = bgp; });
  document.querySelectorAll("[data-view=traffic] .bgpOnly").forEach((x) => { x.hidden = !bgp; });
  $("trSizeArg").hidden = sz === "imix";
  $("trSizeArg").placeholder = sz === "range" ? "64-1518" : "64";
  if (sz === "fixed" && !/^\d+$/.test($("trSizeArg").value)) $("trSizeArg").value = "64";
  if (sz === "range" && !/^\d+-\d+$/.test($("trSizeArg").value)) $("trSizeArg").value = "64-1518";
  $("trShapeArg").hidden = sh === "constant";
  $("trShapeArg").placeholder = sh === "onoff" ? "100/100" : "10%-100%/60";
  $("trShapeArg").title = t(sh === "onoff" ? "traffic.shape.onoff.tip" : "traffic.shape.ramp.tip");
  if (sh === "onoff" && !/^\d+\/\d+$/.test($("trShapeArg").value)) $("trShapeArg").value = "100/100";
  if (sh === "ramp" && !$("trShapeArg").value.includes("/")) $("trShapeArg").value = "10%-100%/60";
}

function nodeNames() { return C && C.S.cluster && C.S.cluster.length ? C.S.cluster.map((n) => n.node) : ALL; }

/** the form as the controller's Traffic model */
function spec() {
  const n = (id) => { const v = Number($(id).value.trim()); if ($(id).value.trim() === "" || !Number.isFinite(v)) throw new Error(t("common.invalid") + ": " + t($(id).closest(".field").querySelector("[data-t]").dataset.t)); return v; };
  const unit = $("trUnit").value, sz = $("trSize").value, sh = $("trShape").value;
  const size = sz === "imix" ? "imix" : $("trSizeArg").value.trim();
  const shape = sh === "constant" ? "constant" : `${sh}:${$("trShapeArg").value.trim()}`;
  const sink = $("trSink").value || null;
  return {
    senders: nodeNames().filter((x) => senders.has(x) && x !== sink), sink, next_hop: $("trNextHop").value.trim() || null,
    rate_mbps: unit === "mbps" ? n("trRate") : null, rate_kpps: unit === "kpps" ? n("trRate") : null, split: $("trSplit").value,
    duration_s: n("trDur"), ramp_up_s: n("trRamp"), shape, size, mix: [n("trTcp"), n("trUdp"), n("trIcmp")],
    src: $("trSrc").value.trim(), dst: $("trDst").value.trim(), flows: n("trFlows"), addr: $("trAddr").value,
    tcp_flags: $("trFlags").value, sport: $("trSport").value.trim(),
    dports: $("trDports").value.split(",").map((x) => Number(x.trim())).filter((x) => Number.isFinite(x) && x >= 0),
    dscp: n("trDscp"), ttl: n("trTtl"), payload: $("trPayload").value, marker: $("trMarker").checked,
    threads: n("trThreads"), sink_threads: n("trSinkThreads"),
    dut: dutLabel(), mode: $("trMode").value, bgp_mix: [n("trBgpA"), n("trBgpW"), n("trBgpK"), n("trBgpO"), n("trBgpN")], bgp_per_update: n("trBgpPu"),
  };
}

/** the form as the controller's Traffic model (the Advisor's base settings); throws on an invalid field */
export function trafficSpec() { return spec(); }
/** a traffic scenario into the form (the Advisor's "Apply") */
export function applyTraffic(sc) { loadTrafficScenario(sc); }

/** H3: a stored traffic scenario back into the form */
export function loadTrafficScenario(sc) {
  const s = sc.traffic || {};
  const set = (id, v) => { if (v !== undefined && v !== null) $(id).value = v; };
  senders = new Set(s.senders || []);
  set("trName", sc.name); set("trSink", s.sink || ""); set("trNextHop", s.next_hop || "");
  // the shared DUT follows the scenario's next hop when it is a device of the inventory
  const hit = s.next_hop && Object.entries(C.S.duts || {}).find(([, p]) => p.peer_ip === s.next_hop);
  if (hit && C.S.device !== hit[0]) C.pickDevice(hit[0]);
  $("trUnit").value = s.rate_kpps ? "kpps" : "mbps"; set("trRate", s.rate_kpps || s.rate_mbps); set("trSplit", s.split);
  set("trDur", s.duration_s); set("trRamp", s.ramp_up_s);
  const sh = (s.shape || "constant").split(":"); $("trShape").value = sh[0]; $("trShapeArg").value = sh[1] || "";
  if (s.size === "imix" || !s.size) $("trSize").value = "imix"; else { $("trSize").value = String(s.size).includes("-") ? "range" : "fixed"; $("trSizeArg").value = s.size; }
  if (s.mix) { set("trTcp", s.mix[0]); set("trUdp", s.mix[1]); set("trIcmp", s.mix[2]); }
  set("trSrc", s.src); set("trDst", s.dst); set("trFlows", s.flows); set("trAddr", s.addr); set("trFlags", s.tcp_flags);
  set("trSport", s.sport); if (s.dports) $("trDports").value = s.dports.join(","); set("trDscp", s.dscp); set("trTtl", s.ttl);
  $("trMode").value = s.mode || "ip"; set("trBgpPu", s.bgp_per_update);
  if (s.bgp_mix) ["trBgpA", "trBgpW", "trBgpK", "trBgpO", "trBgpN"].forEach((id, i) => set(id, s.bgp_mix[i]));
  set("trPayload", s.payload); $("trMarker").checked = s.marker !== false; set("trThreads", s.threads); set("trSinkThreads", s.sink_threads);
  $("trPreset").value = "";
  argFields(); renderForm();
}

export function renderForm() {
  if (!C) return;
  const names = nodeNames();
  // S2 sink: CMNODE01 runs the controller and is never the sink (spec §10.2)
  const sk = $("trSink"), cur = sk.options.length ? sk.value : "CMNODE06";
  sk.innerHTML = "";
  sk.append(el("option", { value: "", text: t("settings.sink.none") }));
  names.slice(1).forEach((n) => sk.append(el("option", { value: n, text: n })));
  sk.value = names.includes(cur) || cur === "" ? cur : "";
  const box = $("trSenders"); box.innerHTML = "";
  names.forEach((n) => {
    const isSink = n === sk.value;
    const cb = el("input", { type: "checkbox", style: "accent-color:#4F3FA8;width:16px;height:16px;margin:0", checked: senders.has(n) && !isSink, disabled: isSink || busy() });
    cb.addEventListener("change", () => { if (cb.checked) senders.add(n); else senders.delete(n); $("trPreset").value = ""; renderForm(); });
    box.append(el("label", { class: "mono", style: `display:flex;gap:6px;align-items:center;font-size:12px;${isSink ? "opacity:.5" : ""}` }, cb, n));
  });
  $("trNextHop").placeholder = sk.value ? t("traffic.next_hop.sink", { node: sk.value }) : "10.100.0.200";
  renderDutBox();
  // split line: per-node rate and the L2 it gives (IMIX: 94.8 % of L1)
  const w = $("trSplit").value === "weighted";
  const list = names.filter((n) => senders.has(n) && n !== sk.value);
  const rate = Number($("trRate").value) || 0, unit = $("trUnit").value;
  const ws = list.map((n) => (w && n === names[0] ? 0.7 : 1)), sum = ws.reduce((a, b) => a + b, 0) || 1;
  const parts = list.map((n, i) => `${n} ${num(rate * ws[i] / sum, unit === "mbps" ? 0 : 1)}`);
  let line = list.length ? t("traffic.split.line", { split: parts.join(" · "), unit: unit === "mbps" ? "Mbit/s L1" : "kpps" }) : t("traffic.no_senders");
  if (unit === "mbps" && $("trSize").value === "imix" && $("trMode").value !== "bgp") line += " · " + t("traffic.l2_estimate", { l2: num(rate * IMIX_L2, 0) });
  $("trSplitLine").textContent = line;
  // warnings: the AC2 rate notes, and settings a DUT punts to its CPU
  const warn = [];
  const ttl = Number($("trTtl").value);
  if (ttl <= 1) warn.push(t("traffic.warn.ttl"));
  if (unit === "mbps" && list.length && rate * Math.max(...ws) / sum > 980) warn.push(t("traffic.warn.cap"));
  if ($("trMode").value !== "bgp" && Number($("trIcmp").value) > 20) warn.push(t("traffic.warn.icmp"));
  if (!$("trMarker").checked) warn.push(t("traffic.warn.marker"));
  $("trWarn").textContent = warn.join(" ");
  const run = C.S.run;
  $("trStart").disabled = busy();
  $("trStop").disabled = !(run && isTraffic(run) && ACTIVE.includes(run.state));
  $$("#trForm :is(input,select)").forEach((x) => { if (!x.closest("#trSenders")) x.disabled = busy(); });
}

/** the device the traffic goes through: the shared DUT when the next hop is its address, else the next hop itself */
function dutLabel() {
  const hop = $("trNextHop").value.trim();
  if (!hop) return null;
  const p = C.S.duts[C.S.device];
  return p && p.peer_ip === hop ? p.label : hop;
}

/** the purpose card's DUT selector (the same choice as on the Benchmark page) and the line under it */
function renderDutBox() {
  const sel = $("trDevice"), duts = C.S.duts || {};
  // linked DUT: when the device changes (here or on the Benchmark page), a next hop that pointed at the old
  // device (or the empty form on the first load) follows the new one
  if (Object.keys(duts).length && lastDev !== C.S.device) {
    const old = lastDev === undefined ? null : duts[lastDev], nw = duts[C.S.device], hop = $("trNextHop").value.trim();
    if (nw && nw.peer_ip && (lastDev === undefined ? !hop : old && hop === old.peer_ip)) $("trNextHop").value = nw.peer_ip;
    lastDev = C.S.device;
  }
  sel.innerHTML = "";
  for (const [name, p] of Object.entries(duts)) sel.append(el("option", { value: name, text: `${p.label} · ${p.peer_ip}` }));
  sel.append(el("option", { value: "custom", text: t("purpose.traffic.custom") }));
  sel.value = duts[C.S.device] ? C.S.device : "custom";
  sel.disabled = busy();
  const hop = $("trNextHop").value.trim(), sink = $("trSink").value, p = duts[C.S.device];
  const line = $("trDutLine");
  line.className = "pv";
  if (!hop) { line.textContent = t("purpose.traffic.nodut", { sink: sink || "—" }); line.classList.add("warn"); return; }
  if (p && p.peer_ip !== hop) { line.textContent = t("purpose.traffic.mismatch", { hop, dut: p.label, ip: p.peer_ip }); line.classList.add("warn"); return; }
  const dut = p ? p.label : t("purpose.traffic.other", { hop });
  line.textContent = sink ? t("purpose.traffic.via", { dut, ip: hop, sink }) : t("purpose.traffic.via_nosink", { dut, ip: hop });
}

function busy() { const r = C && C.S.run; return !!(r && ACTIVE.includes(r.state)) || !!(C && C.schemeActive && C.schemeActive()); }
export function isTraffic(run) { return !!(run && run.scenario && run.scenario.run_type === "traffic"); }

export async function startTraffic() {
  $("trErr").textContent = "";
  let traffic;
  try { traffic = spec(); } catch (e) { $("trErr").textContent = e.message; return; }
  if (!traffic.senders.length) { $("trErr").textContent = t("traffic.no_senders"); return; }
  const b = $("trStart"); b.disabled = true; b.textContent = t("ui.starting");
  C.S.strip = { starting: true }; C.S.stripClosed = false;
  try {
    const r = await post("/api/runs", { scenario: { name: $("trName").value.trim() || "traffic", run_type: "traffic", traffic } });
    C.S.ticks = []; C.S.events = []; C.S.lastTick = null; C.S.strip = null;
    await C.loadRun(r.id);
    C.renderAll();
  } catch (e) {
    const msg = e.status === 409 ? t("ui.start.busy") : e.message;
    C.S.strip = { startError: msg }; $("trErr").textContent = msg;
  } finally {
    b.textContent = t("run.start"); if (C.S.strip && C.S.strip.starting) C.S.strip = null;
    C.renderAll();
  }
}

async function stop() {
  const r = C.S.run;
  if (!r) return;
  try { await post(`/api/runs/${r.id}/stop`); } catch (e) { $("trErr").textContent = e.message; }
}

// ------------------------------------------------------------------ M7 live view
export function renderTrafficLive() {
  if (!C) return;
  renderForm();
  const run = C.S.run, mine = isTraffic(run);
  const ticks = mine ? C.S.ticks.filter((x) => x.traffic) : [];
  const tk = ticks.length ? ticks[ticks.length - 1].traffic : null;
  const sc = mine ? run.scenario.traffic : null;
  $("trRunLine").textContent = mine ? `${run.id} · ${t({ created: "state.arming", preparing: "state.arming", running: "state.running", finishing: "state.analysing", done: "state.done", failed: "state.error", stopped: "ui.stopped" }[run.state] || "state.idle")}` : t("ui.no_run");
  const mb = (v) => (v === null || v === undefined ? "—" : num(v, v < 100 ? 1 : 0));
  // once the run has ended, the tiles and the table show the run's averages from its report, not the
  // last 1 s sample (that one is the sink's tail second, after the senders stopped)
  if (mine && !ACTIVE.includes(run.state) && run.summary && run.summary.gate) {
    if (FINAL.id !== run.id && !FINAL.busy) {
      FINAL.busy = true;
      get(`/api/runs/${run.id}/report`).then((r) => { FINAL.id = run.id; FINAL.rep = r; }).catch(() => { FINAL.id = run.id; FINAL.rep = null; })
        .finally(() => { FINAL.busy = false; renderTrafficLive(); });
    }
    if (FINAL.id === run.id && FINAL.rep) { renderFinal(FINAL.rep, ticks, sc, mb); renderDone(run, mb); return; }
  }
  $("trNodesNote").textContent = "";
  $("trKTx").textContent = tk ? mb(tk.tx.l2_mbps) : "—";
  $("trKTxSub").textContent = tk ? `${mb(tk.tx.l1_mbps)} L1 · ${num(tk.tx.pps / 1000, 1)} kpps` : "Mbit/s";
  $("trKRx").textContent = tk && tk.rx ? mb(tk.rx.l2_mbps) : "—";
  $("trKRxSub").textContent = tk && tk.rx ? `${mb(tk.rx.l1_mbps)} L1 · ${num(tk.rx.pps / 1000, 1)} kpps` : (sc && !sc.sink ? t("traffic.no_sink") : "Mbit/s");
  const loss = tk ? tk.loss_pct : null;
  $("trKLoss").textContent = loss === null || loss === undefined ? "—" : num(loss, loss < 1 ? 3 : 1) + " %";
  $("trKLoss").style.color = loss >= 0.1 ? "#B7791F" : "";
  $("trKLossSub").textContent = t("traffic.k.loss.sub");
  $("trKTime").textContent = tk && tk.t_s !== null && tk.t_s !== undefined ? `${Math.max(0, tk.t_s)} s` : "—";
  $("trKTimeSub").textContent = sc ? t("traffic.k.time.of", { s: num(sc.duration_s) }) : "";
  drawChart($("trChart"), ticks);
  const nb = $("trNodes"); nb.innerHTML = "";
  (tk ? tk.nodes : []).forEach((n) => nb.append(el("tr", {},
    el("td", { class: "td mono", text: n.node }), el("td", { class: "td", text: n.error ? n.error : t(n.role === "sink" ? "traffic.role.sink" : "traffic.role.send") }),
    el("td", { class: "td mono", text: mb(n.l2_mbps) }), el("td", { class: "td mono", text: num(n.kpps, 1) }),
    el("td", { class: "td mono", style: n.cpu_pct >= 70 ? "color:#B7791F" : "", text: n.cpu_pct === null || n.cpu_pct === undefined ? "—" : num(n.cpu_pct) + " %" }),
    el("td", { class: "td mono", text: n.cpu_core_max === undefined || n.cpu_core_max === null ? "—" : num(n.cpu_core_max) + " %" }))));
  renderDone(run, mb);
}

function renderFinal(rep, ticks, sc, mb) {
  const k = rep.totals, sk = rep.sink;
  const steadyTx = k.tx_l2_mbps_steady !== undefined && k.tx_l2_mbps_steady !== null;
  $("trKTx").textContent = mb(steadyTx ? k.tx_l2_mbps_steady : k.tx_l2_mbps);
  $("trKTxSub").textContent = steadyTx ? t("traffic.final.steady_avg", { avg: mb(k.tx_l2_mbps) }) : t("traffic.final.avg", { l1: mb(k.tx_l1_mbps) });
  $("trKRx").textContent = sk ? mb(k.rx_l2_mbps_steady) : "—";
  $("trKRxSub").textContent = sk ? t("traffic.final.steady", { kpps: num(rep.sink_kpps_steady, 1) }) : t("traffic.no_sink");
  const loss = k.loss_pct;
  $("trKLoss").textContent = loss === null || loss === undefined ? "—" : num(loss, loss < 1 ? 4 : 1) + " %";
  $("trKLoss").style.color = loss >= 0.1 ? "#B7791F" : "";
  $("trKLossSub").textContent = sk ? t("traffic.final.lost", { n: num(k.lost), m: num(k.sent) }) : "";
  const last = ticks.length ? ticks[ticks.length - 1].traffic.t_s : null;
  $("trKTime").textContent = last !== null && last !== undefined ? `${Math.max(0, last)} s` : "—";
  $("trKTimeSub").textContent = sc ? t("traffic.k.time.of", { s: num(sc.duration_s) }) : "";
  drawChart($("trChart"), ticks);
  const nb = $("trNodes"); nb.innerHTML = "";
  const p = (v) => (v === null || v === undefined ? "—" : num(v) + " %");
  (rep.per_node || []).forEach((n) => nb.append(el("tr", {}, el("td", { class: "td mono", text: n.node }),
    el("td", { class: "td", text: n.error || t("traffic.role.send") }), el("td", { class: "td mono", text: mb(n.l2_mbps_steady ?? n.l2_mbps) }),
    el("td", { class: "td mono", text: num(n.kpps_steady ?? n.kpps, 1) }),
    el("td", { class: "td mono", text: p(n.cpu_p95) }), el("td", { class: "td mono", text: p(n.cpu_core_max_p95) }))));
  if (sk) nb.append(el("tr", {}, el("td", { class: "td mono", text: rep.sink_node }), el("td", { class: "td", text: t("traffic.role.sink") }),
    el("td", { class: "td mono", text: mb(k.rx_l2_mbps_steady) }), el("td", { class: "td mono", text: num(rep.sink_kpps_steady, 1) }),
    el("td", { class: "td mono", text: p(sk.cpu_p95) }), el("td", { class: "td mono", text: p(sk.cpu_core_max_p95) })));
  $("trNodesNote").textContent = t("traffic.final.note");
}

function renderDone(run, mb) {
  const d = $("trDone"); d.innerHTML = "";
  if (run && isTraffic(run) && !ACTIVE.includes(run.state)) {
    const s = run.summary || {};
    if (s.gate) {
      d.append(t("traffic.done", { tx: mb(s.tx_l2_mbps), rx: mb(s.rx_l2_mbps), loss: s.loss_pct === null || s.loss_pct === undefined ? "—" : num(s.loss_pct, 4) }), " ");
      s.gate.forEach((g) => d.append(el("span", { style: `font-weight:600;color:${g.passed === null ? "#6E6E87" : g.passed ? "#1F8A5B" : "#E0393E"}`, text: `${g.name} ${t("verdict." + (g.passed === null ? "info" : g.passed ? "pass" : "fail"))}` }), " · "));
      d.append(el("a", { href: `#reports/${run.id}`, text: t("history.open") }));
    } else if (run.error) d.append(el("span", { class: "bad", text: run.error }));
  }
}

function drawChart(g, ticks) {
  g.innerHTML = "";
  const W = 600, H = 180, L = 44, B = 22, T = 8;
  const pts = ticks.map((x) => [x.traffic.t_s, x.traffic.tx.l2_mbps, x.traffic.rx ? x.traffic.rx.l2_mbps : null]).filter((p) => p[0] !== null && p[0] !== undefined);
  const xmax = Math.max(10, ...pts.map((p) => p[0])), ymax = Math.max(10, ...pts.map((p) => Math.max(p[1] || 0, p[2] || 0))) * 1.1;
  const X = (v) => L + (W - L - 8) * Math.max(0, v) / xmax, Y = (v) => T + (H - T - B) * (1 - v / ymax);
  for (let i = 0; i <= 4; i++) {
    const v = ymax * i / 4;
    g.append(svg("line", { x1: L, x2: W - 8, y1: Y(v), y2: Y(v), stroke: "#ECEAF5" }));
    const tx = svg("text", { x: L - 6, y: Y(v) + 4, "text-anchor": "end", "font-size": 10, fill: "#6E6E87" }); tx.textContent = num(v, 0); g.append(tx);
  }
  const xl = svg("text", { x: W - 8, y: H - 6, "text-anchor": "end", "font-size": 10, fill: "#6E6E87" }); xl.textContent = `${num(xmax)} s`; g.append(xl);
  const yl = svg("text", { x: L + 6, y: T + 14, "font-size": 10, fill: "#6E6E87" }); yl.textContent = "Mbit/s L2"; g.append(yl);
  const line = (k, color) => {
    const p = pts.filter((q) => q[k] !== null).map((q) => `${X(q[0]).toFixed(1)},${Y(q[k]).toFixed(1)}`).join(" ");
    if (p) g.append(svg("polyline", { points: p, fill: "none", stroke: color, "stroke-width": 2 }));
  };
  line(1, "#4F3FA8"); line(2, "#21B8CC");
}

// ------------------------------------------------------------------ report (X1 for traffic runs)
export function trafficChartInto(box, series) {
  const g = svg("svg", { viewBox: "0 0 600 180", style: "width:100%;max-width:760px;height:auto", role: "img" });
  box.append(g);
  const rx = series.rx_l2_mbps || [];
  drawChart(g, (series.t || []).map((ts, i) => ({ traffic: { t_s: ts, tx: { l2_mbps: series.tx_l2_mbps[i] },
    rx: rx[i] === null || rx[i] === undefined ? null : { l2_mbps: rx[i] } } })));
  return g;
}
