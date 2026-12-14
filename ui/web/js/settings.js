// Nodes & settings tab (P3c-3, S1, S3, S6).
import { t, num, onChange } from "./i18n.js";
import { get, post, api, del } from "./api.js";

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

const G = { nodes: [], limits: null, defaults: null, ctx: null, inv: {}, duts: {}, file: "", editing: null };

export function initSettings(ctx) {
  G.ctx = ctx;
  $("nodesRefresh").addEventListener("click", loadSettings);
  $("limSave").addEventListener("click", saveLimits);
  $("limDefaults").addEventListener("click", () => { if (G.defaults) fillLimits(G.defaults); });
  $("pwForm").addEventListener("submit", changePassword);
  $("stoSave").addEventListener("click", () => saveLimits("stoMsg"));
  $("stoPrune").addEventListener("click", pruneNow);
  $("invAdd").addEventListener("click", () => openDevice(null));
  $("invCancel").addEventListener("click", () => $("invDialog").close());
  $("invSave").addEventListener("click", saveDevice);
  $("invName").addEventListener("input", pwHint);
  onChange(() => { renderInventory(); pwHint(); });
}

const gb = (b) => num((b || 0) / 1e9, 2) + " GB";

async function loadStorage() {
  try {
    const u = await get("/api/settings/storage");
    $("stoUsage").textContent = t("settings.storage.usage", { runs: num(u.runs), pinned: num(u.runs_pinned), rb: gb(u.runs_bytes),
      mrt: num(u.mrt), mb: gb(u.mrt_bytes), db: gb(u.db_bytes), free: gb(u.disk_free), total: gb(u.disk_total) });
  } catch (e) { $("stoUsage").textContent = ""; }
}

async function pruneNow() {
  const m = $("stoMsg"); m.className = "small";
  if (!window.confirm(t("settings.prune.confirm"))) return;
  try { const r = await post("/api/settings/storage/prune"); m.textContent = t("settings.prune.done", { runs: r.runs.length, mrt: r.mrt.length, freed: gb(r.freed) }); m.classList.add("ok"); loadStorage(); }
  catch (e) { m.textContent = e.status === 409 ? t("settings.restart.busy") : e.message; m.classList.add("bad"); }
}

export async function loadSettings() {
  try { G.nodes = (await get("/api/cluster")).nodes; } catch (e) { G.nodes = []; }
  try { const l = await get("/api/settings/limits"); G.limits = l.limits; G.defaults = l.defaults; fillLimits(G.limits); } catch (e) { /* login */ }
  renderNodes();
  loadStorage();
  loadInventory();
  try {   // P7c: software versions other than the tested ones
    const h = await get("/api/health"); const w = h.version_warnings || [];
    $("verWarn").hidden = !w.length; $("verWarn").textContent = w.length ? t("settings.version_warn", { list: w.join("; ") }) : "";
  } catch (e) { /* ignore */ }
}

export function renderNodes(nodes) {
  if (nodes) G.nodes = nodes;
  const b = $("nodesBody"); if (!b) return;
  b.innerHTML = "";
  G.nodes.forEach((n) => {
    const h = n.host || {}, l = h.link || {};
    const link = l.speed_mbps ? `${num(l.speed_mbps)} Mb/s${l.duplex ? " · " + l.duplex : ""}${l.state && l.state !== "up" ? " · " + l.state : ""}` : (l.state || "—");
    const eee = l.eee === true ? el("span", { class: "warn", style: "font-weight:600", text: t("common.on") + " ⚠" }) : l.eee === false ? el("span", { class: "ok", text: t("common.off") }) : "—";
    const ram = h.mem_total_mb ? `${num(h.mem_avail_mb / 1024, 1)} / ${num(h.mem_total_mb / 1024, 1)} GB` : "—";
    b.append(el("tr", {},
      el("td", { class: "td mono", text: n.node }),
      el("td", { class: "td " + (n.reachable ? "ok" : "bad"), title: n.error || null, text: n.reachable ? t("common.yes") : t("common.no") }),
      el("td", { class: "td mono", text: n.version || "—" }),
      el("td", { class: "td", text: n.state || "—" }),
      el("td", { class: "td mono", text: link }),
      el("td", { class: "td" }, eee),
      el("td", { class: "td mono", text: h.cpu_pct !== undefined ? num(h.cpu_pct, 0) + " %" + (n.cores ? ` · ${n.cores}c` : "") : "—" }),
      el("td", { class: "td mono", text: ram }),
      el("td", { class: "td mono", text: h.temp_c !== undefined && h.temp_c !== null ? num(h.temp_c, 1) + " °C" : "—" }),
      el("td", { class: "td mono", text: n.clock_offset_ms !== undefined ? num(n.clock_offset_ms) + " ms" : "—" }),
      el("td", { class: "td" }, el("button", { class: "btn btn-sm", type: "button", text: t("settings.restart_agent"), disabled: !n.reachable || G.ctx.busy() || null,
        onclick: () => restart(n.node) }))));
  });
}

async function restart(node) {
  if (!window.confirm(t("settings.restart.confirm", { node }))) return;
  const m = $("nodesMsg");
  try { await post(`/api/nodes/${node}/restart`); m.textContent = t("settings.restart.done", { node }); setTimeout(loadSettings, 4000); }
  catch (e) { m.textContent = e.status === 409 ? t("settings.restart.busy") : e.message; }
}

function fillLimits(l) {
  $("limRouters").value = l.max_routers; $("limPrefixes").value = l.max_prefixes_total; $("limDuration").value = l.max_duration_s;
  $("limRate").value = l.max_rate_mbps; $("limAllow").value = (l.subnet_allow || []).join(", ");
  $("limMrtEx").value = (l.mrt_exclude || []).join(", "); $("limMrtHw").checked = !!l.mrt_on_hardware;
  $("keepRuns").value = l.keep_runs ?? 0; $("keepGb").value = l.keep_runs_gb ?? 10; $("keepMrt").value = l.keep_mrt ?? 5;
  $("limMsg").textContent = ""; $("stoMsg").textContent = "";
}

async function saveLimits(msgId = "limMsg") {
  const n = (id) => Number($(id).value.replace(/\s/g, ""));
  const body = { max_routers: n("limRouters"), max_prefixes_total: n("limPrefixes"), max_duration_s: n("limDuration"), max_rate_mbps: n("limRate"),
    subnet_allow: $("limAllow").value.split(",").map((x) => x.trim()).filter(Boolean),
    mrt_exclude: $("limMrtEx").value.split(",").map((x) => x.trim()).filter(Boolean), mrt_on_hardware: $("limMrtHw").checked,
    keep_runs: n("keepRuns"), keep_runs_gb: Number($("keepGb").value.replace(",", ".")), keep_mrt: n("keepMrt") };
  const m = $(typeof msgId === "string" ? msgId : "limMsg"); m.className = "small";
  try { const r = await api("PUT", "/api/settings/limits", body); G.limits = r.limits; fillLimits(r.limits); loadStorage(); m.textContent = t("settings.saved"); m.classList.add("ok"); }
  catch (e) { m.textContent = e.status === 409 ? t("settings.restart.busy") : e.message; m.classList.add("bad"); }
}

async function changePassword(ev) {
  ev.preventDefault();
  const m = $("pwMsg"); m.className = "small";
  if ($("pwNew").value !== $("pwNew2").value) { m.textContent = t("settings.pw.differ"); m.classList.add("bad"); return; }
  try {
    await post("/api/password", { current: $("pwCur").value, new: $("pwNew").value });
    ["pwCur", "pwNew", "pwNew2"].forEach((id) => { $(id).value = ""; });
    m.textContent = t("settings.pw.done"); m.classList.add("ok");
  } catch (e) { m.textContent = e.status === 403 ? t("settings.pw.wrong") : e.message; m.classList.add("bad"); }
}

// ------------------------------------------------------------------ devices under test (DUT table)
const ADAPTER_T = { mikrotik: "dut.platform.mikrotik", cisco: "dut.platform.cisco", "bird-ssh": "dut.platform.bird", frr: "dutinv.adapter.frr", quagga: "dutinv.adapter.quagga" };
const envName = (n) => "TGEN_DUT_PASSWORD_" + n.replace(/[^A-Za-z0-9]/g, "_").toUpperCase();

async function loadInventory() {
  try {
    const [inv, duts] = await Promise.all([get("/api/inventory"), get("/api/duts")]);
    G.inv = inv.devices; G.file = inv.file; G.duts = duts;
    $("invMsg").textContent = "";
  } catch (e) { $("invMsg").textContent = e.message; $("invMsg").className = "small bad"; }
  renderInventory();
}

function renderInventory() {
  const b = $("invBody"); if (!b) return;
  b.innerHTML = "";
  const names = Object.keys(G.inv);
  if (!names.length) b.append(el("tr", {}, el("td", { class: "td small", colspan: "12", text: t("dutinv.empty") })));
  names.forEach((n) => {
    const d = G.inv[n], full = G.duts[n] || {};
    const link = d.link_mbps || 1000;
    const busy = G.ctx.busy();
    b.append(el("tr", {},
      el("td", { class: "td mono", style: "font-weight:600", text: n }),
      el("td", { class: "td", text: d.label || "—" }),
      el("td", { class: "td", text: t(ADAPTER_T[d.adapter] || d.adapter) }),
      el("td", { class: "td mono", text: d.peer_ip }),
      el("td", { class: "td mono", text: (d.ssh_host || d.peer_ip) + (d.ssh_port && d.ssh_port !== 22 ? ":" + d.ssh_port : "") }),
      el("td", { class: "td mono", text: d.user || "—" }),
      el("td", { class: "td mono", text: String(d.asn || 64500) }),
      el("td", { class: "td", text: t("dut.role." + (d.role || "router")) }),
      el("td", { class: "td mono", text: link >= 1000 ? `${num(link / 1000, link % 1000 ? 1 : 0)} Gb/s` : `${num(link)} Mb/s` }),
      el("td", { class: "td mono", text: d.max_routes ? num(d.max_routes) : "—" }),
      el("td", { class: "td " + (full.password_set ? "ok" : ""), title: envName(n), text: full.password_set ? t("dutinv.pw.set") : t("dutinv.pw.unset") }),
      el("td", { class: "td" }, el("div", { style: "display:flex;gap:6px" },
        el("button", { class: "btn btn-sm", type: "button", text: t("dutinv.edit"), disabled: busy || null, onclick: () => openDevice(n) }),
        el("button", { class: "btn btn-sm", type: "button", text: t("dutinv.delete"), disabled: busy || null, onclick: () => removeDevice(n) })))));
  });
  $("invAdd").disabled = G.ctx.busy();
  $("invFile").textContent = G.file ? t("dutinv.file", { file: G.file }) : "";
}

const v = (id) => $(id).value.trim();
const setv = (id, x) => { $(id).value = x === undefined || x === null ? "" : String(x); };

function pwHint() { const n = v("invName"); $("invPwHint").textContent = n ? t("dutinv.pw.hint", { env: envName(n) }) : ""; }

function openDevice(name) {
  G.editing = name;
  const d = name ? G.inv[name] : { adapter: "cisco", role: "router" };
  $("invDh").textContent = name ? t("dutinv.dlg.edit", { name }) : t("dutinv.dlg.add");
  setv("invName", name || ""); setv("invLabel", d.label); $("invAdapter").value = d.adapter || "cisco";
  setv("invPeer", d.peer_ip); setv("invAsn", d.asn); $("invRole").value = d.role || "router";
  setv("invSsh", d.ssh_host); setv("invSshPort", d.ssh_port); setv("invUser", d.user); setv("invIface", d.interface);
  $("invLegacy").checked = !!d.ssh_legacy;
  setv("invLink", d.link_mbps); setv("invMaxRoutes", d.max_routes); setv("invGuard", d.min_free_mem_pct);
  setv("invMrai", d.mrai_s); setv("invDevMrai", d.device_mrai_s);
  $("invSnmp").checked = !!d.snmp; setv("invSnmpHost", d.snmp_host); setv("invSnmpPort", d.snmp_port);
  const sm = d.smoke || {}, se = d.series || {}, sc = d.scale || {};
  setv("invSmR", sm.routers); setv("invSmP", sm.prefixes); setv("invSeR", se.routers); setv("invSeP", se.prefixes);
  setv("invRates", (se.rates || []).join(", "));
  const mr = se.mrai || ["default"];
  $("invSerDef").checked = mr.includes("default"); $("invSerZero").checked = mr.some((x) => x !== "default");
  setv("invScale", (sc.steps || []).map((s) => `${s[0]}x${s[1]}`).join(", "));
  $("invErr").hidden = true;
  pwHint();
  $("invDialog").showModal();
  $("invName").focus();
}

class FormError extends Error {}

/** FastAPI's 422 list -> "field: message; ..." */
function apiMsg(m) {
  try {
    const d = JSON.parse(m);
    if (Array.isArray(d)) return d.map((x) => `${(x.loc || []).filter((l) => l !== "body").join(".")}: ${x.msg}`).join("; ");
  } catch (e) { /* plain text */ }
  return m;
}

function readForm() {
  const numOr = (id, int = true) => {
    const s = v(id).replace(/\s/g, "").replace(",", ".");
    if (!s) return undefined;
    const x = Number(s);
    if (!Number.isFinite(x) || (int && !Number.isInteger(x))) { $(id).focus(); throw new FormError(t("common.invalid")); }
    return x;
  };
  const pair = (a, b) => {
    const r = numOr(a), p = numOr(b);
    if ((r === undefined) !== (p === undefined)) { $(a).focus(); throw new FormError(t("dutinv.bad_pair")); }
    return r === undefined ? undefined : { routers: r, prefixes: p };
  };
  const body = { name: v("invName"), adapter: $("invAdapter").value, peer_ip: v("invPeer"), role: $("invRole").value,
    label: v("invLabel") || undefined, asn: numOr("invAsn"), ssh_host: v("invSsh") || undefined, ssh_port: numOr("invSshPort"),
    user: v("invUser") || undefined, interface: v("invIface") || undefined, ssh_legacy: $("invLegacy").checked,
    link_mbps: numOr("invLink"), max_routes: numOr("invMaxRoutes"), min_free_mem_pct: numOr("invGuard", false),
    mrai_s: numOr("invMrai", false), device_mrai_s: numOr("invDevMrai", false),
    snmp: $("invSnmp").checked, snmp_host: v("invSnmpHost") || undefined, snmp_port: numOr("invSnmpPort"),
    smoke: pair("invSmR", "invSmP") };
  if (!body.name) { $("invName").focus(); throw new FormError(t("common.required") + ": " + t("dutinv.name")); }
  if (!body.peer_ip) { $("invPeer").focus(); throw new FormError(t("common.required") + ": " + t("dutinv.peer_ip")); }
  const ser = pair("invSeR", "invSeP");
  const rates = v("invRates").split(/[,;\s]+/).filter(Boolean).map((x) => Number(x.replace(",", ".")));
  if (rates.some((x) => !Number.isFinite(x) || x <= 0)) { $("invRates").focus(); throw new FormError(t("common.invalid")); }
  const mrai = [...($("invSerDef").checked ? ["default"] : []), ...($("invSerZero").checked ? [0] : [])];
  if (ser || rates.length) {
    if (!ser || !rates.length) { $(ser ? "invRates" : "invSeR").focus(); throw new FormError(t("dutinv.bad_pair")); }
    body.series = { ...ser, rates, mrai: mrai.length ? mrai : ["default"] };
  }
  const steps = v("invScale").split(/[,;]+/).map((x) => x.trim()).filter(Boolean).map((x) => {
    const m = /^(\d+)\s*[x×*]\s*(\d+)$/i.exec(x);
    if (!m) { $("invScale").focus(); throw new FormError(t("dutinv.bad_scale")); }
    return [Number(m[1]), Number(m[2])];
  });
  if (steps.length) body.scale = { steps };
  for (const k of Object.keys(body)) if (body[k] === undefined) delete body[k];
  return body;
}

async function saveDevice() {
  const err = $("invErr"); err.hidden = true;
  let body;
  try { body = readForm(); } catch (e) { if (!(e instanceof FormError)) throw e; err.textContent = e.message; err.hidden = false; return; }
  try {
    const r = G.editing ? await api("PUT", `/api/inventory/${encodeURIComponent(G.editing)}`, body) : await post("/api/inventory", body);
    G.inv = r.devices;
    $("invDialog").close();
    done(t("dutinv.saved", { name: body.name }));
  } catch (e) {
    err.textContent = e.status === 409 && /active/.test(e.message) ? t("settings.restart.busy") : apiMsg(e.message);
    err.hidden = false;
  }
}

async function removeDevice(name) {
  if (!window.confirm(t("dutinv.delete.confirm", { name }))) return;
  try { const r = await del(`/api/inventory/${encodeURIComponent(name)}`); G.inv = r.devices; done(t("dutinv.removed", { name })); }
  catch (e) { const m = $("invMsg"); m.className = "small bad"; m.textContent = e.status === 409 ? t("settings.restart.busy") : e.message; }
}

async function done(msg) {
  try { G.duts = await get("/api/duts"); } catch (e) { /* ignore */ }
  renderInventory();
  const m = $("invMsg"); m.className = "small ok"; m.textContent = msg;
  if (G.ctx.dutsChanged) G.ctx.dutsChanged(G.duts);
}
