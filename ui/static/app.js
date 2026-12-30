/* app.js — MAIS Control Center · UI chat sederhana (pola z.ai).
 *
 * Sidebar kiri: chat baru + recent chats + status. Tengah: utas chat +
 * komposer (lampiran berkas). Kanan: panel preview hasil (gambar, 3D GLB/STL/OBJ,
 * teks/kode, audio, video, isi arsip zip/tar) — bisa dibuka/ditutup.
 *
 * Vanilla JS tanpa framework/CDN; polling ringan (tanpa SSE) supaya sederhana.
 */
"use strict";

/* ================================================================ util */

const $ = (sel, root) => (root || document).querySelector(sel);
const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

function esc(s) {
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

function shortId(id) {
  const s = String(id || "");
  return s.length > 14 ? s.slice(0, 14) + "…" : s;
}

function toast(message, kind) {
  const el = document.createElement("div");
  el.className = "toast " + (kind || "");
  el.textContent = message;
  $("#toasts").appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    setTimeout(() => el.remove(), 320);
  }, 4200);
}

async function api(path, options) {
  const res = await fetch(path, options);
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { raw: text }; }
  if (!res.ok) {
    throw new Error((data && data.error) || res.status + " " + res.statusText);
  }
  return data;
}

/* ================================================================ state */

const state = {
  chats: [],
  currentId: null,
  detail: null,
  detailJson: "",
  prevStatus: {},
  attachments: [],        // {file, name, size} menunggu dikirim
  uploading: false,
  chatTimer: null,
  listTimer: null,
  statusTimer: null,
  preview: {
    open: false,
    item: null,           // artifact / pseudo-artifact yang sedang dilihat
    viewer: null,         // handle MAIS3D aktif
  },
  sending: false,
  _lastPoll: 0,
};

const ACTIVE_STATUSES = new Set(["planning", "running", "paused"]);

const STATUS_LABEL = {
  planning: "merencanakan", running: "berjalan", paused: "jeda",
  completed: "selesai", failed: "gagal", deferred_next_session: "ditunda",
};

const NODE_ICON = {
  pending: "○", ready: "◔", running: "◐", verifying: "◓", passed: "●",
  failed: "✕", blocked: "⛔", interrupted: "⏸", dead_letter: "☠", deferred: "↪",
};

const SUGGESTIONS = [
  { ico: "🕹", title: "Game prototype", sub: "tower-defense mini dengan 5 menara",
    goal: "buat game tower defense prototype: riset mekanik, kode pygame, aset menara 2D, aset musuh 3D, musik latar, QA balans" },
  { ico: "⌨️", title: "Kode + unit test", sub: "CLI util dengan pytest",
    goal: "tulis util CLI fizzbuzz lengkap dengan unit test pytest" },
  { ico: "📊", title: "Riset topik", sub: "ringkasan teknologi terkini",
    goal: "riset singkat: perbandingan arsitektur multi-agent framework 2026, output laporan markdown" },
  { ico: "🧊", title: "Aset 3D", sub: "model low-poly untuk game",
    goal: "buat aset 3D musuh low-poly bergaya kartun untuk game, format GLB, dengan validasi mesh" },
];

/* ================================================================ sidebar */

function renderSidebar() {
  const q = ($("#chat-search").value || "").toLowerCase();
  const list = $("#chat-list");
  const rows = state.chats.filter((c) => !q
    || (c.goal || "").toLowerCase().includes(q)
    || (c.id || "").toLowerCase().includes(q)
    || (c.status || "").includes(q));
  if (!rows.length) {
    list.innerHTML = '<div class="chat-empty">' + (q
      ? "tidak ada chat yang cocok"
      : "belum ada chat — tulis misi pertamamu di bawah") + "</div>";
    return;
  }
  list.innerHTML = rows.map((c) => {
    const st = c.status || "";
    return '<div class="chat-item' + (c.id === state.currentId ? " active" : "") + '"'
      + ' data-id="' + esc(c.id) + '" title="' + esc(c.goal || c.id) + '">'
      + '<span class="chat-dot ' + esc(st) + '"></span>'
      + '<div class="chat-item-body">'
      + '<div class="chat-item-title">' + esc(c.goal || shortId(c.id)) + "</div>"
      + '<div class="chat-item-time">' + (STATUS_LABEL[st] || st) + " · " + relTime(c.created_at) + "</div>"
      + "</div></div>";
  }).join("");
  $$("#chat-list .chat-item").forEach((el) => {
    el.addEventListener("click", () => openChat(el.dataset.id));
  });
}

async function refreshChats() {
  try {
    state.chats = await api("/api/missions?limit=100");
    renderSidebar();
    scheduleListTimer();
  } catch { /* server belum siap — coba lagi di tick berikutnya */ }
}

function scheduleListTimer() {
  clearInterval(state.listTimer);
  const anyActive = state.chats.some((c) => ACTIVE_STATUSES.has(c.status));
  state.listTimer = setInterval(refreshChats, anyActive ? 4000 : 20000);
}

/* status kesehatan di footer sidebar */
async function refreshStatus() {
  try {
    const st = await api("/api/status");
    $("#conn").classList.toggle("live", true);
    $("#conn-label").textContent = "terhubung · lokal";
    const inflight = st.missions ? st.missions.inflight : 0;
    $("#side-health").innerHTML =
      '<span class="chip">' + esc(st.ladder ? st.ladder.level : "L0") + "</span>"
      + '<span class="chip">' + inflight + " aktif</span>"
      + '<span class="chip">' + (st.missions ? st.missions.total : 0) + " chat</span>";
  } catch {
    $("#conn").classList.toggle("live", false);
    $("#conn-label").textContent = "terputus — coba lagi…";
  }
}

/* ================================================================ thread */

function nodeStateIcon(s) { return NODE_ICON[s] || "○"; }

function isDone(n) { return ["passed", "failed", "dead_letter"].includes(n.state); }

function renderThread() {
  const d = state.detail;
  if (!d) return;
  const m = d.mission;
  const raw = String(m.raw_input || "");
  const sep = "\n\nLampiran berkas:";
  let goalText = raw;
  let lampiran = null;
  if (raw.includes(sep)) {
    const idx = raw.indexOf(sep);
    goalText = raw.slice(0, idx);
    lampiran = raw.slice(idx + sep.length).split(",").map((s) => s.trim()).filter(Boolean);
  }
  const nodes = d.nodes || [];
  const total = nodes.length;
  const done = nodes.filter(isDone).length;
  const pct = total ? Math.round((done / total) * 100) : 0;
  const active = ACTIVE_STATUSES.has(m.status);
  const statusLabel = STATUS_LABEL[m.status] || m.status;

  let html = "";

  /* pesan pengguna */
  html += '<div class="msg msg-user"><div class="bubble">'
    + esc(goalText)
    + (lampiran && lampiran.length
      ? '<div class="attach-chips">' + lampiran.map((name) =>
          '<span class="attach-chip" title="' + esc(name) + '">📎 <span>' + esc(name) + "</span></span>").join("") + "</div>"
      : "")
    + "</div></div>";

  /* pesan asisten: kartu progres */
  const spin = active ? '<span class="spin">◐</span>' : "";
  html += '<div class="msg"><div class="msg-avatar">'
    + '<svg viewBox="0 0 32 32"><path d="M16 2 29 9v14L16 30 3 23V9z" fill="none" stroke="#22d3ee" stroke-width="2.4"/><circle cx="16" cy="16" r="3.2" fill="#22d3ee"/><circle cx="8" cy="11" r="1.7" fill="#a78bfa"/><circle cx="24" cy="11" r="1.7" fill="#a78bfa"/><circle cx="8" cy="21" r="1.7" fill="#a78bfa"/><circle cx="24" cy="21" r="1.7" fill="#a78bfa"/></svg>'
    + "</div>"  // avatar
    + '<div class="msg-body"><div class="prog-card">';
  html += '<div class="prog-head">'
    + '<span class="title">Misi ' + shortId(m.id) + "</span>"
    + '<span class="badge ' + esc(m.status) + '">' + spin + " " + esc(statusLabel) + "</span>"
    + (m.complexity ? '<span class="badge neutral">' + esc(m.complexity) + "</span>" : "")
    + '<span class="badge neutral">' + done + "/" + total + " node</span>"
    + '<span class="badge neutral">' + Math.round((m.spent_tokens || 0) / 100) / 10 + "rb token</span>"
    + "</div>";
  html += '<div class="prog-track"><i style="width:' + pct + '%"></i></div>';
  html += '<div class="node-list">' + (total ? nodes.map((n) =>
      '<div class="node-row st-' + esc(n.state) + '">'
      + '<span class="node-state-ico">' + nodeStateIcon(n.state) + "</span>"
      + '<span class="node-title" title="' + esc(n.title || "") + '">' + esc(n.title || n.node_type) + "</span>"
      + '<span class="node-type">' + esc(n.node_type) + "</span>"
      + "</div>").join("")
    : '<div class="chat-empty">menyusun rencana DAG…</div>') + "</div>";
  const acts = (d.events_related || []).slice(0, 8);
  if (acts.length) {
    html += '<div class="prog-activity"><h4>aktivitas</h4>'
      + acts.map((ev) => {
        const p = typeof ev.payload === "object" ? JSON.stringify(ev.payload) : String(ev.payload || "");
        return '<div class="act-row"><span class="ts mono">' + esc(String(ev.ts || "").slice(11, 19)) + "</span>"
          + '<span class="kind">' + esc(ev.kind) + "</span>"
          + '<span class="desc muted" title="' + esc(p) + '">' + esc(p.slice(0, 90)) + "</span></div>";
      }).join("") + "</div>";
  }
  html += "</div>"; // /prog-card

  /* pesan asisten: hasil akhir */
  if (!active && total > 0) {
    const arts = d.artifacts || [];
    if (m.status === "completed") {
      html += '<div style="margin-top:14px"><div class="result-head"><span class="ico">✅</span>'
        + "<span>Misi selesai — <b>" + arts.length + "</b> artifact dihasilkan.</span></div>"
        + renderArtifactGrid(arts) + "</div>";
    } else if (m.status === "failed") {
      html += '<div style="margin-top:14px"><div class="result-head"><span class="ico">❌</span>'
        + "<span>Misi gagal setelah " + done + " node. Coba ulangi dengan goal yang lebih spesifik.</span></div></div>";
    } else {
      html += '<div style="margin-top:14px"><div class="result-head"><span class="ico">⏸</span>'
        + "<span>Misi " + esc(statusLabel) + " — lanjutkan lewat terminal <code class=\"mono\">mais resume</code>.</span></div></div>";
    }
  }
  html += "</div></div>"; // /msg-body /msg

  const box = $("#messages");
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
  box.innerHTML = html;
  if (nearBottom) box.scrollTop = box.scrollHeight;
}

/* ================================================================ artifact */

function artType(a) {
  const name = String(a.path || a.name || "");
  const base = name.split("/").pop() || name;
  const ext = base.includes(".") ? base.split(".").pop().toLowerCase() : String(a.kind || "").toLowerCase();
  if (["png", "jpg", "jpeg", "webp", "gif", "svg"].includes(ext)) return { cat: "image", ext };
  if (["glb", "stl", "obj"].includes(ext)) return { cat: "3d", ext };
  if (["wav", "mp3", "ogg", "flac", "m4a"].includes(ext)) return { cat: "audio", ext };
  if (["mp4", "webm", "mov", "mkv"].includes(ext)) return { cat: "video", ext };
  if (["zip", "tar", "gz", "tgz", "bz2", "xz", "rar", "7z"].includes(ext)) return { cat: "archive", ext };
  if (["txt", "md", "json", "py", "js", "ts", "html", "css", "yml", "yaml",
       "toml", "csv", "log", "sh", "xml", "sql", "cfg", "ini", "glsl"].includes(ext)) {
    return { cat: "text", ext };
  }
  return { cat: "other", ext: ext || "?" };
}

const CAT_ICON = { image: "🖼", "3d": "🧊", audio: "🎵", video: "🎬", archive: "🗜", text: "📄", other: "📦" };

function renderArtifactGrid(arts) {
  if (!arts.length) return "";
  return '<div class="art-grid">' + arts.map((a) => {
    const t = artType(a);
    const name = String(a.path || "").split("/").pop() || a.id;
    const thumb = t.cat === "image"
      ? '<img loading="lazy" src="' + esc(a.url) + '" alt="' + esc(name) + '">'
      : '<span>' + CAT_ICON[t.cat] + "</span>";
    return '<div class="art-card" data-art="' + esc(a.id) + '">'
      + '<div class="art-thumb">' + thumb + "</div>"
      + '<div class="art-meta"><div class="art-name" title="' + esc(name) + '">' + esc(name) + "</div>"
      + '<div class="art-sub"><span>' + esc(a.kind || t.ext) + "</span><span>" + fmtBytes(a.bytes_size) + "</span></div></div>"
      + "</div>";
  }).join("") + "</div>";
}

function wireArtifactCards() {
  $$("#messages .art-card").forEach((el) => {
    el.addEventListener("click", () => {
      const art = (state.detail && state.detail.artifacts || []).find((x) => x.id === el.dataset.art);
      if (art) openPreview(art);
    });
  });
}

/* ================================================================ preview */

function setPreviewOpen(open) {
  state.preview.open = open;
  $("#app").classList.toggle("with-preview-hidden", !open);
  $("#preview-toggle-label").textContent = open ? "Hasil" : "Hasil";
  if (!open && state.preview.viewer) {
    state.preview.viewer.dispose();
    state.preview.viewer = null;
  }
}

function closePreview() { setPreviewOpen(false); }

function renderPreviewStrip() {
  const arts = (state.detail && state.detail.artifacts) || [];
  const wrap = $("#preview-strip-wrap");
  const cur = state.preview.item;
  if (!arts.length || !state.preview.open) {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  $("#preview-strip").innerHTML = arts.map((a) => {
    const t = artType(a);
    const name = String(a.path || "").split("/").pop() || a.id;
    const thumb = t.cat === "image"
      ? '<img loading="lazy" src="' + esc(a.url) + '" alt="">'
      : "<span>" + CAT_ICON[t.cat] + "</span>";
    return '<div class="strip-item' + (cur && cur.id === a.id ? " active" : "") + '"'
      + ' data-art="' + esc(a.id) + '" title="' + esc(name) + '">'
      + '<div class="strip-thumb">' + thumb + "</div>"
      + '<div class="strip-name">' + esc(name) + "</div></div>";
  }).join("");
  $$("#preview-strip .strip-item").forEach((el) => {
    el.addEventListener("click", () => {
      const art = arts.find((x) => x.id === el.dataset.art);
      if (art) openPreview(art);
    });
  });
}

function openPreview(item) {
  setPreviewOpen(true);
  state.preview.item = item;
  if (state.preview.viewer) {
    state.preview.viewer.dispose();
    state.preview.viewer = null;
  }
  const t = artType(item);
  const name = String(item.path || item.name || "").split("/").pop() || item.id;
  const url = item.url
    || (item.id && item.path ? "/api/artifact/" + encodeURIComponent(item.id) + "/file" : null);
  if (!url) {
    $("#preview-body").innerHTML = '<div class="pv-center"><span class="big">⚠</span>'
      + "berkas tidak tersedia</div>";
    return;
  }
  $("#preview-title").textContent = name;
  $("#preview-title").title = name;
  $("#preview-kind-badge").textContent = (item.kind || t.ext || t.cat).toUpperCase();
  const dl = $("#preview-download");
  dl.href = url;
  dl.setAttribute("download", name);
  dl.classList.remove("hidden");

  const meta = $("#preview-meta");
  if (item.bytes_size !== undefined || item.size !== undefined) {
    meta.classList.remove("hidden");
    meta.innerHTML = "<span>ukuran <b>" + fmtBytes(item.bytes_size ?? item.size) + "</b></span>"
      + "<span>jenis <b>" + esc(t.cat) + "</b></span>"
      + (item.sha256 ? "<span class=\"mono\" title=\"sha256\">sha <b>" + esc(String(item.sha256).slice(0, 10)) + "…</b></span>" : "");
  } else {
    meta.classList.add("hidden");
  }

  const body = $("#preview-body");
  body.innerHTML = "";
  if (t.cat === "image") {
    const img = document.createElement("img");
    img.className = "pv-image";
    img.src = url;
    img.alt = name;
    body.appendChild(img);
  } else if (t.cat === "3d") {
    state.preview.viewer = MAIS3D.mount(body, url, t.ext);
  } else if (t.cat === "audio") {
    body.innerHTML = '<div class="pv-av"><audio controls preload="metadata" src="' + esc(url) + '"></audio></div>';
  } else if (t.cat === "video") {
    body.innerHTML = '<div class="pv-av"><video controls preload="metadata" src="' + esc(url) + '"></video></div>';
  } else if (t.cat === "text") {
    body.innerHTML = '<div class="pv-center"><span class="spin">◐</span> memuat teks…</div>';
    fetch(url).then((r) => r.text()).then((txt) => {
      if (state.preview.item !== item) return;
      const MAX = 300000;
      const pre = document.createElement("div");
      pre.className = "pv-text-wrap";
      pre.innerHTML = "<pre class=\"pv-text\"></pre>";
      pre.firstChild.textContent = txt.length > MAX
        ? txt.slice(0, MAX) + "\n\n… (" + fmtBytes(txt.length) + " — dipotong, unduh untuk lihat semua)"
        : txt;
      body.innerHTML = "";
      body.appendChild(pre);
    }).catch(() => {
      body.innerHTML = '<div class="pv-center"><span class="big">⚠</span>gagal memuat teks</div>';
    });
  } else if (t.cat === "archive" && item.id && item.path) {
    body.innerHTML = '<div class="pv-center"><span class="spin">◐</span> membuka arsip…</div>';
    api("/api/artifact/" + encodeURIComponent(item.id) + "/archive").then((listing) => {
      if (state.preview.item !== item) return;
      renderArchiveListing(listing);
    }).catch((e) => {
      body.innerHTML = '<div class="pv-center"><span class="big">🗜</span>'
        + "gagal membuka arsip: " + esc(e.message)
        + "<br><span class=\"small muted\">unduh berkas untuk membuka isinya</span></div>";
    });
  } else {
    body.innerHTML = '<div class="pv-center"><span class="big">' + CAT_ICON[t.cat] + "</span>"
      + "<div><b>" + esc(name) + "</b></div>"
      + "<div class=\"small muted\">pratinjau tidak tersedia untuk jenis ini — unduh untuk membuka</div></div>";
  }
  renderPreviewStrip();
}

function renderArchiveListing(listing) {
  const body = $("#preview-body");
  const rows = listing.entries || [];
  const dirs = rows.filter((r) => r.is_dir);
  const files = rows.filter((r) => !r.is_dir);
  const sorted = [...dirs, ...files];
  body.innerHTML = "<table class=\"arc-table\"><thead><tr>"
    + "<th>Nama</th><th style=\"width:90px\">Ukuran</th><th style=\"width:90px\">Terpadat</th></tr></thead><tbody>"
    + (sorted.length ? sorted.map((r) =>
        '<tr' + (r.is_dir ? ' class="is-dir"' : "") + "><td class=\"arc-name\">"
        + (r.is_dir ? "📁 " : "") + esc(r.name) + "</td>"
        + "<td class=\"mono small\">" + (r.is_dir ? "–" : fmtBytes(r.size)) + "</td>"
        + "<td class=\"mono small muted\">" + (r.is_dir ? "–" : fmtBytes(r.compressed)) + "</td></tr>").join("")
      : '<tr><td colspan="3" class="arc-note">arsip kosong</td></tr>')
    + "</tbody></table>"
    + (listing.truncated
      ? '<div class="arc-note">ditampilkan ' + rows.length + " dari " + (listing.total ?? "lebih") + " entri — daftar dipotong</div>"
      : '<div class="arc-note">' + rows.length + " entri · format " + esc(listing.format) + "</div>");
}

/* ================================================================ open chat */

function showWelcome() {
  state.currentId = null;
  state.detail = null;
  clearInterval(state.chatTimer);
  state.chatTimer = null;
  $("#chat-head").classList.add("hidden");
  $("#thread").classList.add("hidden");
  $("#welcome").classList.remove("hidden");
  renderSidebar();
  renderPreviewStrip();
}

async function openChat(id) {
  if (state.currentId === id) return;
  state.currentId = id;
  state.detail = null;
  state.detailJson = "";
  state._lastPoll = 0;
  clearInterval(state.chatTimer);
  /* ganti chat: panel preview kembali netral (bukan sisa artifact chat lama) */
  setPreviewOpen(false);
  state.preview.item = null;
  $("#preview-body").innerHTML = "";
  $("#chat-head").classList.remove("hidden");
  $("#thread").classList.remove("hidden");
  $("#welcome").classList.add("hidden");
  $("#messages").innerHTML = '<div class="pv-center"><span class="spin" style="font-size:22px">◐</span> memuat chat…</div>';
  renderSidebar();
  await pollDetail(true);
  scheduleChatTimer();
}

async function pollDetail(first) {
  const id = state.currentId;
  if (!id || document.hidden) return;
  let d;
  try {
    d = await api("/api/mission/" + encodeURIComponent(id));
  } catch (e) {
    if (first) { toast("chat tidak ditemukan: " + e.message, "err"); showWelcome(); }
    return;
  }
  if (state.currentId !== id) return; // pindah chat saat fetch berjalan
  const json = JSON.stringify(d);
  if (json !== state.detailJson || first) {
    const prev = state.prevStatus[id];
    state.detail = d;
    state.detailJson = json;
    updateChatHead(d);
    renderThread();
    wireArtifactCards();
    renderPreviewStrip();
    const st = d.mission.status;
    if (prev && ACTIVE_STATUSES.has(prev) && !ACTIVE_STATUSES.has(st)) {
      onMissionFinished(d);
    }
    state.prevStatus[id] = st;
  }
}

function updateChatHead(d) {
  const m = d.mission;
  const goal = String(m.raw_input || "").split("\n\nLampiran berkas:")[0];
  $("#chat-title").textContent = goal || m.id;
  $("#chat-sub").textContent = shortId(m.id) + " · " + (STATUS_LABEL[m.status] || m.status);
  const arts = (d.artifacts || []).length;
  const badge = $("#preview-count-badge");
  badge.textContent = arts;
  badge.classList.toggle("hidden", !arts);
  const zipBtn = $("#download-zip-btn");
  if (arts) {
    zipBtn.classList.remove("hidden");
    zipBtn.title = "Unduh " + arts + " artifact sebagai ZIP";
  } else {
    zipBtn.classList.add("hidden");
  }
}

function onMissionFinished(d) {
  const st = d.mission.status;
  if (st === "completed" && (d.artifacts || []).length) {
    toast("misi selesai — " + d.artifacts.length + " artifact siap dilihat", "ok");
    if (!state.preview.open) openPreview(d.artifacts[0]);
  } else if (st === "completed") {
    toast("misi selesai (tanpa artifact)", "ok");
  } else if (st === "failed") {
    toast("misi gagal — lihat detail di kartu progres", "err");
  }
  refreshChats();
}

function scheduleChatTimer() {
  clearInterval(state.chatTimer);
  state.chatTimer = setInterval(async () => {
    const active = state.detail && ACTIVE_STATUSES.has(state.detail.mission.status);
    // aktif: 2,5 dtk (progres live) · selesai: 15 dtk (deteksi resume dari terminal)
    if (!document.hidden && (active || Date.now() - (state._lastPoll || 0) > 14000)) {
      state._lastPoll = Date.now();
      await pollDetail(false);
    }
  }, 2500);
}

/* ================================================================ komposer */

function autosize() {
  const ta = $("#composer-input");
  ta.style.height = "auto";
  ta.style.height = Math.min(ta.scrollHeight, 150) + "px";
  $("#send-btn").disabled = !ta.value.trim() || state.sending || state.uploading;
}

function renderTray() {
  const tray = $("#attach-tray");
  if (!state.attachments.length) {
    tray.classList.add("hidden");
    tray.innerHTML = "";
    return;
  }
  tray.classList.remove("hidden");
  tray.innerHTML = state.attachments.map((f, i) =>
    '<div class="tray-chip" title="' + esc(f.name) + '">'
    + "<span class=\"t-name\">📎 " + esc(f.name) + "</span>"
    + '<span class="t-size">' + fmtBytes(f.size) + "</span>"
    + '<button class="t-x" data-i="' + i + '" title="buang">✕</button></div>').join("");
  $$("#attach-tray .t-x").forEach((b) => {
    b.addEventListener("click", () => {
      state.attachments.splice(Number(b.dataset.i), 1);
      renderTray();
    });
  });
}

function addFiles(files) {
  const MAX_FILES = 10, MAX_SIZE = 50 * 1024 * 1024;
  for (const file of files) {
    if (state.attachments.length >= MAX_FILES) {
      toast("maksimal " + MAX_FILES + " lampiran per misi", "err");
      break;
    }
    if (file.size > MAX_SIZE) {
      toast('"' + file.name + '" terlalu besar (maks 50 MB)', "err");
      continue;
    }
    state.attachments.push({ file, name: file.name, size: file.size });
  }
  renderTray();
}

async function uploadAttachment(att) {
  const res = await fetch("/api/uploads?name=" + encodeURIComponent(att.name), {
    method: "PUT",
    headers: { "Content-Type": "application/octet-stream" },
    body: att.file,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || "HTTP " + res.status);
  return data; // {id, name, size, url}
}

async function sendChat() {
  const ta = $("#composer-input");
  const goal = ta.value.trim();
  if (!goal || state.sending) return;
  state.sending = true;
  $("#send-btn").disabled = true;
  try {
    let fullGoal = goal;
    if (state.attachments.length) {
      state.uploading = true;
      const uploaded = [];
      for (const att of state.attachments) {
        try {
          uploaded.push(await uploadAttachment(att));
        } catch (e) {
          toast("gagal upload " + att.name + ": " + e.message, "err");
        }
      }
      state.uploading = false;
      if (uploaded.length) {
        fullGoal = goal + "\n\nLampiran berkas: " + uploaded.map((u) => u.name).join(", ");
      }
    }
    await api("/api/missions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ goal: fullGoal }),
    });
    ta.value = "";
    autosize();
    state.attachments = [];
    renderTray();
    toast("misi dikirim — swarm sedang merencanakan…", "ok");
    await waitForNewMission(fullGoal);
  } catch (e) {
    toast("gagal mengirim: " + e.message, "err");
  } finally {
    state.sending = false;
    state.uploading = false;
    autosize();
  }
}

/* tunggu misi baru muncul di daftar lalu buka chat-nya;
   bila subprocess gagal (ui_mission_failed) tampilkan error ke user */
async function waitForNewMission(goal) {
  const prefix = goal.split("\n")[0].slice(0, 40);
  for (let i = 0; i < 25; i++) {
    await new Promise((r) => setTimeout(r, 900));
    try {
      state.chats = await api("/api/missions?limit=100");
      const found = state.chats.find((c) => String(c.goal || "").startsWith(prefix));
      if (found) {
        renderSidebar();
        openChat(found.id);
        return;
      }
      const evs = await api("/api/events?limit=20");
      const failed = evs.find((ev) =>
        ev.kind === "ui_mission_failed"
        && typeof ev.payload === "object" && ev.payload
        && String(ev.payload.goal || "").startsWith(prefix));
      if (failed) {
        toast("misi gagal dijalankan — cek terminal `mais plan` / keys.env", "err");
        return;
      }
    } catch { /* coba lagi */ }
    renderSidebar();
  }
  toast("misi masih disiapkan — muat ulang daftar chat nanti", "");
}

/* ================================================================ wire & init */

function wire() {
  /* sidebar */
  $("#new-chat-btn").addEventListener("click", showWelcome);
  $("#new-chat-mini").addEventListener("click", showWelcome);
  $("#chat-search").addEventListener("input", renderSidebar);
  $("#sidebar-collapse").addEventListener("click", () => {
    document.getElementById("app").classList.add("side-collapsed");
    try { localStorage.setItem("mais.side-collapsed", "1"); } catch { }
  });
  $("#sidebar-expand").addEventListener("click", () => {
    document.getElementById("app").classList.remove("side-collapsed");
    try { localStorage.removeItem("mais.side-collapsed"); } catch { }
  });

  /* header chat */
  $("#download-zip-btn").addEventListener("click", () => {
    if (state.currentId) {
      window.location.href = "/api/mission/" + encodeURIComponent(state.currentId) + "/artifacts.zip";
    }
  });
  $("#preview-toggle").addEventListener("click", () => {
    if (state.preview.open) {
      closePreview();
    } else {
      const arts = (state.detail && state.detail.artifacts) || [];
      if (arts.length) openPreview(arts[0]);
      else {
        setPreviewOpen(true);
        $("#preview-title").textContent = "Hasil";
        $("#preview-kind-badge").textContent = "—";
        $("#preview-download").classList.add("hidden");
        $("#preview-meta").classList.add("hidden");
        $("#preview-strip-wrap").classList.add("hidden");
        $("#preview-body").innerHTML = '<div class="pv-center"><span class="big">⬡</span>'
          + '<div>belum ada artifact</div><div class="small muted">hasil misi akan muncul di sini setelah selesai</div></div>';
      }
    }
  });
  $("#preview-close").addEventListener("click", closePreview);

  /* komposer */
  const ta = $("#composer-input");
  ta.addEventListener("input", autosize);
  ta.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      sendChat();
    }
  });
  $("#send-btn").addEventListener("click", sendChat);
  $("#attach-btn").addEventListener("click", () => $("#attach-input").click());
  $("#attach-input").addEventListener("change", (ev) => {
    addFiles(Array.from(ev.target.files || []));
    ev.target.value = "";
  });

  /* drag & drop berkas ke komposer */
  const composer = $("#composer");
  ["dragenter", "dragover"].forEach((evName) => {
    composer.addEventListener(evName, (ev) => {
      ev.preventDefault();
      composer.style.borderColor = "#22d3ee";
    });
  });
  ["dragleave", "drop"].forEach((evName) => {
    composer.addEventListener(evName, (ev) => {
      ev.preventDefault();
      composer.style.borderColor = "";
    });
  });
  composer.addEventListener("drop", (ev) => {
    if (ev.dataTransfer && ev.dataTransfer.files.length) {
      addFiles(Array.from(ev.dataTransfer.files));
    }
  });

  /* saran di layar sambutan */
  $("#welcome-sugs").innerHTML = SUGGESTIONS.map((s, i) =>
    '<div class="sug-card" data-i="' + i + '"><div class="sug-ico">' + s.ico + "</div>"
    + '<div class="sug-title">' + esc(s.title) + "</div>"
    + '<div class="sug-sub">' + esc(s.sub) + "</div></div>").join("");
  $$("#welcome-sugs .sug-card").forEach((el) => {
    el.addEventListener("click", () => {
      ta.value = SUGGESTIONS[Number(el.dataset.i)].goal;
      autosize();
      ta.focus();
    });
  });

  /* keyboard global */
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && state.preview.open) closePreview();
  });

  /* hentikan polling ketika tab tersembunyi (hemat), lanjut saat kembali */
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshChats();
      if (state.currentId) pollDetail(false);
    }
  });

  /* sidebar collapse tersimpan */
  try {
    if (localStorage.getItem("mais.side-collapsed") === "1") {
      document.getElementById("app").classList.add("side-collapsed");
    }
  } catch { }
}

async function init() {
  wire();
  autosize();
  await refreshChats();
  refreshStatus();
  setInterval(refreshStatus, 20000);
  scheduleListTimer();
}

init();
