// Advisor on the Traffic tab (P7f, docs/14): an offline RFC 2544 sweep. One or two traffic settings
// are varied; for every combination (profile) the controller searches the highest rate the DUT
// carries without loss. The advice comes from fixed rules on the measured throughputs; nothing
// leaves the lab.
import { t, num } from "./i18n.js";
import { get, post } from "./api.js";
import { trafficSpec, applyTraffic } from "./traffic.js";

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

const PARAMS = ["size", "flows", "mix", "addr", "dscp", "shape"];
const DEFAULTS = {
  size: "64, 128, 256, 512, 1024, 1518, imix", flows: "1, 16, 256, 10000", mix: "0/100/0, 100/0/0, 60/35/5",
  addr: "random, seq", dscp: "0, 46", shape: "constant, onoff:100/100",
};
const A = { doc: null, list: [], plan: null, planErr: "", timer: null, ctx: null, viewId: null };

export function advisorActive() { return !!(A.doc && A.doc.state === "running"); }
export function advisorDoc() { return A.doc; }

export function initAdvisor(ctx) {
  A.ctx = ctx;
  ["advP1", "advP2"].forEach((id, i) => {
    const s = $(id);
    if (i === 1) s.append(el("option", { value: "", "data-t": "advisor.dim.none", text: t("advisor.dim.none") }));
    PARAMS.forEach((p) => s.append(el("option", { value: p, "data-t": `advisor.param.${p}`, text: t(`advisor.param.${p}`) })));
    s.addEventListener("change", () => { const v = $(id === "advP1" ? "advV1" : "advV2"); v.value = DEFAULTS[s.value] || ""; dims(); schedulePlan(); });
  });
  $("advP1").value = "size"; $("advV1").value = DEFAULTS.size; $("advP2").value = "";
  ["advV1", "advV2", "advMax", "advMin", "advRes", "advLoss", "advTrial"].forEach((id) => $(id).addEventListener("input", schedulePlan));
  $("advStart").addEventListener("click", start);
  $("advStop").addEventListener("click", stopAdvisor);
  $("advApplyBest").addEventListener("click", () => { const d = shown(); if (d && d.best !== null && d.best !== undefined) apply(d, d.best); });
  $("advPick").addEventListener("change", async (e) => { A.viewId = e.target.value || null; await view(); });
  $("advUseForm").addEventListener("click", () => { useFormRate(); schedulePlan(); });
  dims();
}

export async function loadAdvisor(health) {
  try { A.list = await get("/api/advisor"); } catch (e) { A.list = []; }
  try {
    const id = health && health.advisor ? health.advisor.id : (A.list[0] || {}).id;
    A.doc = id ? await get(`/api/advisor/${id}`) : null;
  } catch (e) { A.doc = null; }
  useFormRate();
  schedulePlan();
  renderAdvisor();
}

export function onAdvisorMessage(m) {
  const fresh = !A.doc || A.doc.id !== m.sweep.id;
  A.doc = m.sweep;
  if (fresh) { A.viewId = null; get("/api/advisor").then((l) => { A.list = l; renderAdvisor(); }).catch(() => {}); }
  renderAdvisor();
}

export async function stopAdvisor() {
  if (!advisorActive()) return;
  try { await post(`/api/advisor/${A.doc.id}/stop`); } catch (e) { $("advErr").textContent = e.message; }
}

function useFormRate() {
  try { const s = trafficSpec(); if (s.rate_mbps) $("advMax").value = s.rate_mbps; } catch (e) { /* the form has an invalid field */ }
}

function dims() {
  const out = [];
  [["advP1", "advV1"], ["advP2", "advV2"]].forEach(([p, v]) => {
    $(v).hidden = !$(p).value;
    if ($(p).value) out.push({ param: $(p).value, values: $(v).value.split(",").map((x) => x.trim()).filter(Boolean) });
  });
  return out;
}

function search() {
  const n = (id) => { const v = Number($(id).value); if ($(id).value.trim() === "" || !Number.isFinite(v)) throw new Error(t("common.invalid") + ": " + t($(id).closest(".field").querySelector("[data-t]").dataset.t)); return v; };
  return { max_mbps: n("advMax"), min_mbps: n("advMin"), resolution_pct: n("advRes"), loss_pct: n("advLoss"), trial_s: n("advTrial"), ramp_s: 2, pause_s: 2 };
}

function request() {
  const base = trafficSpec();
  return { name: ($("trName").value.trim() || "traffic") + " advisor", base, dims: dims(), search: search() };
}

function schedulePlan() {
  clearTimeout(A.timer);
  A.timer = setTimeout(async () => {
    try { A.plan = await post("/api/advisor/plan", request()); A.planErr = ""; } catch (e) { A.plan = null; A.planErr = e.message; }
    renderSetup();
  }, 350);
}

async function start() {
  $("advErr").textContent = "";
  let body;
  try { body = request(); } catch (e) { $("advErr").textContent = e.message; return; }
  $("advStart").disabled = true;
  try { const r = await post("/api/advisor", body); A.viewId = null; A.doc = await get(`/api/advisor/${r.id}`); A.list = await get("/api/advisor"); }
  catch (e) { $("advErr").textContent = e.status === 409 ? t("advisor.busy", { why: e.message }) : e.message; }
  renderAdvisor();
  if (A.ctx) A.ctx.changed();
}

async function view() {
  if (A.viewId && (!A.doc || A.doc.id !== A.viewId)) {
    try { A.view = await get(`/api/advisor/${A.viewId}`); } catch (e) { A.view = null; }
  } else A.view = null;
  renderAdvisor();
}
function shown() { return A.viewId && A.view && A.view.id === A.viewId ? A.view : A.doc; }

/** a profile into the Traffic form: the sweep's base settings, the profile's values, its throughput as the rate */
function apply(d, i) {
  const p = d.profiles[i];
  const tr = { ...d.base, rate_kpps: null, rate_mbps: Math.max(1, Math.floor(p.throughput_mbps || d.search.min_mbps)) };
  for (const [k, v] of Object.entries(p.values)) {
    if (k === "size") tr.size = v.toLowerCase() === "imix" ? "imix" : v.replace(/\s/g, "");
    else if (k === "flows" || k === "dscp") tr[k] = Number(v);
    else if (k === "mix") tr.mix = v.split("/").map(Number);
    else tr[k] = v;
  }
  applyTraffic({ name: `${d.name} P${i + 1}`, traffic: tr });
  $("advMsg").textContent = t("advisor.applied", { p: plabel(p), mbps: num(tr.rate_mbps) });
}

// ------------------------------------------------------------------ render
export function renderAdvisor() {
  if (!$("advBox")) return;
  renderSetup(); renderResults();
}

function busy() { return advisorActive() || !!(A.ctx && A.ctx.busy()); }

function renderSetup() {
  const b = busy();
  $$("#advSetup :is(input,select,button)").forEach((x) => { x.disabled = b; });
  $("advStart").disabled = b || !A.plan;
  $("advStop").disabled = !advisorActive();
  const pl = $("advPlan");
  if (A.plan) pl.textContent = t("advisor.plan", { n: num(A.plan.profiles.length), trials: num(A.plan.trials_max), min: num(Math.ceil(A.plan.estimate_s / 60)) });
  else pl.textContent = A.planErr;
  pl.className = "small" + (A.plan ? "" : " bad");
  const pick = $("advPick"), cur = A.viewId || "";
  pick.innerHTML = "";
  pick.append(el("option", { value: "", text: t("advisor.latest") }));
  A.list.forEach((x) => pick.append(el("option", { value: x.id, text: `${x.id} · ${(x.dims || []).map((p) => t(`advisor.param.${p}`)).join(" × ")} · ${t(stateKey(x.state))}` })));
  pick.value = cur;
}
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const stateKey = (s) => ({ running: "state.running", done: "state.done", failed: "state.error", stopped: "ui.stopped" }[s] || "state.idle");

/** a profile's name in the page's language: "Packet size 64 · Flows per node 1000" */
function plabel(p) { return Object.entries(p.values).map(([k, v]) => `${t(`advisor.param.${k}`)} ${v}`).join(" · "); }

function renderResults() {
  const d = shown(), st = $("advState"), body = $("advRows"), adv = $("advAdvice");
  body.innerHTML = ""; adv.innerHTML = "";
  $("advApplyBest").disabled = !d || d.best === null || d.best === undefined || !(d.profiles[d.best] || {}).throughput_mbps || busy();
  if (!d) { st.textContent = t("advisor.none_yet"); $("advResults").hidden = true; return; }
  $("advResults").hidden = false;
  const n = d.profiles.length;
  if (d.state === "running") {
    const c = d.current, p = c ? d.profiles[c.profile] : null;
    st.textContent = t("advisor.running", { id: d.id, i: c ? c.profile + 1 : 1, n, p: p ? plabel(p) : "…", rate: c ? num(c.rate_mbps, 1) : "…", min: num(Math.ceil((d.remaining_s || 0) / 60)) });
  } else st.textContent = t(`advisor.ended.${d.state}`, { id: d.id, error: d.error || "" });
  const top = d.search.max_mbps;
  d.profiles.forEach((p, i) => {
    const best = i === d.best && n > 1, worst = i === d.worst && n > 1 && d.best !== d.worst;
    const tp = p.throughput_mbps;
    const flags = [];
    if (p.at_top) flags.push(t("advisor.flag.top"));
    if (p.gen_limited) flags.push(t("advisor.flag.gen"));
    if (p.sink_limited) flags.push(t("advisor.flag.sink"));
    if ((p.errors || []).length) flags.push(p.errors[0]);
    const state = p.state === "running" ? t("advisor.p.running", { k: p.trials.length }) : t(`advisor.p.${p.state}`);
    const lat = p.p50_us !== undefined && p.p50_us !== null ? `${num(p.p50_us)} / ${num(p.p99_us)}` : "—";
    body.append(el("tr", { style: best ? "background:#E3F5EC" : worst ? "background:#FFF6E5" : "" },
      el("td", { class: "td mono", text: `P${i + 1}` }),
      el("td", { class: "td", text: plabel(p) }, best ? el("b", { class: "ok", text: " · " + t("advisor.best") }) : null, worst ? el("b", { class: "warn", text: " · " + t("advisor.worst") }) : null),
      el("td", { class: "td mono", text: tp === null || tp === undefined ? "—" : (p.at_top ? "≥ " : "") + num(tp, 1) }),
      el("td", { class: "td mono", text: tp ? num(100 * tp / top, 0) + " %" : "—" }),
      el("td", { class: "td mono", text: p.l2_mbps ? num(p.l2_mbps, 1) : "—" }),
      el("td", { class: "td mono", text: p.kpps ? num(p.kpps, 1) : "—" }),
      el("td", { class: "td mono", text: lat }),
      el("td", { class: "td mono", text: num(p.trials.length) }),
      el("td", { class: "td small", style: "white-space:normal;min-width:160px", text: [state, ...flags].join(" · ") }),
      el("td", { class: "td" }, tp ? el("button", { class: "btn btn-sm", type: "button", text: t("common.apply"), disabled: busy(), onclick: () => apply(d, i) }) : null)));
  });
  (d.advice || []).forEach((a) => {
    const v = { ...a.v };
    ["mbps", "kpps"].forEach((k) => { if (typeof v[k] === "number") v[k] = num(v[k], 1); });
    if (typeof v.floor === "number") v.floor = num(v.floor, 1);
    if (a.i) v.p = a.i.map((j) => plabel(d.profiles[j])).join(", ");
    adv.append(el("li", { text: t(`advisor.advice.${a.k}`, v) }));
  });
}
