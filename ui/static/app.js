/* app.js — MAIS Control Center (SPA vanilla; tanpa framework, tanpa CDN). */
"use strict";

/* ================================================================ util */

const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

function fmtBytes(n) {
  n = Number(n || 0);
  if (n < 1024) return n + " B";
  const units = ["KB", "MB", "GB", "TB"];
  let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < units.length - 1);
  return n.toFixed(n >= 100 ? 0 : 1) + " " + units[i];
}

function fmtNum(n) {
  if (n === null || n === undefined) return "–";
  n = Number(n);
  if (n >= 1e6) return (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "rb";
  return String(n);
}

function fmtMs(n) { return n === null || n === undefined ? "–" : fmtNum(n) + " ms"; }

function relTime(iso) {
  if (!iso) return "–";
  const t = Date.parse(iso);
  if (Number.isNaN(t)) return String(iso);
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 45) return "baru saja";
  if (s < 3600) return Math.round(s / 60) + " mnt lalu";
  if (s < 86400) return Math.round(s / 3600) + " jam lalu";
  if (s < 86400 * 30) return Math.round(s / 86400) + " hari lalu";
  return new Date(t).toLocaleDateString("id-ID");
}

function fmtClock(d) {
  return d.toLocaleTimeString("id-ID", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function shortId(id) {
  const s = String(id || "");
  return s.length > 18 ? s.slice(0, 18) + "…" : s;
}

function toast(message, kind) {
  const el = document.createElement("div");
  el.className = "toast " + (kind || "");
  el.textContent = message;
  $("#toasts").appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity .3s";
    setTimeout(() => el.remove(), 320);
  }, 3800);
}

/* ================================================================ api */

const state = {
  status: null,
  events: [],           // buffer event (terbaru dulu)
  lastEventId: "",
  eventKinds: new Set(),
  paused: false,
  missions: [],
  currentMission: null,
  currentDetail: null,
  view: "overview",
  detailTimer: null,
  sse: null,
  sseRetry: 0,
};

async function api(path, options) {
  const res = await fetch(path, options);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { raw: text }; }
  if (!res.ok) {
    const msg = (data && data.error) ? data.error : res.status + " " + res.statusText;
    throw new Error(msg);
  }
  return data;
}

/* ================================================================ SSE event */

function setConn(live, label) {
  const conn = $("#conn");
  conn.classList.toggle("live", !!live);
  $("#conn-label").textContent = label;
}

function connectEvents() {
  if (state.sse) { state.sse.close(); state.sse = null; }
  const url = "/api/events/stream" + (state.lastEventId
    ? "?after_id=" + encodeURIComponent(state.lastEventId) : "");
  const es = new EventSource(url);
  state.sse = es;
  es.onopen = () => {
    state.sseRetry = 0;
    setConn(true, "terhubung — live");
    $("#live-dot").classList.add("live-dot");
  };
  es.onmessage = (ev) => {
    try {
      const row = JSON.parse(ev.data);
      if (row.id) state.lastEventId = row.id;
      receiveEvent(row);
    } catch { /* baris rusak diabaikan */ }
  };
  es.onerror = () => {
    setConn(false, "menghubungkan… (ulang)");
    $("#live-dot").classList.remove("live-dot");
    es.close();
    state.sse = null;
    state.sseRetry = Math.min(state.sseRetry + 1, 6);
    setTimeout(connectEvents, 800 * state.sseRetry);
  };
}

function receiveEvent(row) {
  state.events.unshift(row);
  if (state.events.length > 2000) state.events.length = 2000;
  if (row.kind) {
    if (!state.eventKinds.has(row.kind)) {
      state.eventKinds.add(row.kind);
      refreshKindOptions();
    }
  }
  if (!state.paused && !state._hover) renderEvents();
  scheduleOverviewRefresh();
}

async function primeEvents() {
  try {
    const rows = await api("/api/events?limit=150");
    state.events = rows;
    state.lastEventId = rows.length ? rows[0].id : "";
    rows.forEach((r) => r.kind && state.eventKinds.add(r.kind));
    refreshKindOptions();
    renderEvents();
  } catch { /* DB kosong/belum siap */ }
}

/* ================================================================ router */

const VIEW_TITLES = {
  overview: "Ringkasan", missions: "Misi", mission: "Detail Misi",
  events: "Aliran Event", models: "Model Mesh", artifacts: "Artifact",
  system: "Sistem",
};

function switchView(view) {
  state.view = view;
  $$(".view").forEach((s) => s.classList.remove("active"));
  const target = $("#view-" + (view === "mission" ? "mission" : view));
  if (target) target.classList.add("active");
  $$("#nav a").forEach((a) => a.classList.toggle(
    "active", a.dataset.view === view || (view === "mission" && a.dataset.view === "missions")
  ));
  $("#view-title").textContent = VIEW_TITLES[view] || view;
  if (view !== "mission") {
    clearInterval(state.detailTimer);
    state.detailTimer = null;
  }
  if (view === "overview") refreshOverview();
  if (view === "missions") refreshMissions();
  if (view === "models") refreshModels();
  if (view === "artifacts") refreshArtifacts();
  if (view === "system") refreshSystem();
  if (view === "events") renderEvents();
}

function route() {
  const hash = location.hash || "#/overview";
  const parts = hash.replace(/^#\//, "").split("/");
  if (parts[0] === "mission" && parts[1]) {
    openMission(decodeURIComponent(parts[1]));
  } else if (VIEW_TITLES[parts[0]] && parts[0] !== "mission") {
    switchView(parts[0]);
  } else {
    location.hash = "#/overview";
  }
}
window.addEventListener("hashchange", route);

/* ================================================================ ringkasan */

let ovTimer = null;
function scheduleOverviewRefresh() {
  if (ovTimer) return;
  ovTimer = setTimeout(() => {
    ovTimer = null;
    if (state.view === "overview") refreshOverview();
  }, 900);
}

async function refreshOverview() {
  let st;
  try { st = await api("/api/status"); } catch { return; }
  state.status = st;
  renderOverview(st);
}

function renderOverview(st) {
  const m = st.missions, n = st.nodes;
  const nodeTotal = Object.values(n).reduce((a, b) => a + b, 0);
  const passRate = nodeTotal ? Math.round(((n.passed || 0) / nodeTotal) * 100) : 0;
  const errRate = st.llm_1h.calls ? Math.round((st.llm_1h.errors / st.llm_1h.calls) * 100) : 0;

  const cards = [
    { label: "Misi inflight", value: m.inflight, sub: `${m.total} total · ${m.by_status.completed || 0} selesai`, cls: m.inflight ? "info" : "" },
    { label: "Node passed", value: (n.passed || 0) + " / " + nodeTotal, sub: `progres ${passRate}%`, cls: "ok" },
    { label: "Node gagal", value: (n.failed || 0) + (n.dead_letter ? " + " + n.dead_letter + " DLQ" : ""), sub: (n.blocked || 0) + " blocked", cls: (n.failed || n.dead_letter) ? "err" : "" },
    { label: "Panggilan LLM 1j", value: fmtNum(st.llm_1h.calls), sub: `${st.llm_1h.errors} error (${errRate}%)`, cls: errRate > 10 ? "err" : "" },
    { label: "Token 1j", value: fmtNum(st.tokens_1h.in + st.tokens_1h.out), sub: `↑${fmtNum(st.tokens_1h.in)} ↓${fmtNum(st.tokens_1h.out)}`, cls: "violet" },
    { label: "Ladder sentinel", value: st.ladder.level, sub: st.ladder.paused ? "PAUSED" : "aktif", cls: st.ladder.level === "L0" ? "ok" : "warn" },
  ];
  $("#ov-stats").innerHTML = cards.map((c) => `
    <div class="stat ${c.cls}">
      <div class="label">${escapeHtml(c.value && c.label)}</div>
      <div class="value">${escapeHtml(c.value)}</div>
      <div class="sub">${escapeHtml(c.sub)}</div>
    </div>`).join("");

  renderQueue(st);
  renderEventMini($("#ov-events"), state.events.slice(0, 12));
  renderKeyChips($("#ov-keys"), st.keys || []);
  drawSpark(st.metrics || []);
}

function renderQueue(st) {
  const lanes = st.queue || {};
  const entries = Object.entries(lanes);
  const max = Math.max(1, ...entries.map(([, v]) => v));
  const total = entries.reduce((a, b) => a + b[1], 0);
  $("#ov-queue").innerHTML = `
    <div class="kv-row"><span>total antrean</span><b class="mono">${total}</b></div>
    <div class="kv-row"><span>ladder</span><b class="mono">${escapeHtml(st.ladder.level)}${st.ladder.paused ? " · PAUSED" : ""}</b></div>
    ${entries.length === 0 ? '<div class="empty">antrean kosong — semua node tertangani</div>'
      : entries.map(([lane, v]) => `
        <div class="kv-row"><span class="mono">${escapeHtml(lane)}</span>
          <span style="display:flex;align-items:center;gap:8px">
            <span class="progress" style="min-width:90px"><i style="width:${Math.round((v / max) * 100)}%"></i></span>
            <b class="mono">${v}</b>
          </span></div>`).join("")}`;
}

function renderKeyChips(el, keys) {
  if (!keys.length) {
    el.innerHTML = '<div class="empty">key pool belum terisi (config/keys.env)</div>';
    return;
  }
  el.innerHTML = '<div class="key-chips">' + keys.map((k) => `
    <div class="key-chip">
      <div class="k-head"><span class="mono muted">key #${k.key_idx}</span>
        <span class="badge ${escapeHtml(k.status || "")}">${escapeHtml(k.status || "-")}</span></div>
      <div class="muted small mono">${Math.round(k.capacity_rpm || 0)} rpm · 429×${k.consecutive_429 || 0}</div>
      <div class="faint small">dipakai ${relTime(k.last_used_at)}</div>
    </div>`).join("") + "</div>";
}

function drawSpark(metrics) {
  const canvas = $("#ov-canvas");
  const wrap = $("#ov-spark");
  const dpr = window.devicePixelRatio || 1;
  const w = wrap.clientWidth || 600, h = wrap.clientHeight || 150;
  canvas.width = w * dpr; canvas.height = h * dpr;
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  if (!metrics.length) {
    ctx.fillStyle = "#5b6475"; ctx.font = "12px system-ui";
    ctx.fillText("belum ada baris metrics_hourly", 14, h / 2);
    return;
  }
  const padL = 34, padR = 8, padT = 10, padB = 18;
  const cw = w - padL - padR, ch = h - padT - padB;
  const n = metrics.length;
  const maxCalls = Math.max(1, ...metrics.map((r) => r.total_calls || 0));
  const x = (i) => padL + (i / Math.max(1, n - 1)) * cw;
  const yCalls = (v) => padT + ch - (v / maxCalls) * ch;

  // garis bantu + label sumbu
  ctx.strokeStyle = "#1f2634"; ctx.fillStyle = "#5b6475"; ctx.font = "10px ui-monospace";
  for (let g = 0; g <= 3; g++) {
    const yy = padT + (ch * g) / 3;
    ctx.beginPath(); ctx.moveTo(padL, yy); ctx.lineTo(w - padR, yy); ctx.stroke();
    ctx.fillText(String(Math.round(maxCalls * (1 - g / 3))), 4, yy + 3);
  }

  // area total_calls (gradasi sian)
  const grad = ctx.createLinearGradient(0, padT, 0, padT + ch);
  grad.addColorStop(0, "rgba(34,211,238,0.32)");
  grad.addColorStop(1, "rgba(34,211,238,0.02)");
  ctx.beginPath();
  metrics.forEach((r, i) => { const yy = yCalls(r.total_calls || 0); i ? ctx.lineTo(x(i), yy) : ctx.moveTo(x(0), yy); });
  ctx.lineTo(x(n - 1), padT + ch); ctx.lineTo(x(0), padT + ch); ctx.closePath();
  ctx.fillStyle = grad; ctx.fill();
  ctx.beginPath();
  metrics.forEach((r, i) => { const yy = yCalls(r.total_calls || 0); i ? ctx.lineTo(x(i), yy) : ctx.moveTo(x(0), yy); });
  ctx.strokeStyle = "#22d3ee"; ctx.lineWidth = 1.8; ctx.stroke();

  // garis calls_429 (merah tipis, skala sama)
  ctx.beginPath();
  metrics.forEach((r, i) => { const yy = yCalls(r.calls_429 || 0); i ? ctx.lineTo(x(i), yy) : ctx.moveTo(x(0), yy); });
  ctx.strokeStyle = "rgba(248,113,113,0.85)"; ctx.lineWidth = 1.2; ctx.stroke();

  // label jam awal/akhir
  ctx.fillStyle = "#5b6475";
  const first = String(metrics[0].hour || "").slice(11, 16), last = String(metrics[n - 1].hour || "").slice(11, 16);
  ctx.fillText(first, padL, h - 5);
  ctx.fillText(last, w - padR - ctx.measureText(last).width, h - 5);
}

/* ================================================================ misi */

async function refreshMissions() {
  let rows;
  try { rows = await api("/api/missions?limit=100"); } catch { return; }
  state.missions = rows;
  renderMissions();
}

function renderMissions() {
  const q = ($("#mission-filter").value || "").toLowerCase();
  const rows = state.missions.filter((m) => !q
    || (m.goal || "").toLowerCase().includes(q)
    || (m.id || "").toLowerCase().includes(q)
    || (m.status || "").includes(q));
  $("#mission-count").textContent = rows.length + " / " + state.missions.length + " misi";
  const tbody = $("#mission-tbody");
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="7"><div class="empty"><div class="big">◇</div>
      belum ada misi — kirim lewat tombol <b>＋ Misi Baru</b> atau <code>mais plan</code></div></td></tr>`;
    return;
  }
  tbody.innerHTML = rows.map((m) => {
    const passed = m.node_counts.passed || 0;
    const pct = m.node_total ? Math.round((passed / m.node_total) * 100) : 0;
    return `<tr class="clickable" data-id="${escapeHtml(m.id)}">
      <td><div class="mono">${shortId(m.id)}</div><div class="muted small" style="max-width:340px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${escapeHtml(m.goal || "")}</div></td>
      <td><span class="badge ${escapeHtml(m.status)}">${escapeHtml(m.status)}</span></td>
      <td>${m.complexity ? `<span class="badge ${escapeHtml(m.complexity)}">${escapeHtml(m.complexity)}</span>` : '<span class="faint">–</span>'}</td>
      <td><div style="display:flex;align-items:center;gap:8px">
        <span class="progress"><i style="width:${pct}%"></i></span>
        <span class="mono small muted">${passed}/${m.node_total}</span></div></td>
      <td class="mono small muted">${fmtNum(m.spent_tokens)} / ${fmtNum(m.budget_tokens)}</td>
      <td class="muted small">${relTime(m.created_at)}</td>
      <td><button class="btn ghost small" data-open="${escapeHtml(m.id)}">buka →</button></td>
    </tr>`;
  }).join("");
  $$("#mission-tbody tr.clickable").forEach((tr) => {
    tr.addEventListener("click", () => location.hash = "#/mission/" + tr.dataset.id);
  });
}

async function openMission(id) {
  switchView("mission");
  clearInterval(state.detailTimer);
  let detail;
  try { detail = await api("/api/mission/" + encodeURIComponent(id)); }
  catch (e) { toast("misi tidak ditemukan: " + e.message, "err"); location.hash = "#/missions"; return; }
  state.currentDetail = detail;
  renderMissionDetail(detail);
  state.detailTimer = setInterval(async () => {
    if (state.view !== "mission") return;
    try {
      state.currentDetail = await api("/api/mission/" + encodeURIComponent(id));
      renderMissionDetail(state.currentDetail);
    } catch { /* misi dihapus — biarkan tampilan terakhir */ }
  }, 3000);
}

function renderMissionDetail(d) {
  const m = d.mission;
  const counts = {};
  d.nodes.forEach((n) => { counts[n.state] = (counts[n.state] || 0) + 1; });
  $("#mission-head").innerHTML = `
    <div>
      <div class="mono muted small">${escapeHtml(m.id)}</div>
      <div style="font-weight:600;max-width:60vw">${escapeHtml((m.raw_input || "").slice(0, 160))}</div>
      <div style="display:flex;gap:8px;margin-top:6px;flex-wrap:wrap">
        <span class="badge ${escapeHtml(m.status)}">${escapeHtml(m.status)}</span>
        ${m.complexity ? `<span class="badge ${escapeHtml(m.complexity)}">${escapeHtml(m.complexity)}</span>` : ""}
        <span class="chip">${d.nodes.length} node</span>
        <span class="chip">${fmtNum(m.spent_tokens)} / ${fmtNum(m.budget_tokens)} token</span>
        <span class="chip">${relTime(m.created_at)}</span>
      </div>
    </div>`;
  MAISDAG.render($("#mission-dag"), d.nodes, d.edges, (n) => showNodeDrawer(n, d));
  $("#mission-nodes-count").textContent = d.nodes.length + " node";
  $("#mission-nodes-tbody").innerHTML = d.nodes.map((n) => `
    <tr class="clickable" data-node="${escapeHtml(n.id)}">
      <td><div class="mono">${shortId(n.id)}</div><div class="muted small">${escapeHtml(n.title || "")}</div></td>
      <td><span class="chip">${escapeHtml(n.node_type)}</span></td>
      <td><span class="badge ${escapeHtml(n.state)}">${escapeHtml(n.state)}</span></td>
      <td class="mono">${n.attempt || 0}</td>
      <td class="mono small muted">${escapeHtml(n.assigned_worker || "–")}</td>
      <td class="mono small muted">${escapeHtml((n.model_used || "–").split("/").pop())}</td>
    </tr>`).join("") || '<tr><td colspan="6"><div class="empty">belum ada node</div></td></tr>';
  $$("#mission-nodes-tbody tr[data-node]").forEach((tr) => {
    tr.addEventListener("click", () => {
      const node = d.nodes.find((n) => n.id === tr.dataset.node);
      if (node) showNodeDrawer(node, d);
    });
  });
  $("#mission-llm-tbody").innerHTML = d.llm_calls.map((c) => `
    <tr>
      <td class="mono small">${escapeHtml(c.model.split("/").pop())}</td>
      <td>${c.http_status ? `<span class="badge ${c.http_status < 400 ? "passed" : "failed"}">${c.http_status}</span>` : "–"}</td>
      <td class="mono small">${fmtMs(c.latency_ms)}</td>
      <td class="mono small muted">↑${fmtNum(c.prompt_tokens)} ↓${fmtNum(c.output_tokens)}</td>
      <td class="muted small">${relTime(c.started_at)}</td>
    </tr>`).join("") || '<tr><td colspan="5"><div class="empty">belum ada panggilan LLM</div></td></tr>';
  renderArtifactCards($("#mission-artifacts"), d.artifacts, true);
  renderEventMini($("#mission-events"), d.events_related || []);
}

function showNodeDrawer(node, detail) {
  $("#drawer-title").textContent = node.id;
  const deps = detail.edges.filter((e) => e.dst_node === node.id).map((e) => e.src_node);
  const dependents = detail.edges.filter((e) => e.src_node === node.id).map((e) => e.dst_node);
  const depNames = (ids) => ids.map((id) => {
    const n = detail.nodes.find((x) => x.id === id);
    return `<div class="mono small muted">↳ ${shortId(id)} ${n ? "· " + escapeHtml(n.title || n.node_type) : ""}</div>`;
  }).join("") || '<div class="faint small">tidak ada</div>';
  $("#drawer-body").innerHTML = `
    <div><h4>judul</h4><div>${escapeHtml(node.title || "–")}</div></div>
    <div><h4>tipe · status</h4>
      <span class="chip">${escapeHtml(node.node_type)}</span>
      <span class="badge ${escapeHtml(node.state)}">${escapeHtml(node.state)}</span></div>
    <div><h4>percobaan · versi</h4><div class="mono">attempt ${node.attempt || 0} · v${node.version || 1}</div></div>
    <div><h4>worker · model</h4><div class="mono small">${escapeHtml(node.assigned_worker || "–")}<br>${escapeHtml(node.model_used || "–")}</div></div>
    <div><h4>ringkasan hasil</h4><div class="small">${escapeHtml(node.result_summary || "belum ada")}</div></div>
    <div><h4>kriteria penerimaan</h4>
      ${(node.acceptance_criteria || []).map((c) => `<div class="small muted">• ${escapeHtml(c)}</div>`).join("") || '<div class="faint small">–</div>'}</div>
    <div><h4>bergantung pada</h4>${depNames(deps)}</div>
    <div><h4>menunggu node ini</h4>${depNames(dependents)}</div>`;
  $("#drawer").classList.remove("hidden");
  requestAnimationFrame(() => $("#drawer").classList.add("open"));
}

function closeDrawer() {
  $("#drawer").classList.remove("open");
  setTimeout(() => $("#drawer").classList.add("hidden"), 240);
}

/* ================================================================ event */

function refreshKindOptions() {
  const sel = $("#event-kind");
  const current = sel.value;
  const kinds = Array.from(state.eventKinds).sort();
  sel.innerHTML = '<option value="">semua kind</option>'
    + kinds.map((k) => `<option${k === current ? " selected" : ""}>${escapeHtml(k)}</option>`).join("");
}

function eventMatches(row) {
  const kind = $("#event-kind").value;
  const sev = $("#event-severity").value;
  const q = ($("#event-filter").value || "").toLowerCase();
  if (kind && row.kind !== kind) return false;
  if (sev && row.severity !== sev) return false;
  if (q) {
    const hay = (row.kind + " " + row.severity + " "
      + JSON.stringify(row.payload || {})).toLowerCase();
    if (!hay.includes(q)) return false;
  }
  return true;
}

function eventRow(row, mini) {
  const payload = row.payload === null || row.payload === undefined ? ""
    : (typeof row.payload === "string" ? row.payload : JSON.stringify(row.payload));
  return `<div class="event-row sev-${escapeHtml(row.severity)}" title="${escapeHtml(payload)}">
    <span class="ts">${escapeHtml(row.ts)}</span>
    <span class="kind">${escapeHtml(row.kind)}</span>
    ${mini ? "" : `<span><span class="badge ${escapeHtml(row.severity)}">${escapeHtml(row.severity)}</span></span>`}
    <span class="payload">${escapeHtml(payload)}</span>
  </div>`;
}

function renderEvents() {
  const list = $("#events-list");
  const rows = state.events.filter(eventMatches).slice(0, 400);
  list.innerHTML = rows.length
    ? rows.map((r) => eventRow(r)).join("")
    : '<div class="empty"><div class="big">◌</div>belum ada event yang cocok</div>';
}

function renderEventMini(el, rows) {
  el.innerHTML = rows.length
    ? rows.map((r) => eventRow(r, true)).join("")
    : '<div class="empty small">belum ada event</div>';
}

/* ================================================================ model */

async function refreshModels() {
  let data;
  try { data = await api("/api/models"); } catch { return; }
  $("#model-tbody").innerHTML = (data.models || []).map((r) => {
    const errPct = r.calls ? Math.round((r.errors / r.calls) * 100) : 0;
    return `<tr>
      <td class="mono small">${escapeHtml(r.model)}</td>
      <td class="mono">${fmtNum(r.calls)}</td>
      <td>${r.errors ? `<span class="badge failed">${r.errors} (${errPct}%)</span>` : '<span class="badge passed">0</span>'}</td>
      <td class="mono small">${fmtMs(r.latency_p50_ms)}</td>
      <td class="mono small">${fmtMs(r.latency_p99_ms)}</td>
      <td class="mono small muted">${fmtNum(r.tokens_in)}</td>
      <td class="mono small muted">${fmtNum(r.tokens_out)}</td>
      <td class="muted small">${relTime(r.last_at)}</td>
    </tr>`;
  }).join("") || '<tr><td colspan="8"><div class="empty">belum ada panggilan LLM tercatat</div></td></tr>';
  $("#model-keys-tbody").innerHTML = (data.keys || []).map((k) => `
    <tr>
      <td class="mono">#${k.key_idx}</td>
      <td><span class="badge ${escapeHtml(k.status)}">${escapeHtml(k.status)}</span></td>
      <td class="mono">${Math.round(k.capacity_rpm || 0)}</td>
      <td class="mono">${k.consecutive_429 || 0}</td>
      <td class="muted small">${relTime(k.last_used_at)}</td>
    </tr>`).join("") || '<tr><td colspan="5"><div class="empty">key pool kosong</div></td></tr>';
  $("#model-health-tbody").innerHTML = (data.health || []).map((h) => `
    <tr>
      <td class="mono small">${escapeHtml(h.model)}</td>
      <td><span class="badge ${escapeHtml(h.breaker)}">${escapeHtml(h.breaker)}</span></td>
      <td class="mono small">${Math.round((h.err_rate_15m || 0) * 100) / 100}%</td>
      <td class="mono small">${fmtMs(h.p95_latency)}</td>
    </tr>`).join("") || '<tr><td colspan="4"><div class="empty">belum ada data model_health</div></td></tr>';
}

/* ================================================================ artifact */

const KIND_GLYPH = {
  png: "🖼", jpg: "🖼", webp: "🖼", glb: "🧊", mp4: "🎬",
  wav: "🎵", mp3: "🎵", code_patch: "🧩", md_report: "📄",
};
const IMAGE_KINDS = new Set(["png", "jpg", "jpeg", "webp", "gif", "svg"]);
const AUDIO_KINDS = new Set(["wav", "mp3", "ogg"]);
const VIDEO_KINDS = new Set(["mp4", "webm"]);

function artifactCard(a) {
  const glyph = KIND_GLYPH[a.kind] || "📦";
  let media;
  if (IMAGE_KINDS.has(a.kind)) {
    media = `<img loading="lazy" src="${a.url}" alt="${escapeHtml(a.path)}">`;
  } else if (AUDIO_KINDS.has(a.kind)) {
    media = `<div style="padding:8px"><audio controls preload="none" src="${a.url}"></audio></div>`;
  } else if (VIDEO_KINDS.has(a.kind)) {
    media = `<video controls preload="metadata" src="${a.url}"></video>`;
  } else {
    media = `<div class="kind-glyph">${glyph}</div>`;
  }
  const name = String(a.path || "").split("/").pop();
  const mission = a.mission_id ? shortId(a.mission_id) : "";
  return `<div class="artifact-card">
    <div class="artifact-thumb">${media}</div>
    <div class="artifact-meta">
      <span class="name" title="${escapeHtml(a.path)}">${glyph} ${escapeHtml(name)}</span>
      <span class="sub"><span class="mono">${escapeHtml(a.kind)}</span>
        <span class="mono">${fmtBytes(a.bytes_size)}</span></span>
      <span class="sub"><span class="faint">${mission}</span>
        <a class="link" href="${a.url}" download="${escapeHtml(name)}">unduh ↓</a></span>
    </div>
  </div>`;
}

function renderArtifactCards(el, artifacts) {
  el.innerHTML = artifacts.length
    ? artifacts.map(artifactCard).join("")
    : '<div class="empty" style="grid-column:1/-1"><div class="big">⬡</div>belum ada artifact</div>';
}

async function refreshArtifacts() {
  let arts;
  try { arts = await api("/api/artifacts"); } catch { return; }
  const sel = $("#artifact-kind");
  const current = sel.value;
  const kinds = Array.from(new Set(arts.map((a) => a.kind))).sort();
  sel.innerHTML = '<option value="">semua jenis</option>'
    + kinds.map((k) => `<option${k === current ? " selected" : ""}>${escapeHtml(k)}</option>`).join("");
  const filtered = arts.filter((a) => !sel.value || a.kind === sel.value);
  $("#artifact-count").textContent = filtered.length + " artifact";
  renderArtifactCards($("#artifact-grid"), filtered);
}

/* ================================================================ sistem */

async function refreshSystem() {
  let cfg;
  try { cfg = await api("/api/config"); } catch { return; }
  const chainRow = (role, models) => `
    <div class="chain-row"><span class="role">${escapeHtml(role)}</span>
      <div class="chain-models">${models.map((m, i) =>
        `<span class="chip${i === 0 ? " first" : ""}" title="${escapeHtml(m)}">${escapeHtml(String(m).split("/").pop())}</span>`).join("")}
      </div></div>`;
  $("#sys-chains").innerHTML = Object.entries(cfg.chains || {}).map(([r, m]) => chainRow(r, m)).join("");

  const e = cfg.ensembles || {}, g = cfg.guardrails || {};
  const flag = (label, on) => `<div class="flag${on ? " on" : ""}"><span class="led"></span>${label}${on ? "" : ' <span class="faint small">(off)</span>'}</div>`;
  $("#sys-flags").innerHTML = [
    flag("ensemble test-time-compute", e.enabled),
    flag("cross-model GoT", e.got_cross_model),
    flag(`vote ${e.vote_judges || 1} hakim`, Number(e.vote_judges) > 1),
    flag("MoA riset", e.moa_enabled),
    flag("complexity routing", e.complexity_gate),
    flag("guardrails", g.enabled),
    flag("prompt-injection", g.prompt_injection),
    flag("output guard", g.output_guard),
    flag("NemoGuard (model)", g.nemoguard),
  ].join("");

  const obsLink = (name, o) => o && o.enabled
    ? `<div class="obs-item"><span>${name}</span><a class="link mono" target="_blank" rel="noopener" href="${escapeHtml(o.url)}">${escapeHtml(o.url.replace(/^https?:\/\//, ""))} ↗</a></div>`
    : `<div class="obs-item"><span class="muted">${name}</span><span class="faint small">off (SSOT)</span></div>`;
  $("#sys-obs").innerHTML = obsLink("Prometheus", cfg.observability.prometheus)
    + obsLink("Grafana", cfg.observability.grafana)
    + obsLink("Jaeger", cfg.observability.jaeger);

  fetch("/api/status").then((r) => r.json()).then((st) => {
    $("#sys-db").innerHTML = `
      <div class="kv-row"><span>state/mais.db (+WAL)</span><b class="mono">${fmtBytes(st.db_bytes.state)}</b></div>
      <div class="kv-row"><span>state/memory.db (+WAL)</span><b class="mono">${fmtBytes(st.db_bytes.memory)}</b></div>
      <div class="kv-row"><span>misi total</span><b class="mono">${st.missions.total}</b></div>
      <div class="kv-row"><span>event tercatat</span><b class="mono">${fmtNum(state.events.length)}+ (buffer)</b></div>`;
  }).catch(() => {});

  $("#sys-term").innerHTML = `
    <div class="obs-item"><span>status swarm</span><code>mais status</code></div>
    <div class="obs-item"><span>laporan harian</span><code>mais report</code></div>
    <div class="obs-item"><span>probe kesehatan</span><code>mais probe</code></div>
    <div class="obs-item"><span>eval ensemble</span><code>python -m tools.eval</code></div>
    <div class="obs-item"><span>pasang app ke menu Linux</span><code>python -m scripts.install_desktop_app</code></div>
    <div class="obs-item"><span>jalankan app ini</span><code>mais ui</code></div>`;
}

/* ================================================================ modal misi baru */

function openModal() {
  $("#modal").classList.remove("hidden");
  $("#modal-err").textContent = "";
  $("#modal-goal").value = "";
  setTimeout(() => $("#modal-goal").focus(), 30);
}

function closeModal() { $("#modal").classList.add("hidden"); }

async function submitMission() {
  const goal = $("#modal-goal").value.trim();
  const err = $("#modal-err");
  if (!goal) { err.textContent = "tulis goal misi dulu"; return; }
  $("#modal-submit").disabled = true;
  try {
    await api("/api/missions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal }),
    });
    closeModal();
    toast("misi dikirim — jalankan lewat subprocess `mais plan` + `mais run`", "ok");
    setTimeout(refreshMissions, 1500);
    setTimeout(() => { if (state.view === "overview") refreshOverview(); }, 1500);
  } catch (e) {
    err.textContent = e.message;
  } finally {
    $("#modal-submit").disabled = false;
  }
}

/* ================================================================ palet perintah */

const PALETTE_ACTIONS = [
  { label: "Ringkasan", hint: "1", run: () => location.hash = "#/overview" },
  { label: "Misi", hint: "2", run: () => location.hash = "#/missions" },
  { label: "Aliran Event", hint: "3", run: () => location.hash = "#/events" },
  { label: "Model Mesh", hint: "4", run: () => location.hash = "#/models" },
  { label: "Artifact", hint: "5", run: () => location.hash = "#/artifacts" },
  { label: "Sistem", hint: "6", run: () => location.hash = "#/system" },
  { label: "Misi baru…", hint: "N", run: openModal },
  { label: "Muat ulang semua data", hint: "R", run: () => {
    refreshOverview(); refreshMissions(); primeEvents();
    if (state.view === "models") refreshModels();
    if (state.view === "artifacts") refreshArtifacts();
    if (state.view === "system") refreshSystem();
    toast("data dimuat ulang");
  } },
];

let paletteSel = 0;
let paletteItems = [];

function openPalette() {
  $("#palette").classList.remove("hidden");
  $("#palette-input").value = "";
  paletteSel = 0;
  renderPalette("");
  setTimeout(() => $("#palette-input").focus(), 20);
}

function closePalette() { $("#palette").classList.add("hidden"); }

function renderPalette(q) {
  const actions = PALETTE_ACTIONS.map((a) => ({
    label: a.label, hint: a.hint, run: a.run,
  }));
  const missions = state.missions.slice(0, 30).map((m) => ({
    label: `buka misi · ${m.goal || m.id}`,
    hint: shortId(m.id),
    run: () => { location.hash = "#/mission/" + m.id; },
  }));
  const all = [...actions, ...missions].filter((a) => !q
    || a.label.toLowerCase().includes(q.toLowerCase()));
  paletteItems = all;
  $("#palette-list").innerHTML = all.length
    ? all.map((a, i) => `<div class="palette-item${i === paletteSel ? " sel" : ""}" data-i="${i}">
        <span>${escapeHtml(a.label)}</span><span class="mono">${escapeHtml(a.hint)}</span></div>`).join("")
    : '<div class="palette-empty">tidak ada perintah cocok</div>';
  $$("#palette-list .palette-item").forEach((el) => {
    el.addEventListener("click", () => runPaletteItem(Number(el.dataset.i)));
  });
}

function runPaletteItem(i) {
  const item = paletteItems[i];
  if (!item) return;
  closePalette();
  item.run();
}

/* ================================================================ keyboard */

document.addEventListener("keydown", (ev) => {
  const modalOpen = !$("#modal").classList.contains("hidden");
  const paletteOpen = !$("#palette").classList.contains("hidden");
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
    ev.preventDefault();
    paletteOpen ? closePalette() : openPalette();
    return;
  }
  if (ev.key === "Escape") {
    if (paletteOpen) closePalette();
    else if (modalOpen) closeModal();
    else if ($("#drawer").classList.contains("open")) closeDrawer();
    return;
  }
  if (paletteOpen) {
    if (ev.key === "ArrowDown") { paletteSel = Math.min(paletteSel + 1, paletteItems.length - 1); renderPalette($("#palette-input").value); ev.preventDefault(); }
    else if (ev.key === "ArrowUp") { paletteSel = Math.max(paletteSel - 1, 0); renderPalette($("#palette-input").value); ev.preventDefault(); }
    else if (ev.key === "Enter") { ev.preventDefault(); runPaletteItem(paletteSel); }
    return;
  }
  if (modalOpen) {
    if (ev.key === "Enter" && document.activeElement === $("#modal-goal")) { ev.preventDefault(); submitMission(); }
    return;
  }
  if (ev.target.tagName === "INPUT" || ev.target.tagName === "SELECT" || ev.target.tagName === "TEXTAREA") return;
  const map = { 1: "overview", 2: "missions", 3: "events", 4: "models", 5: "artifacts", 6: "system" };
  if (map[ev.key]) location.hash = "#/" + map[ev.key];
  if (ev.key.toLowerCase() === "n") openModal();
});

/* ================================================================ wiring & init */

function wire() {
  $$("#nav a").forEach((a) => a.addEventListener("click", () => {
    // hashchange menangani navigasi; ini hanya feedback instan.
  }));
  $("#palette-btn").addEventListener("click", openPalette);
  $("#new-mission-btn").addEventListener("click", openModal);
  $("#modal-submit").addEventListener("click", submitMission);
  $("#modal-cancel").addEventListener("click", closeModal);
  $("#modal-close").addEventListener("click", closeModal);
  $("#modal").addEventListener("click", (ev) => { if (ev.target === $("#modal")) closeModal(); });
  $("#palette").addEventListener("click", (ev) => { if (ev.target === $("#palette")) closePalette(); });
  $("#palette-input").addEventListener("input", (ev) => { paletteSel = 0; renderPalette(ev.target.value); });
  $("#drawer-close").addEventListener("click", closeDrawer);
  $("#back-to-missions").addEventListener("click", () => location.hash = "#/missions");
  $("#mission-filter").addEventListener("input", renderMissions);
  $("#event-filter").addEventListener("input", () => renderEvents());
  $("#event-kind").addEventListener("change", () => renderEvents());
  $("#event-severity").addEventListener("change", () => renderEvents());
  $("#artifact-kind").addEventListener("change", refreshArtifacts);
  $("#event-pause").addEventListener("click", () => {
    state.paused = !state.paused;
    $("#event-pause").textContent = state.paused ? "▶ lanjut" : "⏸ jeda";
    if (!state.paused) renderEvents();
  });
  const eventsList = $("#events-list");
  eventsList.addEventListener("mouseenter", () => { state._hover = true; });
  eventsList.addEventListener("mouseleave", () => { state._hover = false; if (!state.paused) renderEvents(); });
  window.addEventListener("resize", () => {
    if (state.status) drawSpark(state.status.metrics || []);
  });
}

function tickClock() { $("#clock").textContent = fmtClock(new Date()); }

async function init() {
  wire();
  route();
  tickClock();
  setInterval(tickClock, 1000);
  await primeEvents();
  connectEvents();
  refreshOverview();
  refreshMissions();
  setInterval(() => { if (state.view === "overview") refreshOverview(); }, 3000);
  setInterval(() => { if (state.view === "models") refreshModels(); }, 5000);
}

init();
