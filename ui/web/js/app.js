// TrafficGenerator web interface: shell, login, Benchmark tab, live view (P3c-1); Test scheme tab in scheme.js (P3c-2). docs/09.
import { loadTexts, t, num, apply, setLang, lang, languages, onChange } from "./i18n.js";
import { api, get, post, onUnauthorized, ApiError } from "./api.js";
import { LatencyChart } from "./chart.js";
import { initScheme, loadScheme, onSchemeMessage, renderScheme, schemeActive, schemeDoc, stopScheme } from "./scheme.js";
import { initHistory, loadHistory, renderHistory } from "./history.js";
import { initReport, openReport, renderReport, renderCompareIfOpen } from "./report.js";
import { initDutLogs, openDutLogs, renderDutLogs } from "./dutlogs.js";
import { initSettings, loadSettings, renderNodes as renderNodeTable } from "./settings.js";
import { initTraffic, renderTrafficLive, isTraffic, loadTrafficScenario, startTraffic } from "./traffic.js";
import { initMrt, mrtSource, setMrtSource, meanPerRouter } from "./mrt.js";
import { initAdvisor, loadAdvisor, onAdvisorMessage, renderAdvisor, advisorActive, advisorDoc, stopAdvisor } from "./advisor.js";

const $ = (id) => document.getElementById(id);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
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

const ROLES = ["route_server", "route_reflector", "router"];
const DEFAULT_USER = { mikrotik: "admin", cisco: "admin", "bird-ssh": "root", frr: "root" };   // tools/tgen/dut ADAPTERS
const PLATFORMS = [["mikrotik", "dut.platform.mikrotik"], ["cisco", "dut.platform.cisco"], ["bird-ssh", "dut.platform.bird"], ["frr", "dut.platform.frr"]];
const PRESET_KEY = { acceptance: "acceptance", quick_check: "quick", initial_convergence: "initial", throughput_knee: "knee", resilience: "resilience", full_ixp_day: "ixp_day" };
const PHASE_TYPES = ["establish", "announce", "steady", "churn", "flap", "withdraw", "teardown"];
const FLAP_KINDS = [["reset", "scenario.flap_type.reset"], ["silent", "scenario.flap_type.silent"], ["withdraw_all", "scenario.flap_type.mass_withdraw"]];
const RUN_ACTIVE = ["created", "preparing", "running", "finishing"];

const S = {
  duts: {}, presets: {}, cluster: [], device: "custom", role: "route_server", platform: "cisco",
  phases: [], sel: 0, preset: "quick_check",
  run: null, ticks: [], routers: [], routerState: {}, showAllRouters: false, events: [],
  lastTick: null, dutResult: null, portSpark: [], ws: null, wsRetry: 0,
};

// ------------------------------------------------------------------ boot
async function boot() {
  await loadTexts();
  langMenus();
  apply();
  onChange(() => { renderAll(); });
  onUnauthorized(() => showLogin());
  $("loginForm").addEventListener("submit", login);
  try { await get("/api/me"); await startApp(); } catch (e) { showLogin(); }
}

function showLogin() {
  if (S.ws) { S.ws.onclose = null; S.ws.close(); S.ws = null; }
  $("app").hidden = true; $("login").hidden = false;
  $("loginSub").textContent = t("ui.login.sub", { host: location.host });
  $("pw").focus();
}

async function login(ev) {
  ev.preventDefault();
  const err = $("loginErr"); err.hidden = true;
  try {
    await post("/api/login", { password: $("pw").value });
    $("pw").value = "";
    await startApp();
  } catch (e) {
    err.hidden = false;
    if (e.status === 429) { const m = /(\d+) min/.exec(e.message); err.textContent = t("ui.login.blocked", { min: m ? m[1] : "15" }); }
    else err.textContent = t("ui.login.wrong");
  }
}

let started = false;
async function startApp() {
  $("login").hidden = true; $("app").hidden = false;
  if (!started) { started = true; wire(); }
  const [duts, presets, health] = await Promise.all([get("/api/duts"), get("/api/presets"), get("/api/health")]);
  S.duts = duts; S.presets = presets;
  const first = Object.keys(duts)[0];
  if (!S.phases.length) { pickPreset("quick_check"); pickDevice(first || "custom"); }
  $("hostLine").textContent = location.host;
  await refreshCluster();
  if (health.run) await loadRun(health.run.id); else { const runs = await get("/api/runs?limit=1"); if (runs[0]) await loadRun(runs[0].id); }
  await loadScheme(duts, health);
  await loadAdvisor(health);
  connectWs();
  route();
  renderAll();
}

// ------------------------------------------------------------------ header
function langMenus() {
  $$(".langsel").forEach((box) => {
    box.innerHTML = "";
    const cur = languages().find((l) => l.tag === lang()) || languages()[0] || { flag: "gb" };
    const btn = el("button", { type: "button", class: "hbtn", "aria-haspopup": "menu", "aria-expanded": "false", title: t("lang.select.tip"), "aria-label": t("lang.select") + ": " + (cur.name || "") },
      el("img", { class: "flag", src: `/i18n/flags/${cur.flag}.svg`, alt: "" }),
      el("svg", {}));
    btn.lastChild.outerHTML = '<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 3.5 L5 6.5 L8 3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    if (box.closest("#login")) { btn.style.color = "#262640"; btn.style.borderColor = "#DCDCE8"; }
    const menu = el("div", { class: "menu", role: "menu", hidden: true });
    languages().forEach((l) => menu.append(el("button", { type: "button", role: "menuitemradio", "aria-checked": String(l.tag === lang()), lang: l.html,
      onclick: () => { setLang(l.tag); langMenus(); } }, el("img", { class: "flag", src: `/i18n/flags/${l.flag}.svg`, alt: "", style: "box-shadow:0 0 0 1px #E6E6F0" }), el("span", { text: l.name }))));
    btn.addEventListener("click", () => { menu.hidden = !menu.hidden; btn.setAttribute("aria-expanded", String(!menu.hidden)); });
    document.addEventListener("click", (e) => { if (!box.contains(e.target)) { menu.hidden = true; btn.setAttribute("aria-expanded", "false"); } });
    box.append(btn, menu);
  });
}

function route() {
  const [tab, arg] = (location.hash || "#benchmark").slice(1).split("/");
  $$("[data-view]").forEach((m) => { m.hidden = m.dataset.view !== tab; });
  $$("#tabs a").forEach((a) => { if (a.dataset.tab === tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
  const cur = document.querySelector(`#tabs a[data-tab="${tab}"] [data-t]`);   // v1.4 look: page title in the top bar
  if (cur) { $("pageTitle").dataset.t = cur.dataset.t; $("pageTitle").textContent = t(cur.dataset.t); }
  if (tab === "settings") loadSettings();
  if (tab === "history") loadHistory();
  if (tab === "reports") openReport(arg || null);
  if (tab === "logs") openDutLogs(arg || null);
  if (tab === "traffic") renderTrafficLive();
}

function stateWord(st) {
  return t({ created: "state.arming", preparing: "state.arming", running: "state.running", finishing: "state.analysing",
    done: "state.done", failed: "state.error", stopped: "ui.stopped" }[st] || "state.idle");
}
function fmtElapsed(ms) { const s = Math.max(0, Math.floor(ms / 1000)); return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; }
function renderStrip() {
  const box = $("runStrip"), r = S.run, st = S.strip || {};
  box.className = "runstrip";
  let text = null, spin = false, segs = [], time = "", links = [], closable = false;
  if (st.starting) { text = t("ui.strip.starting"); spin = true; }
  else if (st.startError) { text = t("ui.strip.start_failed", { error: st.startError }); box.classList.add("err"); closable = true; }
  else if (schemeDoc() && !schemeActive() && S.stripScheme === schemeDoc().id && !S.stripClosed) {
    const d = schemeDoc();
    if (d.state === "done") { text = t("ui.strip.scheme_done"); box.classList.add("done"); }
    else if (d.state === "stopped") { text = t("ui.strip.scheme_stopped"); box.classList.add("stopped"); }
    else { text = t("ui.strip.scheme_failed", { error: d.error || "" }); box.classList.add("err"); }
    closable = true; links = [[t("ui.strip.scheme_link"), "#scheme"]];
  }
  else if (r && !S.stripClosed && (RUN_ACTIVE.includes(r.state) || S.stripRun === r.id)) {
    const n = (S.runPhases || []).length, cur = S.lastTick && S.lastTick.phase ? S.lastTick.phase.idx : -1;
    const since = r.started_ms || r.created_ms;
    time = since ? t("ui.strip.elapsed", { t: fmtElapsed((r.ended_ms || Date.now()) - since) }) : "";
    if (r.state === "created" || r.state === "preparing") { text = t("ui.strip.preparing"); spin = true; }
    else if (r.state === "running") {
      const p = (S.runPhases || [])[Math.max(0, cur)];
      text = t("ui.strip.running", { n: Math.max(1, cur + 1), m: n, phase: p ? phaseName(p) : "" }); spin = true;
      segs = (S.runPhases || []).map((x, i) => (i < cur ? "done" : i === cur ? "cur" : ""));
    } else if (r.state === "finishing") { text = t("ui.strip.finishing"); spin = true; segs = (S.runPhases || []).map(() => "done"); }
    else if (r.state === "done") {
      text = t("ui.strip.done"); box.classList.add("done"); closable = true; segs = (S.runPhases || []).map(() => "done");
      links = [[t("history.open"), `#reports/${r.id}`], [t("ui.summary"), `/api/runs/${r.id}/files/summary.txt`], [t("ui.report_json"), `/api/runs/${r.id}/report`]];
    } else if (r.state === "failed") { text = t("ui.strip.failed", { error: r.error || "" }); box.classList.add("err"); closable = true; }
    else if (r.state === "stopped") { text = t("ui.strip.stopped"); box.classList.add("stopped"); closable = true; }
    if (RUN_ACTIVE.includes(r.state)) S.stripRun = r.id;
    const liveTab = isTraffic(r) ? "#traffic" : "#benchmark";
    if ((location.hash || "#benchmark") !== liveTab && RUN_ACTIVE.includes(r.state)) links.push([t("ui.strip.live"), liveTab]);
  }
  if (schemeActive()) {
    const d = schemeDoc(), c = d.current;
    S.stripScheme = d.id; S.stripClosed = false;
    const head = t("ui.strip.scheme", { id: d.id, dev: c ? d.results[c.device].label : "…", step: c ? t(`scheme.progress.col.${c.col}`) : "…" });
    text = text ? head + " — " + text : head; spin = true;
    if (location.hash !== "#scheme") links.push([t("ui.strip.scheme_link"), "#scheme"]);
  }
  if (advisorActive()) {
    const d = advisorDoc(), c = d.current;
    const head = t("ui.strip.advisor", { id: d.id, i: c ? c.profile + 1 : 1, n: d.profiles.length });
    text = text ? head + " — " + text : head; spin = true;
    if (location.hash !== "#traffic") links.push([t("ui.strip.advisor_link"), "#traffic"]);
  }
  box.hidden = text === null;
  document.title = (st.starting || schemeActive() || advisorActive() || (r && RUN_ACTIVE.includes(r.state)) ? "● " : "") + "TrafficGenerator";
  if (text === null) return;
  $("stripText").textContent = text; $("stripTime").textContent = time;
  $("stripSpin").hidden = !spin; $("stripClose").hidden = !closable;
  const sl = $("stripLinks"); sl.innerHTML = "";
  links.forEach(([l, h], i) => { if (i) sl.append(" · "); sl.append(el("a", { href: h, target: h.startsWith("#") ? null : "_blank", text: l })); });
  const sg = $("stripSegs"); sg.innerHTML = ""; sg.hidden = !segs.length;
  segs.forEach((c) => sg.append(el("span", { class: c })));
}

// fallback when the live connection is down: the strip and badge still follow the run
async function pollRun() {
  if (!S.run || !RUN_ACTIVE.includes(S.run.state) || (S.ws && S.ws.readyState === 1 && S.lastTickAt && Date.now() - S.lastTickAt < 4000)) return;
  try {
    const r = await get(`/api/runs/${S.run.id}`);
    const was = S.run.state; Object.assign(S.run, r);
    S.phaseAt = Object.fromEntries((r.phases || []).map((p) => [p.idx, p]));
    const running = (r.phases || []).filter((p) => !p.end_ms).map((p) => p.idx);
    const idx = running.length ? Math.min(...running) : (r.phases || []).length - 1;
    if (!S.lastTick || !S.lastTickAt || Date.now() - S.lastTickAt > 4000) S.lastTick = Object.assign({}, S.lastTick || {}, { phase: { idx, type: (S.runPhases[idx] || {}).type } });
    if (was !== r.state) { r.events && (S.events = r.events.slice(-200)); renderAll(); } else { renderBadge(); renderEvents(); }
  } catch (e) { /* login page or network */ }
}

function runActive() { return S.run && RUN_ACTIVE.includes(S.run.state); }

function renderBadge() {
  const r = S.run, b = $("badge"), dot = $("badgeDot"), txt = $("badgeText");
  b.className = "badge"; dot.style.background = "#A3A3B8";
  let s = t("state.idle");
  if (r) {
    const st = r.state;
    const el_s = r.started_ms ? Math.max(0, ((r.ended_ms || Date.now()) - r.started_ms) / 1000) : 0;
    const clock = `${Math.floor(el_s / 60)}:${String(Math.floor(el_s % 60)).padStart(2, "0")}`;
    if (st === "preparing" || st === "created") { s = t("state.arming"); b.classList.add("run"); dot.style.background = "#49D3E4"; }
    else if (st === "running") {
      const ph = S.lastTick && S.lastTick.phase;
      const n = S.runPhases ? S.runPhases.length : 0;
      s = t("state.running") + (ph && ph.type ? " · " + t("run.phase_of", { phase: phaseName({ type: ph.type, step: ph.type === "churn" && S.runPhases && S.runPhases[ph.idx] && S.runPhases[ph.idx].step }), n: ph.idx + 1, m: n }) : "") + " · " + clock;
      b.classList.add("run"); dot.style.background = "#49D3E4";
    } else if (st === "finishing") { s = t("state.analysing"); b.classList.add("run"); dot.style.background = "#49D3E4"; }
    else if (st === "done") { s = t("state.done") + " · " + clock; b.classList.add("done"); dot.style.background = "#4CC38A"; }
    else if (st === "failed") { s = t("state.error"); b.classList.add("err"); dot.style.background = "#F97066"; }
    else if (st === "stopped") { s = t("ui.stopped") + " · " + clock; }
  }
  txt.textContent = s;
  renderStrip();
  $("startBtn").disabled = runActive() || schemeActive() || advisorActive() || !!(S.strip && S.strip.starting);
  $("stopBtn").disabled = !runActive() && !schemeActive() && !advisorActive();
  $$("[data-view=benchmark] section:first-child :is(input,select,button)").forEach((x) => {
    if (x.closest("#previewBox") || x.dataset.dut === "preview" || x.dataset.dut === "status" || x.dataset.dut === "test") return;
    x.disabled = runActive() || x.dataset.forceDisabled === "1";
  });
}

// ------------------------------------------------------------------ device under test
function dutProfile() { return S.device !== "custom" ? S.duts[S.device] : null; }
function platformOf() { return S.platform; }

function pickDevice(name) {
  S.device = name;
  const p = dutProfile();
  if (p) {
    S.platform = p.adapter; S.role = p.role || (p.adapter === "mikrotik" ? "router" : "route_server");
    $("dutIp").value = p.peer_ip || ""; $("dutAsn").value = p.asn || 64500; $("sshHost").value = p.ssh_host || p.peer_ip || "";
    $("sshPort").value = p.ssh_port || 22; $("sshUser").value = p.user || ""; $("maxRoutes").value = p.max_routes || "";
    $("guard").value = p.min_free_mem_pct || 0; $("auth").value = "password"; S.mraiMode = "default";
    $("snmpOn").checked = !!p.snmp; $("snmpHost").value = p.snmp_host ? p.snmp_host + (p.snmp_port && p.snmp_port !== 161 ? ":" + p.snmp_port : "") : "";
  } else {
    $("dutIp").value = ""; $("dutAsn").value = 64500; $("sshHost").value = ""; $("sshUser").value = ""; $("maxRoutes").value = ""; $("guard").value = 0;
    $("snmpOn").checked = false; $("snmpHost").value = "";
  }
  $("snmpComm").value = ""; $("snmpStatus").textContent = ""; $("snmpDot").style.background = "#A3A3B8";
  S.dutResult = null;
  renderDut();
}

function renderDut() {
  renderDp(); renderLoad();
  const sel = $("device"); sel.innerHTML = "";
  for (const [name, p] of Object.entries(S.duts)) {
    const link = p.link_mbps >= 1000 ? `${p.link_mbps / 1000} Gb/s` : `${p.link_mbps} Mb/s`;
    sel.append(el("option", { value: name, text: `${p.label} · ${p.peer_ip} · ${link}` }));
  }
  sel.append(el("option", { value: "custom", text: t("dut.device.custom") }));
  sel.value = S.device;
  const p = dutProfile();
  $("pwState").textContent = $("auth").value === "key" ? t("dut.password.key") : p && p.password_set ? t("dut.password.set") : t("dut.password.unset");
  // role
  const rs = $("roleSeg"); rs.innerHTML = "";
  ROLES.forEach((r) => rs.append(el("label", { class: r === S.role ? "on" : "" },
    el("input", { type: "radio", name: "role", checked: r === S.role, onchange: () => { S.role = r; renderDut(); } }), t("dut.role." + r))));
  $("roleNote").textContent = t(`dut.role.${S.role}.explain`);
  // platform
  const ps = $("platSeg"); ps.innerHTML = "";
  PLATFORMS.forEach(([id, key]) => ps.append(el("label", { class: id === S.platform ? "on" : "" },
    el("input", { type: "radio", name: "plat", checked: id === S.platform, onchange: () => { S.platform = id; renderDut(); } }), t(key))));
  const notes = { mikrotik: ["dutcfg.note.rs_mikrotik"], cisco: ["dutcfg.note.rs_cisco", "dutcfg.note.running_only"], "bird-ssh": ["dutcfg.bird_include.tip"], frr: ["dutcfg.note.quagga"] };
  $("platNote").textContent = (notes[S.platform] || []).map((k) => t(k)).join(" ");
  // P7c: show which SSH user an empty field means (the adapter default)
  $("sshUser").placeholder = t("dutcfg.user.default", { user: DEFAULT_USER[S.platform] || "root" });
  $$("[data-only]").forEach((f) => {
    const o = f.dataset.only;
    f.hidden = !(o === "cisco" ? S.platform === "cisco" : o === "linux" ? ["bird-ssh", "frr"].includes(S.platform) : o === "bird" ? S.platform === "bird-ssh" : true);
  });
  // MRAI
  const m = $("mrai"); const isCisco = S.platform === "cisco"; m.innerHTML = "";
  if (isCisco) {
    const dflt = p && p.device_mrai_s !== undefined && p.device_mrai_s !== null ? `${p.device_mrai_s} s` : "IOS 30 s";
    m.append(el("option", { value: "default", text: t("dutcfg.mrai.default", { s: dflt }) }), el("option", { value: "0", text: t("dutcfg.mrai.zero") }), el("option", { value: "custom", text: t("dutcfg.mrai.custom") }));
    m.value = S.mraiMode || "default"; m.dataset.forceDisabled = "0";
  } else { m.append(el("option", { value: "na", text: t("dutcfg.mrai.na") })); m.dataset.forceDisabled = "1"; m.disabled = true; }
  $("mraiCustomBox").hidden = !(isCisco && m.value === "custom");
  // detected / status
  const res = S.dutResult;
  $("detected").textContent = res && res.resources ? (res.resources.summary || "").split(",")[0] : t("ui.dut.not_tested");
  renderBadge();
  renderSnmp();
  splitLine();
  renderPurpose();
}

/** the purpose cards: which device the Benchmark page tests, and the devices Multi-device testing can compare */
function renderPurpose() {
  const p = dutProfile(), ip = $("dutIp").value.trim();
  $("pBenchDut").textContent = p ? `${p.label} · ${p.peer_ip}` : ip ? t("purpose.dut.custom", { ip }) : t("purpose.dut.custom_none");
  const list = Object.values(S.duts).map((d) => d.label);
  $("pSchemeDuts").textContent = t("purpose.scheme.duts", { n: list.length, list: list.join(", ") || "—" });
}

function mraiValue() {
  if (S.platform !== "cisco") return null;
  const v = $("mrai").value;
  return v === "default" ? null : v === "0" ? 0 : +$("mraiCustom").value;
}

function intOr(id, dflt) { const v = $(id).value.trim(); if (v === "") return dflt; const n = Number(v); if (!Number.isFinite(n)) throw new Error(t("common.invalid") + ": " + id); return n; }

function dutSpec(password, enable) {
  const p = dutProfile();
  const d = {
    adapter: S.platform, ip: $("dutIp").value.trim() || null, ssh_host: $("sshHost").value.trim() || null,
    ssh_port: intOr("sshPort", 22), user: $("sshUser").value.trim() || null, asn: intOr("dutAsn", 64500), role: S.role,
    mrai: mraiValue(), configure: $("configure").checked, keep_config: $("after").value === "keep",
    poll_s: intOr("pollS", 10), max_routes: $("maxRoutes").value.trim() ? intOr("maxRoutes") : null,
    min_free_mem_pct: intOr("guard", 0),
    snmp: $("snmpOn").checked, snmp_host: null,
  };
  const sh = /^\s*([^\s:]+)(?::(\d{1,5}))?\s*$/.exec($("snmpHost").value);   // "host" or "host:port"
  if (sh) { d.snmp_host = sh[1]; if (sh[2]) d.snmp_port = Number(sh[2]); }
  if ($("snmpOn").checked && $("snmpComm").value) d.snmp_community = $("snmpComm").value;
  if (p) d.profile = S.device;
  if (["bird-ssh", "frr"].includes(S.platform)) { d.sudo = $("sudo").checked; if (S.platform === "bird-ssh") d.bird_include = $("birdInc").value.trim() || null; }
  if (password) d.password = password;
  if (enable) d.enable = enable;
  return d;
}

function needPassword() {
  if ($("auth").value === "key") return false;
  const p = dutProfile();
  return !(p && p.password_set);
}

function askPassword(okLabel) {
  return new Promise((resolve) => {
    const dlg = $("pwDialog"), p = dutProfile();
    $("pwTitle").textContent = t("ui.start.password_title", { device: p ? p.label : $("dutIp").value || "DUT" });
    $("pwOk").textContent = okLabel; $("pwDut").value = "";
    dlg.returnValue = "";
    dlg.onclose = () => resolve(dlg.returnValue === "ok" ? $("pwDut").value : null);
    // Enter in the field = the OK button (before, the form's first button, Cancel, took Enter)
    $("pwDut").onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); dlg.close("ok"); } };
    $("pwCancel").onclick = () => dlg.close("cancel");
    dlg.showModal(); $("pwDut").focus();
  });
}

let sessionPw = null;   // {key, pw}: kept in this page's memory only, for the buttons and the next run
// one password per login (user@host): a password typed for one device is never sent to another
function pwKey() { return ($("sshUser").value.trim() || "") + "@" + ($("sshHost").value.trim() || $("dutIp").value.trim()); }
function cachedPw() { return sessionPw && sessionPw.key === pwKey() ? sessionPw.pw : null; }
const AUTH_ERR = /auth|password|login|permission denied/i;
function renderSnmp() {
  const p = dutProfile(), on = $("snmpOn").checked;
  $("snmpFields").querySelectorAll("input, button").forEach((x) => { x.dataset.forceDisabled = on ? "0" : "1"; x.disabled = !on || runActive(); });
  $("snmpComm").placeholder = p && p.snmp_set ? t("snmp.community.set") : "";
  $("snmpHost").placeholder = $("sshHost").value.trim() || $("dutIp").value.trim();
  const tools = Object.values(S.duts)[0];
  $("snmpHint").textContent = tools && tools.snmp_tools === false ? t("snmp.no_tools") : on ? t("snmp.hint") : "";
}

async function snmpTest() {
  const st = $("snmpStatus"), dot = $("snmpDot");
  st.textContent = t("ui.dut.working"); dot.style.background = "#A3A3B8"; $("snmpTest").disabled = true;
  try {
    const r = await post("/api/dut/snmp", { dut: dutSpec(null, null) });
    if (!r.ok) throw new Error(r.error || "failed");
    const p = r.poll || {}, b = p.bgp || {};
    dot.style.background = "#1F8A5B";
    st.textContent = [r.system.name, (r.system.descr || "").split("\n")[0].slice(0, 60),
      p.cpu_pct !== null && p.cpu_pct !== undefined ? "CPU " + num(p.cpu_pct) + " %" : null,
      p.free_mem_pct !== null && p.free_mem_pct !== undefined ? t("snmp.free_mem", { pct: num(p.free_mem_pct) }) : null,
      p.if ? t("snmp.port", { name: p.if.name }) : null,
      b.peers !== undefined ? t("snmp.bgp", { n: b.established, m: b.peers }) : t("snmp.no_bgp")].filter(Boolean).join(" · ");
  } catch (e) { dot.style.background = "#E0393E"; st.textContent = t("dutcfg.status.failed") + ": " + e.message; }
  $("snmpTest").disabled = !$("snmpOn").checked || runActive();
}

async function dutButton(action) {
  const status = $("dutStatus"), dot = $("dutDot");
  let pw = null;
  if (action !== "preview" && needPassword()) {
    pw = cachedPw() || await askPassword(t("common.ok"));
    if (pw === null) return;
    sessionPw = { key: pwKey(), pw };
  }
  status.textContent = t("ui.dut.working"); dot.style.background = "#A3A3B8";
  try {
    const r = await post(`/api/dut/${action}`, { dut: dutSpec(pw, $("enable").value || null), routers: intOr("rTotal", 60) });
    if (!r.ok) { if (AUTH_ERR.test(r.error || "")) sessionPw = null; throw new Error(r.error || "failed"); }
    dot.style.background = "#1F8A5B";
    if (action === "test") {
      S.dutResult = r;
      let s = t("ui.dut.status.ok", { summary: r.resources.summary || "", n: r.tgen_neighbours });
      if (r.port) s += " · " + t("ui.dut.status.port", { iface: r.port.interface, speed: r.port.speed_mbps, duplex: r.port.duplex || "" });
      status.textContent = s; renderDut();
    } else if (action === "preview") {
      $("previewBox").hidden = false; $("prevBtn").setAttribute("aria-expanded", "true");
      $("previewTitle").textContent = t("dutcfg.preview.title", { platform: r.platform });
      $("previewText").textContent = r.config; status.textContent = "";
    } else if (action === "push") status.textContent = t("ui.dut.status.pushed", { n: r.neighbours });
    else if (action === "remove") status.textContent = t("ui.dut.status.pushed", { n: r.tgen_neighbours });
    else if (action === "status") status.textContent = t("ui.dut.status.sessions", { n: r.established });
  } catch (e) {
    dot.style.background = "#E0393E"; status.textContent = t("dutcfg.status.failed") + ": " + e.message;
  }
}

// ------------------------------------------------------------------ routers
// R1: routers per node, set by hand (the DUT's own node gets none, PR 1)
function dutNode() { const ip = $("dutIp").value.trim(); const n = S.cluster.find((x) => x.traffic_ip === ip); return n ? n.node : null; }
function perNodeCounts() {
  if (!$("rPerNodeOn").checked) return null;
  const out = {};
  $$("#rPerNode input").forEach((i) => { const v = Math.max(0, Math.floor(Number(i.value) || 0)); if (v) out[i.dataset.node] = v; });
  return out;
}
function renderPerNode(fill) {
  const on = $("rPerNodeOn").checked, box = $("rPerNode");
  box.hidden = !on; $("rTotal").disabled = on || runActive() || !!mrtSource();
  if (!on) { splitLine(); return; }
  const dn = dutNode();
  const names = S.cluster.length ? S.cluster.map((n) => n.node) : ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05", "CMNODE06"];
  if (box.children.length !== names.length) {
    box.innerHTML = "";
    names.forEach((n) => {
      const inp = el("input", { class: "inp mono", inputmode: "numeric", "data-node": n, id: "rpn-" + n });
      inp.addEventListener("input", () => renderPerNode(false));
      box.append(el("div", { class: "field" }, el("label", { class: "lbl mono", for: "rpn-" + n, text: n }), inp));
    });
  }
  if (fill) {   // start from the automatic split of the current total
    const total = Math.max(1, +$("rTotal").value || 0);
    const nodes = names.filter((n) => n !== dn).map((n, i) => [n, n === names[0] ? 0.7 : 1]);
    const w = nodes.reduce((a, n) => a + n[1], 0), raw = nodes.map((n) => total * n[1] / w), out = raw.map(Math.floor);
    raw.map((r, i) => [r - out[i], i]).sort((a, b) => b[0] - a[0]).slice(0, total - out.reduce((a, b) => a + b, 0)).forEach(([, i]) => out[i]++);
    const by = Object.fromEntries(nodes.map((n, i) => [n[0], out[i]]));
    $$("#rPerNode input").forEach((i) => { i.value = by[i.dataset.node] || 0; });
  }
  $$("#rPerNode input").forEach((i) => { const isDut = i.dataset.node === dn; i.disabled = isDut || runActive(); if (isDut) i.value = 0; i.title = isDut ? t("routers.per_node.dut") : ""; });
  const c = perNodeCounts(), sum = Object.values(c).reduce((a, b) => a + b, 0);
  $("rTotal").value = sum;
  $("rSplit").textContent = t("routers.per_node.sum", { n: num(sum) }) + (dn ? " · " + t("routers.per_node.dut_line", { node: dn }) : "");
}

// P6f: with an MRT import the routers are the chosen peers and their prefixes come from the dump
function applyMrt() {
  const src = mrtSource();
  ["rTotal", "rPrefixes"].forEach((id) => { $(id).dataset.forceDisabled = src ? "1" : "0"; });
  $("rPrefixes").disabled = !!src || runActive();
  if (src) { $("rTotal").value = src.peers.length; const m = meanPerRouter(); if (m) $("rPrefixes").value = m; }
  renderPerNode(false);
}

function splitLine() {
  if ($("rPerNodeOn").checked) return;
  const total = Math.max(1, +$("rTotal").value || 0);
  const nodes = S.cluster.length ? S.cluster.map((n, i) => [n.node, i === 0 ? 0.7 : 1]) : [];
  if (!nodes.length) { $("rSplit").textContent = ""; return; }
  const w = nodes.reduce((a, n) => a + n[1], 0);
  const raw = nodes.map((n) => total * n[1] / w), out = raw.map(Math.floor);
  raw.map((r, i) => [r - out[i], i]).sort((a, b) => b[0] - a[0]).slice(0, total - out.reduce((a, b) => a + b, 0)).forEach(([, i]) => out[i]++);
  $("rSplit").textContent = t("ui.routers.split", { split: nodes.map((n, i) => `${n[0]} ${out[i]}`).join(" · ") }) + " · " + t("routers.placement.cmnode01");
}

function renderRouters() {
  const body = $("routersBody"); body.innerHTML = "";
  const rows = S.routers;
  if (!rows.length) {
    body.append(el("tr", {}, el("td", { class: "td", colspan: "6", style: "white-space:normal", text: t("ui.routers.at_start") })));
    $("routersFoot").textContent = ""; return;
  }
  const shown = S.showAllRouters ? rows : rows.slice(0, 12);
  shown.forEach((r) => {
    const st = S.routerState[r.name] || {};
    const state = st.state || "—";
    const cls = state === "Established" ? "ok" : state === "Idle" || state === "Stopped" ? "small" : "warn";
    body.append(el("tr", {}, el("td", { class: "td mono", text: r.name }), el("td", { class: "td", text: r.node }), el("td", { class: "td mono", text: String(r.asn) }),
      el("td", { class: "td mono", text: r.ip }), el("td", { class: "td mono", text: num(r.prefix_count) + (r.source ? " · " + r.source : "") }), el("td", { class: "td" }, el("span", { class: cls, style: "font-weight:600", text: state }))));
  });
  const foot = $("routersFoot"); foot.innerHTML = "";
  const total = rows.reduce((a, r) => a + (r.prefix_count || 0), 0);
  foot.append(t("routers.showing", { n: shown.length, m: rows.length }) + " · ");
  if (rows.length > 12) foot.append(el("a", { href: "#benchmark", onclick: (e) => { e.preventDefault(); S.showAllRouters = !S.showAllRouters; renderRouters(); }, text: t("routers.show_all") }), " · ");
  foot.append(el("span", { class: "mono", text: `${num(total)} ${t("routers.col.prefixes").toLowerCase()}` }));
}

// H3 re-run: a stored scenario back into the form (nothing starts)
function loadScenario(sc, name) {
  const d = sc.dut || {};
  if (d.profile && S.duts[d.profile]) pickDevice(d.profile); else pickDevice("custom");
  if (d.adapter) S.platform = d.adapter;
  if (d.role) S.role = d.role;
  const setv = (id, v) => { if (v !== undefined && v !== null) $(id).value = v; };
  setv("dutIp", d.ip); setv("dutAsn", d.asn); setv("sshHost", d.ssh_host); setv("sshPort", d.ssh_port); setv("sshUser", d.user);
  setv("maxRoutes", d.max_routes); setv("guard", d.min_free_mem_pct); setv("pollS", d.poll_s); setv("snmpHost", d.snmp_host ? d.snmp_host + (d.snmp_port && d.snmp_port !== 161 ? ":" + d.snmp_port : "") : null);
  if (d.snmp !== undefined && d.snmp !== null) $("snmpOn").checked = !!d.snmp;
  $("configure").checked = d.configure !== false; $("after").value = d.keep_config ? "keep" : "remove";
  S.mraiMode = d.mrai === null || d.mrai === undefined ? "default" : d.mrai === 0 ? "0" : "custom";
  if (S.mraiMode === "custom") $("mraiCustom").value = d.mrai;
  const r = sc.routers || {};
  $("rPerNodeOn").checked = !!r.per_node; renderPerNode(false);
  if (r.per_node) $$("#rPerNode input").forEach((i) => { i.value = r.per_node[i.dataset.node] || 0; });
  setv("rTotal", r.total); setv("rPrefixes", r.prefixes); setv("rPerUpd", r.per_update); setv("seed", r.seed); setv("rHold", r.hold_time);
  setMrtSource(r.mrt || null);
  $("runName").value = name || sc.name || "";
  const dp = sc.dataplane;
  $("dpOn").checked = !!dp;
  const ld = sc.load;
  $("ldOn").checked = !!ld;
  if (ld) { renderLoad(); setv("ldRate", ld.rate_mbps); setv("ldSize", ld.size); setv("ldSink", ld.sink); }
  renderLoad();
  if (dp) { setv("dpRate", dp.rate_mbps); setv("dpSize", dp.size); setv("dpDst", dp.dst_per_router); setv("dpSettle", dp.settle_s); }
  renderDp();
  S.phases = JSON.parse(JSON.stringify(sc.phases || [])); S.sel = 0; S.preset = "custom";
  renderDut(); renderScenario();
}

// ------------------------------------------------------------------ data plane (P6d)
function renderDp() {
  const on = $("dpOn").checked;
  $("dpFields").hidden = !on; $("dpNote").hidden = !on;
  if (on) $("dpNote").textContent = S.role === "router" ? t("dp.note") : t("dp.note.role");
  $("dpNote").style.color = on && S.role !== "router" ? "#B7791F" : "";
}

// ------------------------------------------------------------------ scenario
function pickPreset(key) {
  S.preset = key;
  const p = S.presets[key];
  if (p) S.phases = JSON.parse(JSON.stringify(p.phases));
  S.sel = 0;
  if (key === "acceptance") {   // P7a: AC1-AC6 in one report: 60 x 10k and full load at the AC2 rate
    $("rPerNodeOn").checked = false; $("rTotal").value = 60; $("rPrefixes").value = 10000; renderPerNode(false);
    $("dpOn").checked = false; renderDp();
    $("ldOn").checked = true; $("ldRate").value = 992; $("ldSize").value = "imix"; renderLoad();
  }
}

// ------------------------------------------------------------------ full load (P7a, AC6)
function loadSinks() {
  const names = S.cluster.length ? S.cluster.map((n) => n.node) : ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05", "CMNODE06"];
  return names.filter((n) => n !== "CMNODE01");   // spec §10.2: never the controller node
}
function renderLoad() {
  const on = $("ldOn").checked, sel = $("ldSink");
  $("ldFields").hidden = !on; $("ldNote").hidden = !on;
  const opts = loadSinks();
  if (sel.options.length !== opts.length) {
    const cur = sel.value || "CMNODE06"; sel.innerHTML = "";
    opts.forEach((n) => sel.append(el("option", { value: n, text: n })));
    sel.value = opts.includes(cur) ? cur : opts[opts.length - 1];
  }
  const names = S.cluster.length ? S.cluster.map((n) => n.node) : ["CMNODE01", "CMNODE02", "CMNODE03", "CMNODE04", "CMNODE05", "CMNODE06"];
  const senders = names.filter((n) => n !== sel.value);
  if (on) $("ldNote").textContent = t("load.note", { senders: senders.join(", "), sink: sel.value });
  return senders;
}
function loadSpec() {
  if (!$("ldOn").checked) return null;
  const senders = renderLoad();
  return { senders, sink: $("ldSink").value, rate_mbps: Number($("ldRate").value) || 992, size: $("ldSize").value, ramp_up_s: 5 };
}
function phaseName(p) {
  return t({ establish: "scenario.phase.establish", announce: "scenario.phase.initial_load", steady: "scenario.phase.steady",
    churn: p.step ? "scenario.phase.churn_stepped" : "scenario.phase.churn", flap: "scenario.phase.flap", withdraw: "ui.phase.withdraw",
    teardown: "scenario.phase.teardown", traffic: "traffic.phase" }[p.type] || p.type);
}
function phaseSub(p) {
  if (p.type === "establish") return p.per_s ? `${num(p.per_s)}/s` : t("scenario.all_at_once");
  if (p.type === "announce") return p.rate ? `${num(p.rate)} ${t("unit.prefixes_s")}` : t("scenario.max_rate");
  if (p.type === "steady") return `${num(p.duration_s)} s`;
  if (p.type === "churn") return p.step ? `${num(p.rate)}→${num(p.step.max)} /s` : `${num(p.rate)} /s`;
  if (p.type === "flap") return `${p.kind} · ${p.routers} · ${num(p.duration_s)} s`;
  return p.rate ? `${num(p.rate)} ${t("unit.prefixes_s")}` : t("scenario.withdraw_all");
}

function renderScenario() {
  const ps = $("preset"); ps.innerHTML = "";
  Object.keys(S.presets).forEach((k) => ps.append(el("option", { value: k, text: t("scenario.preset." + (PRESET_KEY[k] || k)) })));
  ps.append(el("option", { value: "custom", text: t("scenario.preset.custom") }));
  ps.value = S.preset;
  const np = $("newPhase"); np.innerHTML = "";
  PHASE_TYPES.forEach((ty) => np.append(el("option", { value: ty, text: phaseName({ type: ty }) })));
  np.value = np.value || "steady";
  const ol = $("phases"); ol.innerHTML = "";
  const viewing = S.run && S.runPhases && runActive();
  const list = viewing ? S.runPhases : S.phases;
  const cur = S.lastTick && S.lastTick.phase ? S.lastTick.phase.idx : -1;
  list.forEach((p, i) => {
    let state = "", cls = i === S.sel && !viewing ? "sel" : "";
    if (viewing) { state = i < cur ? t("scenario.phase.done") : i === cur ? t("scenario.phase.running") : t("scenario.phase.next"); cls += i < cur ? " done" : i === cur ? " running" : ""; }
    ol.append(el("li", {}, el("button", { type: "button", class: cls, "aria-pressed": String(i === S.sel), onclick: () => { if (!viewing) { S.sel = i; renderScenario(); } } },
      el("span", { class: "ph-state", text: `${i + 1}${state ? " · " + state : ""}` }), el("span", { style: "font-weight:600", text: phaseName(p) }), el("span", { class: "mono small", text: phaseSub(p) }))));
  });
  renderPhaseFields(viewing);
}

function renderPhaseFields(locked) {
  const box = $("phaseFields"); box.innerHTML = "";
  const p = S.phases[S.sel]; if (!p || locked) return;
  const field = (key, label, get, set, kind = "num") => {
    const id = "pf_" + key;
    let input;
    if (kind === "select") {
      input = el("select", { id, class: "inp", onchange: (e) => { set(e.target.value); S.preset = "custom"; renderScenario(); } });
      get().forEach(([v, k, on]) => input.append(el("option", { value: v, selected: on, text: t(k) })));
    } else input = el("input", { id, class: "inp mono", value: String(get()), onchange: (e) => { set(e.target.value); S.preset = "custom"; renderScenario(); } });
    box.append(el("div", { class: "field" }, el("label", { class: "lbl", for: id, text: t(label) }), input));
  };
  const n = (v) => Math.max(0, Number(v) || 0);
  if (p.type === "establish") { field("per_s", "scenario.sessions_per_s", () => p.per_s || 0, (v) => p.per_s = n(v)); field("timeout", "scenario.timeout", () => p.timeout_s || 0, (v) => p.timeout_s = n(v)); }
  if (p.type === "announce") { field("rate", "scenario.announce_rate", () => p.rate || 0, (v) => p.rate = n(v)); field("timeout", "scenario.timeout", () => p.timeout_s || 0, (v) => p.timeout_s = n(v)); }
  if (p.type === "steady") field("dur", "scenario.duration", () => p.duration_s || 60, (v) => p.duration_s = n(v));
  if (p.type === "churn") {
    field("rate", "scenario.start_rate", () => p.rate || 0, (v) => p.rate = n(v));
    field("add", "ui.step.add", () => (p.step ? p.step.add : 0), (v) => { const a = n(v); if (a) p.step = Object.assign({ every_s: 30, max: 2000 }, p.step, { add: a }); else delete p.step; });
    field("every", "ui.step.every", () => (p.step ? p.step.every_s : 30), (v) => { if (p.step) p.step.every_s = Math.max(1, n(v)); });
    field("max", "scenario.max", () => (p.step ? p.step.max : 0), (v) => { if (p.step) p.step.max = Math.max(1, n(v)); });
    field("dur", "scenario.duration", () => p.duration_s || 60, (v) => p.duration_s = n(v));
    field("mix", "scenario.mix", () => { const m = p.mix || { announce: 40, withdraw: 40, attr: 20 }; return `${m.announce} / ${m.withdraw} / ${m.attr}`; },
      (v) => { const [a, w, x] = v.split(/[\/,\s]+/).filter(Boolean).map(Number); p.mix = { announce: a || 0, withdraw: w || 0, attr: x || 0 }; }, "text");
  }
  if (p.type === "flap") {
    field("kind", "scenario.flap_type", () => FLAP_KINDS.map(([v, k]) => [v, k, v === p.kind]), (v) => p.kind = v, "select");
    field("routers", "ui.flap.count", () => p.routers || 1, (v) => p.routers = Math.max(1, n(v)));
    field("down", "ui.flap.down", () => p.down_s || 5, (v) => p.down_s = n(v));
    field("dur", "scenario.duration", () => p.duration_s || 60, (v) => p.duration_s = n(v));
  }
  if (p.type === "withdraw" || p.type === "teardown") { field("rate", "scenario.withdraw_rate", () => p.rate || 0, (v) => p.rate = n(v)); field("timeout", "scenario.timeout", () => p.timeout_s || 0, (v) => p.timeout_s = n(v)); }
}

function addPhase() {
  const ty = $("newPhase").value;
  const dflt = { establish: { per_s: 0 }, announce: { rate: 0 }, steady: { duration_s: 60 }, churn: { rate: 100, duration_s: 120, mix: { announce: 40, withdraw: 40, attr: 20 } },
    flap: { kind: "reset", routers: 1, down_s: 10, duration_s: 60 }, withdraw: { rate: 0 }, teardown: { rate: 0 } }[ty];
  S.phases.splice(S.sel + 1, 0, Object.assign({ type: ty }, dflt));
  S.sel += 1; S.preset = "custom"; renderScenario();
}
function delPhase() { if (S.phases.length > 1) { S.phases.splice(S.sel, 1); S.sel = Math.max(0, S.sel - 1); S.preset = "custom"; renderScenario(); } }

// ------------------------------------------------------------------ runs
async function start() {
  if ((location.hash || "").startsWith("#traffic")) { await startTraffic(); return; }   // the top bar's Start on the Traffic tab
  let pw = null;
  if ($("configure").checked && needPassword()) {
    pw = cachedPw() || await askPassword(t("ui.start.go"));
    if (pw === null) return;
  }
  const sb = $("startBtn"); sb.disabled = true; sb.textContent = t("ui.starting");
  S.strip = { starting: true }; S.stripClosed = false; renderStrip();
  try {
    const scenario = {
      name: $("runName").value.trim() || "run", dut: dutSpec(pw, $("enable").value || null),
      routers: { total: intOr("rTotal", 60), prefixes: intOr("rPrefixes", 10000), per_update: intOr("rPerUpd", 0), seed: intOr("seed", 1), hold_time: intOr("rHold", 90), per_node: perNodeCounts(), mrt: mrtSource() },
      phases: S.phases,
    };
    const ld = loadSpec();
    if (ld) scenario.load = ld;   // P7a: full-load traffic beside the run
    if ($("dpOn").checked) {   // P6d: data-plane traffic through the DUT (router role)
      scenario.dataplane = { rate_mbps: Number($("dpRate").value) || 100, size: $("dpSize").value, dst_per_router: intOr("dpDst", 8), settle_s: intOr("dpSettle", 5) };
    }
    const r = await post("/api/runs", { scenario });
    S.ticks = []; S.routers = []; S.routerState = {}; S.events = []; S.lastTick = null; S.portSpark = [];
    S.stripClosed = false; S.strip = null;
    await loadRun(r.id);
    renderAll();
  } catch (e) {
    const msg = e.status === 409 ? (e.message.includes("advisor") ? t("ui.start.advisor_busy") : e.message.includes("scheme") ? t("ui.start.scheme_busy") : t("ui.start.busy")) : e.message;
    S.strip = { startError: msg };
    addEvent({ t_ms: Date.now(), kind: "run", severity: "error", text: t("ui.strip.start_failed", { error: msg }) });
  } finally {
    sb.textContent = t("run.start"); if (S.strip && S.strip.starting) S.strip = null;
    renderBadge();
  }
}
async function stop() { if (schemeActive()) { await stopScheme(); return; } if (advisorActive()) { await stopAdvisor(); return; } if (S.run) { try { await post(`/api/runs/${S.run.id}/stop`); } catch (e) { addEvent({ t_ms: Date.now(), severity: "error", text: e.message }); } } }

async function loadRun(id) {
  const r = await get(`/api/runs/${id}`);
  S.run = r; S.runPhases = isTraffic(r) ? [{ type: "traffic" }] : (r.scenario && r.scenario.phases) || [];
  S.events = (r.events || []).slice(-200);
  S.phaseAt = Object.fromEntries((r.phases || []).map((p) => [p.idx, p]));
  try { S.ticks = (await get(`/api/runs/${id}/ticks`)).map((x) => x.data || x); } catch (e) { S.ticks = []; }
  S.lastTick = S.ticks.length ? S.ticks[S.ticks.length - 1] : null;
  await loadRouters();
}
async function loadRouters() {
  if (isTraffic(S.run)) { S.routers = []; return; }
  if (!S.run || ["created", "preparing"].includes(S.run.state)) return;   // routers.json is written while preparing
  try { S.routers = await get(`/api/runs/${S.run.id}/files/routers.json`); } catch (e) { S.routers = []; }
}

// ------------------------------------------------------------------ live
function connectWs() {
  if (S.ws) return;
  const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws/live");
  S.ws = ws;
  ws.onopen = () => { S.wsRetry = 0; $("wsBanner").hidden = true; };
  ws.onmessage = (m) => { try { onMessage(JSON.parse(m.data)); } catch (e) { console.error(e); } };
  ws.onclose = (ev) => {
    S.ws = null;
    if (ev.code === 4401) { showLogin(); return; }
    $("wsBanner").hidden = false;
    setTimeout(connectWs, Math.min(10000, 500 * 2 ** S.wsRetry++));
  };
}

async function onMessage(m) {
  if (m.type === "tick") {
    if (!S.run || m.run !== S.run.id) { await loadRun(m.run); }
    if (m.run_type === "traffic") {   // P6c: the Traffic tab's live view (M7); the rail and badge follow it too
      S.ticks.push(m); if (S.ticks.length > 7200) S.ticks.shift();
      S.lastTick = m; S.lastTickAt = Date.now();
      if (S.run && RUN_ACTIVE.includes(S.run.state)) S.run.state = m.state;
      renderTrafficLive(); renderRail(m.nodes || []); renderBadge();
      return;
    }
    S.ticks.push(m); if (S.ticks.length > 7200) S.ticks.shift();
    S.lastTick = m; S.lastTickAt = Date.now();
    (m.routers || []).forEach(([name, node, state, held]) => { S.routerState[name] = { state, held }; });
    if (S.run && RUN_ACTIVE.includes(S.run.state)) S.run.state = m.state;   // never revive a finished run
    renderLive(); renderRouters(); renderBadge();
    if (S.run && S.lastPhaseIdx !== (m.phase && m.phase.idx)) { S.lastPhaseIdx = m.phase && m.phase.idx; renderScenario(); }
  } else if (m.type === "state") {
    if (!S.run || m.run !== S.run.id) await loadRun(m.run);
    S.run.state = m.state;
    if (m.state === "running") { S.run.started_ms = S.run.started_ms || m.t_ms; await loadRouters(); renderRouters(); }
    if (!RUN_ACTIVE.includes(m.state)) { const r = await get(`/api/runs/${m.run}`); Object.assign(S.run, r); S.phaseAt = Object.fromEntries((r.phases || []).map((p) => [p.idx, p])); }
    renderAll();
  } else if (m.type === "scheme") {
    onSchemeMessage(m); renderBadge();
  } else if (m.type === "advisor") {
    onAdvisorMessage(m); renderTrafficLive(); renderBadge();
  } else if (m.type === "event") {
    addEvent(m);
    if (m.kind === "phase" && S.run) { try { const r = await get(`/api/runs/${S.run.id}`); S.phaseAt = Object.fromEntries((r.phases || []).map((p) => [p.idx, p])); } catch (e) { /* ignore */ } }
  }
}

function addEvent(e) { S.events.push(e); if (S.events.length > 200) S.events.shift(); renderEvents(); }
function renderEvents() {
  const ul = $("events"); ul.innerHTML = "";
  const t0 = S.run && S.run.started_ms;
  S.events.slice().reverse().slice(0, 100).forEach((e) => {
    const rel = t0 ? Math.max(0, (e.t_ms - t0) / 1000) : null;
    const ts = rel !== null ? `${String(Math.floor(rel / 60)).padStart(2, "0")}:${(rel % 60).toFixed(1).padStart(4, "0")}` : new Date(e.t_ms).toLocaleTimeString();
    const sev = e.severity === "error" ? ["event.error", "#E0393E"] : e.severity === "warning" ? ["event.warn", "#B7791F"] : e.kind === "phase" ? ["event.phase", "#6E6E87"] : ["event.info", "#1F8A5B"];
    ul.append(el("li", {}, el("span", { class: "mono", style: "color:#6E6E87", text: ts }), el("span", { style: `color:${sev[1]};font-weight:600`, text: t(sev[0]) }), el("span", { style: "overflow-wrap:anywhere", text: e.text })));
  });
}

let chart;
function renderLive() {
  const tk = S.lastTick, run = S.run;
  // run line
  const rl = $("runLine"); rl.innerHTML = "";
  if (!run) rl.textContent = t("ui.no_run");
  else {
    rl.append(t("ui.last_run", { id: run.id, state: stateWord(run.state) }));
    if (!RUN_ACTIVE.includes(run.state) && run.summary && run.summary.gate) {
      rl.append(" · ", el("a", { href: `/api/runs/${run.id}/files/summary.txt`, target: "_blank", text: t("ui.summary") }), " · ", el("a", { href: `/api/runs/${run.id}/report`, target: "_blank", text: t("ui.report_json") }));
    }
    if (run.error) rl.append(" · ", el("span", { class: "bad", text: run.error }));
  }
  // KPIs
  const total = S.routers.length || (tk ? Object.values(tk.sessions || {}).reduce((a, b) => a + b, 0) : 0);
  const est = tk ? (tk.sessions || {}).Established || 0 : 0;
  $("kSess").innerHTML = ""; $("kSess").append(tk ? num(est) : "—", el("span", { style: "font-size:15px;color:#6E6E87", text: tk ? "/" + num(total) : "" }));
  $("kSessSub").textContent = tk && total && est === total ? t("metric.sessions.all_established") : tk ? Object.entries(tk.sessions || {}).filter(([k]) => k !== "Established").map(([k, v]) => `${k} ${v}`).join(" · ") : "";
  $("kSessSub").className = "small" + (tk && total && est === total ? " ok" : "");
  let conv = run && run.summary && run.summary.initial_convergence_s;
  const annIdx = (S.runPhases || []).findIndex((p) => p.type === "announce");
  const ann = S.phaseAt && S.phaseAt[annIdx];
  if (conv === undefined || conv === null) {
    const done = S.ticks.find((x) => ann && x.t_ms >= ann.at_ms && total && x.converged >= total);
    if (done && ann) conv = (done.t_ms - ann.at_ms) / 1000;
  }
  $("kConv").textContent = conv !== undefined && conv !== null ? num(conv, 1) + " s" : "—";
  $("kConvSub").textContent = tk && total ? t("metric.routes_received", { pct: num(100 * (tk.converged || 0) / total) + " %" }) : t("ui.convergence.waiting");
  const lat = tk && tk.latency_ms;
  $("kLat").textContent = lat && lat.p99 !== null ? num(lat.p99) + " ms" : "—";
  $("kLat").style.color = lat && lat.p99 > 250 ? "#B7791F" : "";
  $("kLatSub").textContent = lat && lat.p50 !== null ? "p50 " + num(lat.p50) + " ms" : "";
  const rates = tk && tk.rates;
  $("kOut").textContent = rates && rates.rx_s !== null ? num(rates.rx_s) : "—";
  $("kOutSub").textContent = rates ? t("ui.updates_s", { n: num(rates.sent_s) }) : "";
  // chart
  if (!chart) chart = new LatencyChart($("latChart"), $("readout"), $("curSlider"), $("winSlider"), $$("[data-span]"));
  const xs = [], p50 = [], p99 = [], off = [];
  S.ticks.forEach((x) => { xs.push(x.t_ms / 1000); p50.push(x.latency_ms ? x.latency_ms.p50 : null); p99.push(x.latency_ms ? x.latency_ms.p99 : null); off.push(x.rates ? x.rates.sent_s : null); });
  chart.setData(xs, p50, p99, off);
  // port (M9)
  const pt = tk && tk.dut_port;
  $("portCard").hidden = !(pt && pt.reported);
  if (pt && pt.reported) {
    const speed = pt.speed_mbps >= 1000 ? `${num(pt.speed_mbps)} Mb/s` : `${num(pt.speed_mbps)} Mb/s`;
    $("portLine").textContent = [pt.interface, speed, pt.duplex ? t("ui.port.duplex", { d: pt.duplex === "full" ? (lang() === "en" ? "full" : "пун") : pt.duplex === "half" ? (lang() === "en" ? "half" : "полу") : pt.duplex }) : null, pt.up === false ? t("ui.port.down") : t("ui.port.up")].filter(Boolean).join(" · ");
    $("portUse").textContent = pt.use_pct !== null ? num(pt.use_pct, pt.use_pct < 10 ? 1 : 0) + " %" : "—";
    $("portMbps").textContent = t("live.port.of", { mbps: num(pt.mbps, 1), speed });
    const bar = $("portBar"); bar.style.width = Math.min(100, Math.max(0.5, pt.use_pct || 0)) + "%";
    bar.style.background = pt.use_pct >= 90 ? "#E0393E" : pt.use_pct >= 70 ? "#B7791F" : "#4F3FA8";
    const spark = S.ticks.slice(-300).map((x) => (x.dut_port ? x.dut_port.use_pct || 0 : 0));
    const mx = Math.max(1, ...spark);
    $("portSpark").setAttribute("points", spark.map((v, i) => `${(i * 300 / Math.max(1, spark.length - 1)).toFixed(1)},${(32 - v / mx * 26).toFixed(1)}`).join(" "));
    const errs = pt.errors || {}, nerr = Object.values(errs).reduce((a, b) => a + b, 0);
    const g = (k) => num(errs[k] || 0);
    $("portErr").textContent = nerr ? t("live.port.new_errors", { in: g("input_errors"), crc: g("crc"), drops: g("output_drops") }) : t("live.port.no_errors", { in: g("input_errors"), crc: g("crc"), drops: g("output_drops") });
    $("portErrLine").style.color = nerr ? "#B7791F" : "#1F8A5B"; $("portErrDot").style.background = nerr ? "#B7791F" : "#1F8A5B";
  }
  // generator health
  const gh = $("genHealth"); gh.innerHTML = "";
  const nodes = tk && tk.nodes && tk.nodes.length ? tk.nodes : S.cluster.map((n) => ({ node: n.node }));
  nodes.forEach((n) => {
    const cpu = n.cpu_pct;
    gh.append(el("span", { class: "mono", text: n.node }),
      el("span", { class: "bar" }, el("span", { class: "fill", style: `width:${Math.min(100, cpu || 0)}%;background:${cpu >= 90 ? "#E0393E" : cpu >= 70 ? "#B7791F" : "#4F3FA8"}` }), el("span", { class: "m70" }), el("span", { class: "m90" })),
      el("span", { class: "mono", text: cpu !== undefined && cpu !== null ? num(cpu) + " %" : "—" }),
      el("span", { class: "small", text: n.temp_c !== undefined && n.temp_c !== null ? num(n.temp_c) + " °C" : "" }));
  });
  renderRail(nodes);
  // v1.4 look: small figures along the bottom of the purple hero card
  const hs = $("heroStats"); hs.innerHTML = "";
  const ph = tk && tk.phase ? (S.runPhases[tk.phase.idx] ? phaseName(S.runPhases[tk.phase.idx]) : tk.phase.type) : "—";
  [[t("ui.routers.total"), total ? num(total) : "—"], [t("metric.routes_received", { pct: "" }).replace(/[:\s]+$/, "").trim().replace(/^./, (c) => c.toUpperCase()), tk && total ? num(100 * (tk.converged || 0) / total) + " %" : "—"],
   [t("chart.offered"), rates && rates.sent_s !== null ? num(rates.sent_s) + "/s" : "—"], [t("scenario.title"), ph]]
    .concat(tk && tk.dataplane && tk.dataplane.rx ? [[t("dp.live"), `${num(tk.dataplane.rx.l2_mbps, 1)} Mbit/s` +
      (tk.dataplane.loss_pct !== null && tk.dataplane.loss_pct !== undefined ? ` · ${num(tk.dataplane.loss_pct, 2)} %` : "")]] : [])
    .concat(tk && tk.load && tk.load.rx ? [[t("load.live"), `${num(tk.load.rx.l2_mbps, 1)} Mbit/s` +
      (tk.load.loss_pct !== null && tk.load.loss_pct !== undefined ? ` · ${num(tk.load.loss_pct, 2)} %` : "")]] : [])
    .forEach(([k, v]) => hs.append(el("span", {}, el("span", { class: "hs-k", text: k }), el("b", { text: v }))));
  // control-plane health (AC6)
  $("reserveLine").textContent = t("live.control_health.reserve", { cpu: "30 %", ram: num(4.8, 1) + " GB", bw: "20 Mbit/s" });
  const ch = tk && tk.controller;
  if (ch) {
    $("cpApi").textContent = num(ch.api_p95_ms) + " ms"; $("cpDelay").textContent = num(ch.ws_delay_ms / 1000, 1) + " s";
    const bad = ch.api_p95_ms > 500 || ch.ws_delay_ms > 2000 || ch.loop_lag_ms > 2000 || (ch.mem_available_mb !== null && ch.mem_available_mb < 4800);
    $("cpState").textContent = "● " + (bad ? t("ui.warn") : t("live.ok")); $("cpState").style.color = bad ? "#B7791F" : "#1F8A5B";
  }
  renderEvents();
}

// v1.4 look: right-hand rail, one round badge per node with a status dot (CPU against the 70 % / 90 % marks)
const RAIL_BG = ["#FFE3D6", "#DDF6FA", "#E6E1FA", "#FFF1C9", "#DDF5E8", "#FBE0EC"];
function renderRail(nodes) {
  const box = $("rail"); if (!box) return; box.innerHTML = "";
  (nodes || []).forEach((n, i) => {
    const cpu = n.cpu_pct, known = cpu !== undefined && cpu !== null;
    const dot = !known ? "#B9B9C9" : cpu >= 90 ? "#E5484D" : cpu >= 70 ? "#E2A100" : "#22A06B";
    box.append(el("span", { class: "rail-node", title: `${n.node}${known ? " · CPU " + num(cpu) + " %" : ""}`, style: `background:${RAIL_BG[i % 6]}` },
      el("span", { class: "mono", text: String(n.node || "").replace(/^\D+0*/, "").padStart(2, "0") }), el("span", { class: "rail-dot", style: `background:${dot}` })));
  });
}
async function refreshCluster() { try { S.cluster = (await get("/api/cluster")).nodes; } catch (e) { S.cluster = []; } }
function renderNodes() { renderNodeTable(S.cluster); }
async function idleHealth() {
  if (runActive() || $("app").hidden) return;
  try {
    const h = await get("/api/health");
    const ch = h.health;
    $("cpApi").textContent = num(ch.api_p95_ms) + " ms"; $("cpDelay").textContent = num(ch.ws_delay_ms / 1000, 1) + " s";
    const bad = h.violations && h.violations.length;
    $("cpState").textContent = "● " + (bad ? t("ui.warn") : t("live.ok")); $("cpState").style.color = bad ? "#B7791F" : "#1F8A5B";
  } catch (e) { /* login page will show */ }
}

// ------------------------------------------------------------------ wiring
function renderAll() { renderTrafficLive(); renderDut(); renderScenario(); renderRouters(); renderLive(); renderBadge(); renderNodes(); renderScheme(); renderHistory(); renderReport(); renderCompareIfOpen(); renderDutLogs(); renderAdvisor(); }

function wire() {
  window.addEventListener("hashchange", () => { route(); renderStrip(); });
  initScheme({ runActive: () => runActive(), changed: () => renderBadge() });
  initHistory({ duts: () => S.duts, rerun: (r) => {
    if (isTraffic(r)) {
      loadTrafficScenario(r.scenario); location.hash = "#traffic";
      addEvent({ t_ms: Date.now(), kind: "run", severity: "info", text: t("history.rerun.done", { id: r.id }) });
      return;
    }
    loadScenario(r.scenario, r.name);
    location.hash = "#benchmark";
    addEvent({ t_ms: Date.now(), kind: "run", severity: "info", text: t("history.rerun.done", { id: r.id }) });
  } });
  initReport({ phaseName: (p) => phaseName(p) });
  initTraffic({ S, pickDevice: (n) => pickDevice(n), loadRun: (id) => loadRun(id), renderAll: () => renderAll(), schemeActive: () => schemeActive() || advisorActive() });
  initAdvisor({ busy: () => runActive() || schemeActive(), changed: () => { renderTrafficLive(); renderBadge(); } });
  initDutLogs({ phaseName: (p) => phaseName(p) });
  initSettings({ busy: () => runActive() || schemeActive() || advisorActive(), dutsChanged: async (duts) => {
    S.duts = duts;
    if (S.device !== "custom") pickDevice(S.duts[S.device] ? S.device : (Object.keys(S.duts)[0] || "custom"));
    await loadScheme(S.duts, null);
    renderAll();
  } });
  initMrt({ onChange: applyMrt, seed: () => intOr("seed", 1) });
  $("device").addEventListener("change", (e) => pickDevice(e.target.value));
  $("snmpOn").addEventListener("change", renderSnmp);
  $("snmpTest").addEventListener("click", snmpTest);
  $("auth").addEventListener("change", renderDut);
  $("mrai").addEventListener("change", (e) => { S.mraiMode = e.target.value; renderDut(); });
  $("rTotal").addEventListener("input", splitLine);
  $("rPerNodeOn").addEventListener("change", () => renderPerNode(true));
  $("dpOn").addEventListener("change", renderDp);
  $("ldOn").addEventListener("change", renderLoad);
  $("ldSink").addEventListener("change", renderLoad);
  $("dutIp").addEventListener("input", () => { renderPerNode(false); renderPurpose(); });
  $("preset").addEventListener("change", (e) => { if (e.target.value !== "custom") { pickPreset(e.target.value); renderScenario(); } });
  $("addPhase").addEventListener("click", addPhase);
  $("delPhase").addEventListener("click", delPhase);
  $$("[data-dut]").forEach((b) => b.addEventListener("click", () => {
    if (b.dataset.dut === "preview" && !$("previewBox").hidden) { $("previewBox").hidden = true; b.setAttribute("aria-expanded", "false"); return; }
    dutButton(b.dataset.dut);
  }));
  $("copyCfg").addEventListener("click", () => { try { navigator.clipboard.writeText($("previewText").textContent); } catch (e) { /* not allowed */ } });
  $("dlCfg").addEventListener("click", () => {
    const a = el("a", { href: URL.createObjectURL(new Blob([$("previewText").textContent], { type: "text/plain" })), download: `tgen-${S.platform}.txt` });
    document.body.append(a); a.click(); a.remove();
  });
  $("startBtn").addEventListener("click", start);
  $("stopBtn").addEventListener("click", stop);
  $("logoutBtn").addEventListener("click", async () => { try { await post("/api/logout"); } catch (e) { /* ignore */ } sessionPw = null; showLogin(); });
  setInterval(() => { renderBadge(); }, 1000);
  setInterval(idleHealth, 5000);
  setInterval(pollRun, 2000);
  $("stripClose").addEventListener("click", () => { S.stripClosed = true; S.strip = null; renderStrip(); });
}

boot();
