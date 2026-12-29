/* dag.js — render graf DAG misi ke SVG (layout berlapis, murni vanilla). */
"use strict";
window.MAISDAG = (function () {

  const NODE_W = 168;   // lebar kotak node
  const NODE_H = 46;    // tinggi kotak node
  const GAP_X = 86;     // jarak antar kolom (level ketergantungan)
  const GAP_Y = 26;     // jarak antar baris dalam satu level
  const PAD = 34;       // bingkai dalam SVG

  // Warna aksen per state node (selaras kelas badge CSS).
  const STATE_COLOR = {
    pending: "#9aa7bd", ready: "#7dd3fc", running: "#fbbf24",
    verifying: "#a78bfa", passed: "#34d399", failed: "#f87171",
    blocked: "#fda4af", interrupted: "#fb923c", dead_letter: "#ef4444",
    deferred: "#94a3b8",
  };

  function nodeColor(state) {
    return STATE_COLOR[state] || "#9aa7bd";
  }

  function escapeXml(s) {
    return String(s).replace(/[<>&"']/g, (c) => (
      { "<": "&lt;", ">": "&gt;", "&": "&amp;", '"': "&quot;", "'": "&apos;" }[c]
    ));
  }

  function truncate(s, n) {
    s = String(s || "");
    return s.length > n ? s.slice(0, n - 1) + "…" : s;
  }

  /* Level node = panjang jalur terpanjang dari akar (topologi kiri→kanan). */
  function layoutLevels(nodes, edges) {
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const incoming = new Map(nodes.map((n) => [n.id, []]));
    edges.forEach((e) => {
      if (incoming.has(e.dst_node) && byId.has(e.src_node)) {
        incoming.get(e.dst_node).push(e.src_node);
      }
    });
    const level = new Map();
    function depth(id, seen) {
      if (level.has(id)) return level.get(id);
      if (seen.has(id)) return 0; // tahan siklus (seharusnya tak ada — is_acyclic)
      seen.add(id);
      const parents = incoming.get(id) || [];
      const d = parents.length === 0
        ? 0
        : 1 + Math.max(...parents.map((p) => depth(p, seen)));
      seen.delete(id);
      level.set(id, d);
      return d;
    }
    nodes.forEach((n) => depth(n.id, new Set()));
    return level;
  }

  /* Baris dalam satu level: urut agar edge minim silang (heuristik: indeks asal). */
  function orderRows(nodes, edges, level) {
    const rows = new Map();
    const byId = new Map(nodes.map((n) => [n.id, n]));
    const firstParent = new Map();
    edges.forEach((e) => {
      if (!firstParent.has(e.dst_node) && byId.has(e.src_node)) {
        firstParent.set(e.dst_node, e.src_node);
      }
    });
    const ordered = [...nodes].sort((a, b) => {
      const la = level.get(a.id), lb = level.get(b.id);
      if (la !== lb) return la - lb;
      const pa = level.get(firstParent.get(a.id) || "") ?? 0;
      const pb = level.get(firstParent.get(b.id) || "") ?? 0;
      if (pa !== pb) return pa - pb;
      return String(a.created_at || "").localeCompare(String(b.created_at || ""));
    });
    ordered.forEach((n) => {
      const lv = level.get(n.id);
      if (!rows.has(lv)) rows.set(lv, []);
      rows.get(lv).push(n);
    });
    return rows;
  }

  /* Posisi (x, y) setiap node + dimensi kanvas. */
  function positions(nodes, edges) {
    const level = layoutLevels(nodes, edges);
    const rows = orderRows(nodes, edges, level);
    const pos = new Map();
    rows.forEach((rowNodes, lv) => {
      rowNodes.forEach((n, i) => {
        pos.set(n.id, {
          x: PAD + lv * (NODE_W + GAP_X),
          y: PAD + i * (NODE_H + GAP_Y),
        });
      });
    });
    let maxLevel = 0, maxRow = 0;
    rows.forEach((rowNodes, lv) => {
      maxLevel = Math.max(maxLevel, lv);
      maxRow = Math.max(maxRow, rowNodes.length);
    });
    return {
      pos,
      width: PAD * 2 + (maxLevel + 1) * NODE_W + maxLevel * GAP_X,
      height: PAD * 2 + (maxRow + 0) * NODE_H + (maxRow - 1 + 1) * GAP_Y,
    };
  }

  function edgePath(a, b) {
    // Bezier lembut dari sisi kanan sumber ke sisi kiri tujuan.
    const x1 = a.x + NODE_W, y1 = a.y + NODE_H / 2;
    const x2 = b.x, y2 = b.y + NODE_H / 2;
    const mx = Math.max(28, (x2 - x1) / 2);
    return `M ${x1} ${y1} C ${x1 + mx} ${y1}, ${x2 - mx} ${y2}, ${x2} ${y2}`;
  }

  /* Render DAG ke container; onNodeClick(node) dipanggil saat kotak diklik. */
  function render(container, nodes, edges, onNodeClick) {
    container.innerHTML = "";
    if (!nodes || !nodes.length) {
      container.innerHTML =
        '<div class="empty"><div class="big">⬡</div>belum ada node — misi belum direncanakan</div>';
      return;
    }
    const { pos, width, height } = positions(nodes, edges);
    const nodeById = new Map(nodes.map((n) => [n.id, n]));

    const svgNS = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(svgNS, "svg");
    svg.setAttribute("width", String(Math.max(width, 300)));
    svg.setAttribute("height", String(Math.max(height, 120)));
    svg.setAttribute("viewBox", `0 0 ${Math.max(width, 300)} ${Math.max(height, 120)}`);

    // Edge dulu (di bawah kotak).
    edges.forEach((e) => {
      const a = pos.get(e.src_node), b = pos.get(e.dst_node);
      if (!a || !b) return;
      const path = document.createElementNS(svgNS, "path");
      path.setAttribute("d", edgePath(a, b));
      const srcDone = nodeById.get(e.src_node)?.state === "passed";
      path.setAttribute("class", "dag-edge" + (srcDone ? " done" : "")
        + (e.edge_type && e.edge_type !== "dependency" ? " " + e.edge_type : ""));
      svg.appendChild(path);
    });

    // Node.
    nodes.forEach((n) => {
      const p = pos.get(n.id);
      const g = document.createElementNS(svgNS, "g");
      g.setAttribute("class", "dag-node");
      g.dataset.nodeId = n.id;
      const rect = document.createElementNS(svgNS, "rect");
      rect.setAttribute("x", String(p.x));
      rect.setAttribute("y", String(p.y));
      rect.setAttribute("width", String(NODE_W));
      rect.setAttribute("height", String(NODE_H));
      rect.setAttribute("rx", "9");
      rect.setAttribute("stroke", nodeColor(n.state));
      if (n.state === "running") {
        rect.setAttribute("stroke-width", "2.4");
      }
      g.appendChild(rect);

      const title = document.createElementNS(svgNS, "text");
      title.setAttribute("x", String(p.x + 12));
      title.setAttribute("y", String(p.y + 19));
      title.textContent = truncate(n.title || n.id, 22);
      g.appendChild(title);

      const sub = document.createElementNS(svgNS, "text");
      sub.setAttribute("class", "dag-sub");
      sub.setAttribute("x", String(p.x + 12));
      sub.setAttribute("y", String(p.y + 34));
      sub.textContent = `${n.node_type} · ${n.state}` + (n.attempt ? ` · coba ${n.attempt}` : "");
      g.appendChild(sub);

      g.addEventListener("click", () => onNodeClick && onNodeClick(n));
      svg.appendChild(g);
    });

    container.appendChild(svg);
  }

  return { render, nodeColor, layoutLevels, truncate, NODE_W, NODE_H };
})();
