// SPDX-License-Identifier: MIT
// P6f (D4, doc 11 §2.6): "Import MRT…" in the routers section. Upload or download a RIB dump,
// pick N peers, preview the prefixes per router, and use them instead of generated prefixes.
import { t, num } from "./i18n.js";
import { api, get, post } from "./api.js";

const $ = (id) => document.getElementById(id);
const M = { list: [], cur: null, src: null, info: null, preview: null, poll: null, onChange: () => {}, seed: () => 1 };

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "text") e.textContent = v; else if (k === "class") e.className = v; else e.setAttribute(k, v);
  }
  kids.forEach((k) => k && e.append(k));
  return e;
}

export function mrtSource() { return M.src; }

/** From a loaded scenario (rerun, history): routers.mrt or null. */
export async function setMrtSource(src) {
  M.src = src || null; M.info = null;
  if (src) {
    try { const m = await get(`/api/mrt/${src.id}`); M.info = { name: m.name, imported: null }; }
    catch (e) { M.info = { name: src.id, missing: true }; }
  }
  renderLine(); M.onChange();
}

export function initMrt(ctx) {
  M.onChange = ctx.onChange || M.onChange;
  M.seed = ctx.seed || M.seed;
  $("mrtBtn").addEventListener("click", open);
  $("mrtPick").addEventListener("change", () => load($("mrtPick").value));
  $("mrtFile").addEventListener("change", upload);
  $("mrtFetch").addEventListener("click", fetchUrl);
  $("mrtDel").addEventListener("click", del);
  $("mrtTop").addEventListener("click", () => { checkTop(); renderPeers(); });
  $("mrtPreview").addEventListener("click", preview);
  $("mrtUse").addEventListener("click", use);
  $("mrtDialog").addEventListener("close", () => { clearTimeout(M.poll); M.poll = null; });
  renderLine();
}

function err(msg) { const e = $("mrtErr"); e.hidden = !msg; e.textContent = msg || ""; }

async function open() {
  err(""); M.preview = null;
  $("mrtDialog").showModal();
  await refreshList(M.src ? M.src.id : null);
}

async function refreshList(pick) {
  try { M.list = (await get("/api/mrt")).imports; } catch (e) { err(e.message); return; }
  const s = $("mrtPick"); s.innerHTML = "";
  if (!M.list.length) s.append(el("option", { value: "", text: t("mrt.none") }));
  M.list.forEach((m) => s.append(el("option", { value: m.id, text: `${m.name} · ${stateText(m)}` })));
  const id = pick && M.list.some((m) => m.id === pick) ? pick : (M.list.find((m) => m.state === "ready") || M.list[0] || {}).id;
  s.value = id || "";
  $("mrtDel").disabled = !id;
  if (id) await load(id); else { M.cur = null; render(); }
}

function stateText(m) {
  if (m.state === "ready") return t("mrt.state.ready", { n: num(m.v4_prefixes), peers: num(m.peer_count) });
  if (m.state === "error") return t("mrt.state.error");
  return t("mrt.state." + m.state, { pct: num((m.progress || 0) * 100) });
}

async function load(id) {
  clearTimeout(M.poll); M.poll = null; err("");
  if (!id) { M.cur = null; render(); return; }
  try { M.cur = await get(`/api/mrt/${id}`); } catch (e) { err(e.message); return; }
  M.preview = null;
  if (M.cur.state === "ready") {
    const same = M.src && M.src.id === id;
    M.checked = same ? [...M.src.peers] : null;
    if (same) { setv("mrtMax", M.src.max_total || ""); setv("mrtPer", M.src.max_per_router || 200000); setv("mrtN", M.src.peers.length); }
    if (!M.checked) checkTop();
  } else if (M.cur.state !== "error") {
    M.poll = setTimeout(() => load(id), 2000);
  }
  render();
  const opt = [...$("mrtPick").options].find((o) => o.value === id);
  if (opt) opt.textContent = `${M.cur.name} · ${stateText(briefOf(M.cur))}`;
}

function briefOf(m) { return { state: m.state, progress: m.progress, v4_prefixes: m.info ? m.info.v4_prefixes : 0, peer_count: m.info ? m.info.peers.length : 0 }; }
function setv(id, v) { $(id).value = v; }
function peersByV4() { return [...M.cur.info.peers].filter((p) => p.v4 > 0).sort((a, b) => b.v4 - a.v4 || a.i - b.i); }

function checkTop() {
  const n = Math.max(1, Math.min(600, Math.floor(Number($("mrtN").value) || 12)));
  M.checked = peersByV4().slice(0, n).map((p) => p.i);
  M.preview = null;
}

function render() {
  const m = M.cur, ready = !!(m && m.state === "ready");
  $("mrtReady").hidden = !ready;
  $("mrtPreview").disabled = !ready; $("mrtUse").disabled = !ready;
  const st = $("mrtState");
  if (!m) st.textContent = t("mrt.empty");
  else if (m.state === "error") { st.textContent = ""; err(m.error); }
  else if (!ready) st.textContent = t("mrt.state." + m.state, { pct: num((m.progress || 0) * 100) }) + (m.size ? ` · ${num(m.size / 1e6, 1)} MB` : "");
  else st.textContent = "";
  if (!ready) return;
  const i = m.info, when = i.time ? new Date(i.time * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC" : "—";
  $("mrtInfo").textContent = t("mrt.info", { format: i.format, collector: i.collector || "—", view: i.view || "—", time: when,
    v4: num(i.v4_prefixes), v6: num(i.v6_prefixes), peers: num(i.peers.length), full: num(i.peers.filter((p) => p.full).length) });
  renderPeers();
}

function routerOrder() {   // the chosen peers in table order = R01, R02, ...
  const set = new Set(M.checked || []);
  return peersByV4().filter((p) => set.has(p.i)).map((p) => p.i);
}

function renderPeers() {
  const body = $("mrtPeers"); body.innerHTML = "";
  const order = routerOrder(), pos = new Map(order.map((p, k) => [p, k]));
  const counts = M.preview ? new Map(M.preview.peers.map((p, k) => [p, M.preview.counts[k]])) : null;
  peersByV4().forEach((p) => {
    const cb = el("input", { type: "checkbox", "aria-label": `${p.ip} AS${p.asn}` });
    cb.checked = pos.has(p.i);
    cb.addEventListener("change", () => {
      const s = new Set(M.checked || []); if (cb.checked) s.add(p.i); else s.delete(p.i);
      M.checked = [...s]; M.preview = null; $("mrtN").value = s.size; renderPeers();
    });
    const k = pos.get(p.i);
    body.append(el("tr", {},
      el("td", { class: "td" }, cb),
      el("td", { class: "td mono", text: p.ip }),
      el("td", { class: "td mono", text: "AS" + p.asn }),
      el("td", { class: "td mono", text: num(p.v4) + (p.full ? " · " + t("mrt.full") : "") }),
      el("td", { class: "td mono", text: k === undefined ? "" : `R${String(k + 1).padStart(2, "0")}` }),
      el("td", { class: "td mono", text: counts && counts.has(p.i) ? num(counts.get(p.i)) : "" })));
  });
  const n = order.length;
  if (!M.preview) { $("mrtSum").textContent = n ? t("mrt.sum.pick", { n: num(n) }) : t("mrt.sum.none"); return; }
  const s = M.preview.stats;
  $("mrtSum").textContent = t("mrt.sum", { n: num(s.imported), r: num(n), dup: num(s.duplicates), lab: num(s.excluded),
    short: num(s.short), cap: num(s.sampled_out + s.over_router_cap), mb: num(s.memory_mb, 1), limit: num(M.preview.cap) });
}

function sourceFromForm() {
  const peers = routerOrder();
  if (!peers.length) throw new Error(t("mrt.sum.none"));
  const mx = Math.floor(Number($("mrtMax").value.replace(/\s/g, "")) || 0);
  const per = Math.floor(Number($("mrtPer").value.replace(/\s/g, "")) || 200000);
  return { id: M.cur.id, peers, max_total: mx > 0 ? mx : null, max_per_router: Math.min(200000, Math.max(1, per)) };
}

async function preview() {
  err("");
  let src;
  try { src = sourceFromForm(); } catch (e) { err(e.message); return null; }
  const b = $("mrtPreview"); b.disabled = true; $("mrtSum").textContent = t("mrt.previewing");
  try { M.preview = await post(`/api/mrt/${src.id}/preview`, { ...src, seed: M.seed() }); renderPeers(); return src; }
  catch (e) { err(e.message); renderPeers(); return null; }
  finally { b.disabled = false; }
}

async function use() {
  const src = await preview();
  if (!src || !M.preview) return;
  if (!M.preview.stats.imported) { err(t("mrt.sum.empty")); return; }
  M.src = src;
  M.info = { name: M.cur.name, imported: M.preview.stats.imported };
  $("mrtDialog").close();
  renderLine(); M.onChange();
}

export function meanPerRouter() {
  return M.src && M.info && M.info.imported ? Math.max(1, Math.round(M.info.imported / M.src.peers.length)) : null;
}

function renderLine() {
  const line = $("mrtLine"); line.innerHTML = ""; line.hidden = !M.src;
  if (!M.src) return;
  const i = M.info || {};
  line.append(el("span", { class: "badge run", text: t("mrt.line", { name: i.name || M.src.id, n: num(M.src.peers.length) })
    + (i.imported ? " · " + t("mrt.line.prefixes", { n: num(i.imported) }) : "") }));
  if (i.missing) line.append(el("span", { class: "bad", text: t("mrt.missing") }));
  const off = el("button", { class: "btn btn-sm", type: "button", text: t("mrt.off") });
  off.addEventListener("click", () => { M.src = null; M.info = null; renderLine(); M.onChange(); });
  line.append(off);
}

function upload() {
  const f = $("mrtFile").files[0]; $("mrtFile").value = "";
  if (!f) return;
  err("");
  const st = $("mrtState");
  const x = new XMLHttpRequest();
  x.open("POST", `/api/mrt?name=${encodeURIComponent(f.name)}`);
  x.withCredentials = true;
  x.upload.onprogress = (e) => { if (e.lengthComputable) st.textContent = t("mrt.state.uploading", { pct: num(e.loaded / e.total * 100) }); };
  x.onload = async () => {
    let d = null; try { d = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
    if (x.status >= 300) { err((d && d.detail) || x.statusText); return; }
    await refreshList(d.id);
  };
  x.onerror = () => err(t("mrt.upload_failed"));
  st.textContent = t("mrt.state.uploading", { pct: 0 });
  x.send(f);
}

async function fetchUrl() {
  err("");
  try { const d = await post("/api/mrt/fetch", { url: $("mrtUrl").value.trim() }); await refreshList(d.id); }
  catch (e) { err(e.message); }
}

async function del() {
  const id = $("mrtPick").value;
  if (!id || !confirm(t("mrt.delete.confirm"))) return;
  try { await api("DELETE", `/api/mrt/${id}`); } catch (e) { err(e.message); return; }
  if (M.src && M.src.id === id) { M.src = null; M.info = null; renderLine(); M.onChange(); }
  await refreshList(null);
}
