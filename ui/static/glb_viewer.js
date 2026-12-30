/* glb_viewer.js — MAIS Control Center: viewer 3D offline (WebGL murni).
 *
 * Mendukung: .glb (binary glTF 2.0 — posisi/normals/indeks/material dasar +
 * hierarki node TRS), .stl (biner & ASCII), .obj. Tanpa CDN/library —
 * cukup fetch() + WebGL1 + Pointer Events. API:
 *
 *   const h = MAIS3D.mount(container, url, ext);   // ext: "glb"|"stl"|"obj"
 *   h.ready.catch(err => ...);                      // gagal parse
 *   h.dispose();                                    // bebaskan GL & listener
 */
"use strict";
(function () {
  /* ------------------------------------------------------------ util math */

  const M4 = {
    identity: () => new Float32Array([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1]),
    mul(a, b) { // out = a * b (kolom-major, gaya WebGL)
      const o = new Float32Array(16);
      for (let c = 0; c < 4; c++) {
        for (let r = 0; r < 4; r++) {
          o[c * 4 + r] =
            a[r] * b[c * 4] + a[4 + r] * b[c * 4 + 1] +
            a[8 + r] * b[c * 4 + 2] + a[12 + r] * b[c * 4 + 3];
        }
      }
      return o;
    },
    perspective(fovY, aspect, near, far) {
      const f = 1 / Math.tan(fovY / 2), nf = 1 / (near - far);
      return new Float32Array([
        f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) * nf, -1,
        0, 0, 2 * far * near * nf, 0,
      ]);
    },
    lookAt(eye, target, up) {
      let zx = eye[0] - target[0], zy = eye[1] - target[1], zz = eye[2] - target[2];
      let zl = Math.hypot(zx, zy, zz) || 1;
      zx /= zl; zy /= zl; zz /= zl;
      let xx = up[1] * zz - up[2] * zy, xy = up[2] * zx - up[0] * zz, xz = up[0] * zy - up[1] * zx;
      let xl = Math.hypot(xx, xy, xz) || 1;
      xx /= xl; xy /= xl; xz /= xl;
      const yx = zy * xz - zz * xy, yy = zz * xx - zx * xz, yz = zx * xy - zy * xx;
      return new Float32Array([
        xx, yx, zx, 0, xy, yy, zy, 0, xz, yz, zz, 0,
        -(xx * eye[0] + xy * eye[1] + xz * eye[2]),
        -(yx * eye[0] + yy * eye[1] + yz * eye[2]),
        -(zx * eye[0] + zy * eye[1] + zz * eye[2]), 1,
      ]);
    },
    fromTRS(t, q, s) {
      const [x, y, z, w] = q;
      const x2 = x + x, y2 = y + y, z2 = z + z;
      const xx = x * x2, xy = x * y2, xz = x * z2, yy = y * y2, yz = y * z2, zz = z * z2;
      const wx = w * x2, wy = w * y2, wz = w * z2;
      const m = M4.identity();
      m[0] = (1 - (yy + zz)) * s[0]; m[1] = (xy + wz) * s[0]; m[2] = (xz - wy) * s[0];
      m[4] = (xy - wz) * s[1]; m[5] = (1 - (xx + zz)) * s[1]; m[6] = (yz + wx) * s[1];
      m[8] = (xz + wy) * s[2]; m[9] = (yz - wx) * s[2]; m[10] = (1 - (xx + yy)) * s[2];
      m[12] = t[0]; m[13] = t[1]; m[14] = t[2];
      return m;
    },
    transformVec(m, v) {
      return [
        m[0] * v[0] + m[4] * v[1] + m[8] * v[2] + m[12],
        m[1] * v[0] + m[5] * v[1] + m[9] * v[2] + m[13],
        m[2] * v[0] + m[6] * v[1] + m[10] * v[2] + m[14],
      ];
    },
  };

  /* ------------------------------------------------------------ parser GLB */

  const COMPONENT_SIZE = { 5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4 };
  const NUM_COMPONENTS = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4, MAT2: 4, MAT3: 9, MAT4: 16 };

  function readAccessor(dv, gltf, binOffset, binLength, accessor) {
    const view = gltf.bufferViews[accessor.bufferView] || {};
    const compSize = COMPONENT_SIZE[accessor.componentType];
    const nComp = NUM_COMPONENTS[accessor.type];
    if (!compSize || !nComp) throw new Error("accessor tidak dikenal: " + accessor.type);
    let byteOff = (view.byteOffset || 0) + (accessor.byteOffset || 0);
    if ((view.buffer || 0) !== 0) throw new Error("hanya buffer 0 (GLB) didukung");
    if (view.byteStride && view.byteStride !== nComp * compSize) {
      throw new Error("accessor interleaved belum didukung");
    }
    if (byteOff + accessor.count * nComp * compSize > binLength) {
      throw new Error("accessor melebihi chunk BIN");
    }
    const out = new Array(accessor.count);
    const little = true;
    for (let i = 0; i < accessor.count; i++) {
      const item = new Array(nComp);
      for (let j = 0; j < nComp; j++) {
        const off = binOffset + byteOff + (i * nComp + j) * compSize;
        switch (accessor.componentType) {
          case 5120: item[j] = dv.getInt8(off); break;
          case 5121: item[j] = dv.getUint8(off); break;
          case 5122: item[j] = dv.getInt16(off, little); break;
          case 5123: item[j] = dv.getUint16(off, little); break;
          case 5125: item[j] = dv.getUint32(off, little); break;
          default: item[j] = dv.getFloat32(off, little);
        }
      }
      out[i] = item;
    }
    return out;
  }

  function parseGLB(buffer) {
    const dv = new DataView(buffer);
    if (dv.getUint32(0, true) !== 0x46546c67) throw new Error("bukan berkas GLB (magic salah)");
    const totalLen = dv.getUint32(8, true);
    if (totalLen > buffer.byteLength) throw new Error("GLB terpotong");
    let off = 12, json = null, binOffset = -1, binLength = 0;
    while (off + 8 <= totalLen) {
      const len = dv.getUint32(off, true);
      const type = dv.getUint32(off + 4, true);
      const dataStart = off + 8;
      if (dataStart + len > totalLen) throw new Error("chunk GLB melebihi panjang berkas");
      if (type === 0x4e4f534a) { // "JSON"
        json = JSON.parse(new TextDecoder().decode(new Uint8Array(buffer, dataStart, len)));
      } else if (type === 0x004e4942) { // "BIN\0"
        binOffset = dataStart; binLength = len;
      }
      off = dataStart + len + ((len % 4) ? (4 - (len % 4)) : 0);
    }
    if (!json) throw new Error("chunk JSON tidak ada");
    if (binOffset < 0) { binOffset = 0; binLength = 0; }
    const gltf = json;

    const getAttr = (prim, name) => {
      const idx = prim.attributes && prim.attributes[name];
      return idx === undefined ? null : readAccessor(dv, gltf, binOffset, binLength, gltf.accessors[idx]);
    };

    const meshes = [];
    const worldOf = (local, parentWorld) => (parentWorld ? M4.mul(parentWorld, local) : local);
    const walk = (nodeIdx, parentWorld) => {
      const node = gltf.nodes && gltf.nodes[nodeIdx];
      if (!node) return;
      let local = M4.identity();
      if (node.matrix) {
        local = new Float32Array(node.matrix);
      } else {
        local = M4.fromTRS(
          node.translation || [0, 0, 0],
          node.rotation || [0, 0, 0, 1],
          node.scale || [1, 1, 1]
        );
      }
      const world = worldOf(local, parentWorld);
      if (node.mesh !== undefined && gltf.meshes && gltf.meshes[node.mesh]) {
        for (const prim of gltf.meshes[node.mesh].primitives || []) {
          const positions = getAttr(prim, "POSITION");
          if (!positions) continue; // tanpa posisi tak bisa digambar
          let normals = getAttr(prim, "NORMAL");
          if (!normals) normals = flatNormals(positions, prim.indices
            ? indexList(readAccessor(dv, gltf, binOffset, binLength, gltf.accessors[prim.indices]))
            : null);
          const colors = getAttr(prim, "COLOR_0");
          const mat = (prim.material !== undefined && gltf.materials)
            ? gltf.materials[prim.material] : null;
          const base = mat && mat.pbrMetallicRoughness && mat.pbrMetallicRoughness.baseColorFactor
            ? mat.pbrMetallicRoughness.baseColorFactor : [0.72, 0.78, 0.86, 1];
          meshes.push({
            positions, normals, colors,
            indices: prim.indices !== undefined
              ? indexList(readAccessor(dv, gltf, binOffset, binLength, gltf.accessors[prim.indices]))
              : null,
            color: [base[0] || 0.7, base[1] || 0.7, base[2] || 0.7],
            matrix: world,
          });
        }
      }
      for (const child of node.children || []) walk(child, world);
    };
    const scene = (gltf.scenes && gltf.scenes[gltf.scene || 0]) || null;
    const roots = scene && scene.nodes ? scene.nodes
      : (gltf.nodes || []).map((_, i) => i);
    if (!roots.length && gltf.meshes) {
      // tanpa scene/node: render mesh pertama datar
      for (const mesh of gltf.meshes) for (const prim of mesh.primitives || []) {
        const positions = getAttr(prim, "POSITION");
        if (!positions) continue;
        let normals = getAttr(prim, "NORMAL");
        if (!normals) normals = flatNormals(positions, prim.indices
          ? indexList(readAccessor(dv, gltf, binOffset, binLength, gltf.accessors[prim.indices]))
          : null);
        meshes.push({ positions, normals, colors: getAttr(prim, "COLOR_0"), indices: null,
                      color: [0.72, 0.78, 0.86], matrix: M4.identity() });
      }
    }
    roots.forEach((r) => walk(r, null));
    if (!meshes.length) throw new Error("GLB tidak punya mesh yang bisa dirender");
    return { meshes, triangles: meshes.reduce((a, m) =>
      a + (m.indices ? m.indices.length : m.positions.length) / 3, 0) };
  }

  function indexList(raw) {
    return raw.map((a) => a[0]);
  }

  function flatNormals(positions, indices) {
    const n = new Array(positions.length);
    for (let i = 0; i < positions.length; i++) n[i] = [0, 0, 0];
    const acc = (i, nx, ny, nz) => { n[i][0] += nx; n[i][1] += ny; n[i][2] += nz; };
    const addFace = (ia, ib, ic) => {
      const a = positions[ia], b = positions[ib], c = positions[ic];
      const ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
      const vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
      const nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      acc(ia, nx, ny, nz); acc(ib, nx, ny, nz); acc(ic, nx, ny, nz);
    };
    if (indices) {
      for (let t = 0; t < indices.length; t += 3) addFace(indices[t], indices[t + 1], indices[t + 2]);
    } else {
      for (let t = 0; t + 2 < positions.length; t += 3) addFace(t, t + 1, t + 2);
    }
    return n.map((v) => {
      const l = Math.hypot(v[0], v[1], v[2]) || 1;
      return [v[0] / l, v[1] / l, v[2] / l];
    });
  }

  /* ------------------------------------------------------------ parser STL/OBJ */

  function parseSTL(buffer) {
    const dv = new DataView(buffer);
    const nTri = dv.byteLength >= 84 ? dv.getUint32(80, true) : 0;
    if (nTri > 0 && 84 + nTri * 50 === dv.byteLength) { // biner
      const positions = new Array(nTri * 3);
      for (let t = 0; t < nTri; t++) {
        const base = 84 + t * 50 + 12; // lewati normal per-facet
        for (let v = 0; v < 3; v++) {
          const o = base + v * 12;
          positions[t * 3 + v] = [dv.getFloat32(o, true), dv.getFloat32(o + 4, true), dv.getFloat32(o + 8, true)];
        }
      }
      return { meshes: [{ positions, normals: flatNormals(positions, null), colors: null,
                          indices: null, color: [0.72, 0.78, 0.86], matrix: M4.identity() }],
               triangles: nTri };
    }
    const text = new TextDecoder().decode(buffer); // ASCII
    const verts = [];
    const re = /vertex\s+([-\d.eE+]+)\s+([-\d.eE+]+)\s+([-\d.eE+]+)/g;
    let m;
    while ((m = re.exec(text))) verts.push([+m[1], +m[2], +m[3]]);
    if (verts.length < 3 || verts.length % 3 !== 0) throw new Error("STL ASCII tidak valid");
    return { meshes: [{ positions: verts, normals: flatNormals(verts, null), colors: null,
                        indices: null, color: [0.72, 0.78, 0.86], matrix: M4.identity() }],
             triangles: verts.length / 3 };
  }

  function parseOBJ(text) {
    const v = [], vn = [], faces = [];
    for (const line of text.split(/\r?\n/)) {
      const p = line.trim().split(/\s+/);
      if (p[0] === "v") v.push([+p[1], +p[2], +p[3]]);
      else if (p[0] === "vn") vn.push([+p[1], +p[2], +p[3]]);
      else if (p[0] === "f") {
        const idx = p.slice(1).map((tok) => {
          const parts = tok.split("/");
          return { v: parseInt(parts[0], 10), n: parts[2] ? parseInt(parts[2], 10) : null };
        });
        for (let i = 1; i + 1 < idx.length; i++) faces.push(idx[0], idx[i], idx[i + 1]); // fan
      }
    }
    if (!v.length || !faces.length) throw new Error("OBJ kosong / tanpa face");
    const positions = [];
    const wantNormal = [];
    faces.forEach((spec) => {
      const vi = spec.v > 0 ? spec.v - 1 : v.length + spec.v; // indeks negatif = relatif
      positions.push(v[vi]);
      wantNormal.push(spec.n !== null && spec.n && vn[spec.n - 1] ? vn[spec.n - 1] : null);
    });
    // normal: pakai vn bila ada per-corner, selebihnya normal face (flat).
    const normals = wantNormal.slice();
    for (let i = 0; i + 2 < positions.length; i += 3) {
      const [a, b, c] = [positions[i], positions[i + 1], positions[i + 2]];
      const ux = b[0] - a[0], uy = b[1] - a[1], uz = b[2] - a[2];
      const vx = c[0] - a[0], vy = c[1] - a[1], vz = c[2] - a[2];
      let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
      const l = Math.hypot(nx, ny, nz) || 1;
      nx /= l; ny /= l; nz /= l;
      for (let j = 0; j < 3; j++) {
        if (!normals[i + j]) normals[i + j] = [nx, ny, nz];
      }
    }
    return { meshes: [{ positions, normals, colors: null, indices: null,
                        color: [0.72, 0.78, 0.86], matrix: M4.identity() }],
             triangles: positions.length / 3 };
  }

  /* ------------------------------------------------------------ renderer */

  const VSH = `
attribute vec3 aPos; attribute vec3 aNor; attribute vec3 aCol;
uniform mat4 uMVP; uniform mat4 uModel;
varying vec3 vNor; varying vec3 vCol;
void main() {
  gl_Position = uMVP * vec4(aPos, 1.0);
  vNor = normalize(mat3(uModel[0].xyz, uModel[1].xyz, uModel[2].xyz) * aNor);
  vCol = aCol;
}`;

  const FSH = `
precision mediump float;
varying vec3 vNor; varying vec3 vCol;
void main() {
  vec3 n = normalize(vNor);
  vec3 l1 = normalize(vec3(0.5, 0.85, 0.55));
  vec3 l2 = normalize(vec3(-0.6, 0.25, -0.5));
  float diff = max(dot(n, l1), 0.0) * 0.72 + max(dot(n, l2), 0.0) * 0.22;
  float rim = pow(1.0 - abs(n.z), 2.0) * 0.12;
  vec3 col = vCol * (0.30 + diff) + vec3(0.35, 0.8, 0.9) * rim;
  gl_FragColor = vec4(col, 1.0);
}`;

  function mount(container, url, ext) {
    container.innerHTML = "";
    const canvas = document.createElement("canvas");
    const overlay = document.createElement("div");
    overlay.className = "pv3d-tools";
    const hint = document.createElement("div");
    hint.className = "pv3d-hint";
    hint.textContent = "drag: putar · scroll: zoom · klik-kanan/shift: geser";
    const stats = document.createElement("div");
    stats.className = "pv3d-stats";
    stats.textContent = "memuat model…";
    const wrap = document.createElement("div");
    wrap.id = "pv-3d";
    wrap.appendChild(canvas);
    wrap.appendChild(overlay);
    wrap.appendChild(hint);
    wrap.appendChild(stats);
    container.appendChild(wrap);

    const gl = canvas.getContext("webgl", { antialias: true });
    if (!gl) {
      stats.textContent = "WebGL tidak tersedia di browser ini";
      return { ready: Promise.reject(new Error("WebGL tidak tersedia")), dispose() {} };
    }

    let disposed = false, rafId = 0, ro = null;

    function shader(type, src) {
      const sh = gl.createShader(type);
      gl.shaderSource(sh, src);
      gl.compileShader(sh);
      if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
        throw new Error(gl.getShaderInfoLog(sh) || "shader gagal compile");
      }
      return sh;
    }
    const prog = gl.createProgram();
    gl.attachShader(prog, shader(gl.VERTEX_SHADER, VSH));
    gl.attachShader(prog, shader(gl.FRAGMENT_SHADER, FSH));
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      throw new Error(gl.getProgramInfoLog(prog) || "program gagal link");
    }
    gl.useProgram(prog);
    const loc = {
      pos: gl.getAttribLocation(prog, "aPos"),
      nor: gl.getAttribLocation(prog, "aNor"),
      col: gl.getAttribLocation(prog, "aCol"),
      mvp: gl.getUniformLocation(prog, "uMVP"),
      model: gl.getUniformLocation(prog, "uModel"),
    };
    gl.enable(gl.DEPTH_TEST);
    gl.disable(gl.CULL_FACE); // winding GLB sering campur; gambar dua sisi

    // kamera orbit
    let yaw = 0.7, pitch = 0.42, dist = 5, target = [0, 0, 0];
    let autoRotate = true, dragging = false, lastX = 0, lastY = 0;
    let panMode = false;
    const pointers = new Map();
    let pinchDist = 0;

    const state = { meshes: [], radius: 1, triangles: 0 };

    function resetView() {
      const b = bounds(state.meshes);
      const cx = (b.min[0] + b.max[0]) / 2, cy = (b.min[1] + b.max[1]) / 2, cz = (b.min[2] + b.max[2]) / 2;
      target = [cx, cy, cz];
      state.radius = Math.max(
        b.max[0] - b.min[0], b.max[1] - b.min[1], b.max[2] - b.min[2], 0.001) / 2;
      dist = state.radius * 2.6;
      yaw = 0.7; pitch = 0.42;
    }

    function bounds(meshes) {
      const min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
      for (const mesh of meshes) {
        for (const p of mesh.positions) {
          const w = M4.transformVec(mesh.matrix, p);
          for (let i = 0; i < 3; i++) {
            if (w[i] < min[i]) min[i] = w[i];
            if (w[i] > max[i]) max[i] = w[i];
          }
        }
      }
      if (min[0] === Infinity) return { min: [-1, -1, -1], max: [1, 1, 1] };
      return { min, max };
    }

    /* kontrol pointer (mouse + sentuh) */
    canvas.addEventListener("contextmenu", (e) => e.preventDefault());
    canvas.addEventListener("pointerdown", (e) => {
      canvas.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      dragging = pointers.size === 1;
      panMode = e.button === 2 || e.button === 1 || e.shiftKey;
      if (pointers.size === 2) {
        const pts = Array.from(pointers.values());
        pinchDist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      }
    });
    canvas.addEventListener("pointermove", (e) => {
      if (!pointers.has(e.pointerId)) return;
      pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
      if (pointers.size === 2) { // pinch zoom
        const pts = Array.from(pointers.values());
        const d = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        if (pinchDist > 0) dist *= pinchDist / Math.max(d, 1);
        pinchDist = d;
        return;
      }
      if (!dragging) return;
      const dx = e.clientX - lastX, dy = e.clientY - lastY;
      lastX = e.clientX; lastY = e.clientY;
      if (panMode) {
        const scale = dist / canvas.clientHeight;
        const right = [Math.cos(yaw), 0, -Math.sin(yaw)];
        const fwd = [-Math.sin(yaw), 0, -Math.cos(yaw)];
        for (let i = 0; i < 3; i++) {
          target[i] += (-right[i] * dx + fwd[i] * dy) * scale;
        }
      } else {
        yaw -= dx * 0.008;
        pitch = Math.min(1.45, Math.max(-1.45, pitch + dy * 0.008));
      }
    });
    const upPtr = (e) => {
      pointers.delete(e.pointerId);
      dragging = false;
      pinchDist = 0;
    };
    canvas.addEventListener("pointerup", upPtr);
    canvas.addEventListener("pointercancel", upPtr);
    canvas.addEventListener("pointerleave", (e) => { if (!pointers.has(e.pointerId)) dragging = false; });
    canvas.addEventListener("wheel", (e) => {
      e.preventDefault();
      dist *= Math.exp(e.deltaY * 0.0012);
    }, { passive: false });

    /* tombol overlay */
    function toolBtn(svg, title, fn) {
      const b = document.createElement("button");
      b.className = "icon-btn";
      b.title = title;
      b.innerHTML = svg;
      b.addEventListener("click", fn);
      overlay.appendChild(b);
      return b;
    }
    const rotBtn = toolBtn(
      '<svg viewBox="0 0 24 24"><path d="M12 5V2L7 6l5 4V7a5 5 0 1 1-5 5H5a7 7 0 1 0 7-7z" fill="currentColor"/></svg>',
      "Putar otomatis on/off", () => { autoRotate = !autoRotate; rotBtn.classList.toggle("active"); });
    rotBtn.classList.add("active");
    toolBtn(
      '<svg viewBox="0 0 24 24"><path d="M12 4a8 8 0 1 1-8 8H2l3.5-4L9 12H6a6 6 0 1 0 6-6v-2z" fill="currentColor"/></svg>',
      "Reset kamera", () => resetView());

    /* grid lantai */
    let gridVbo = null, gridCount = 0;
    function buildGrid() {
      const r = Math.max(state.radius * 1.6, 1);
      const step = r / 5;
      const y = bounds(state.meshes).min[1];
      const pts = [];
      for (let i = -5; i <= 5; i++) {
        pts.push(-r, y, i * step, r, y, i * step);
        pts.push(i * step, y, -r, i * step, y, r);
      }
      gridCount = pts.length / 3;
      gridVbo = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, gridVbo);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(pts), gl.STATIC_DRAW);
    }

    /* loop render */
    function resize() {
      const dpr = window.devicePixelRatio || 1;
      const w = wrap.clientWidth || 300, h = wrap.clientHeight || 300;
      canvas.width = Math.round(w * dpr);
      canvas.height = Math.round(h * dpr);
      gl.viewport(0, 0, canvas.width, canvas.height);
    }

    function drawMesh(m) {
      const n = m.positions.length;
      const posArr = new Float32Array(n * 3);
      m.positions.forEach((p, i) => { posArr.set(p, i * 3); });
      const norArr = new Float32Array(n * 3);
      m.normals.forEach((v, i) => { norArr.set(v, i * 3); });
      const colArr = new Float32Array(n * 3);
      for (let i = 0; i < n; i++) {
        const c = (m.colors && m.colors[i]) ? m.colors[i] : m.color;
        colArr.set(c, i * 3);
      }
      const mk = (data) => {
        const buf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
        return buf;
      };
      const mesh = { vbo: mk(posArr), nbo: mk(norArr), cbo: mk(colArr), count: n, matrix: m.matrix };
      if (m.indices) {
        const idx = m.indices;
        const use32 = idx.some((v) => v > 65535);
        if (use32) {
          const ext = gl.getExtension("OES_element_index_uint");
          if (!ext) throw new Error("model terlalu besar (indeks 32-bit tak didukung)");
        }
        mesh.ebo = gl.createBuffer();
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, mesh.ebo);
        gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,
          use32 ? new Uint32Array(idx) : new Uint16Array(idx), gl.STATIC_DRAW);
        mesh.icount = idx.length;
        mesh.uses32 = use32;
      }
      return mesh;
    }

    function frame() {
      if (disposed) return;
      if (autoRotate && !dragging) yaw += 0.004;
      resize();
      const aspect = canvas.width / Math.max(1, canvas.height);
      const proj = M4.perspective(0.9, aspect, Math.max(state.radius / 100, 0.01), state.radius * 20);
      const eye = [
        target[0] + dist * Math.cos(pitch) * Math.sin(yaw),
        target[1] + dist * Math.sin(pitch),
        target[2] + dist * Math.cos(pitch) * Math.cos(yaw),
      ];
      const view = M4.lookAt(eye, target, [0, 1, 0]);
      const vp = M4.mul(proj, view);
      gl.clearColor(0.051, 0.059, 0.078, 1);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

      if (gridVbo) { // grid: shader sama, warna via aCol
        gl.bindBuffer(gl.ARRAY_BUFFER, gridVbo);
        gl.enableVertexAttribArray(loc.pos);
        gl.vertexAttribPointer(loc.pos, 3, gl.FLOAT, false, 0, 0);
        gl.disableVertexAttribArray(loc.nor);
        gl.disableVertexAttribArray(loc.col);
        gl.vertexAttrib3f(loc.nor, 0, 1, 0);
        gl.vertexAttrib3f(loc.col, 0.16, 0.19, 0.25);
        gl.uniformMatrix4fv(loc.mvp, false, vp);
        gl.uniformMatrix4fv(loc.model, false, M4.identity());
        gl.drawArrays(gl.LINES, 0, gridCount);
      }
      for (const mesh of state.meshes) {
        gl.bindBuffer(gl.ARRAY_BUFFER, mesh.vbo);
        gl.enableVertexAttribArray(loc.pos);
        gl.vertexAttribPointer(loc.pos, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, mesh.nbo);
        gl.enableVertexAttribArray(loc.nor);
        gl.vertexAttribPointer(loc.nor, 3, gl.FLOAT, false, 0, 0);
        gl.bindBuffer(gl.ARRAY_BUFFER, mesh.cbo);
        gl.enableVertexAttribArray(loc.col);
        gl.vertexAttribPointer(loc.col, 3, gl.FLOAT, false, 0, 0);
        gl.uniformMatrix4fv(loc.model, false, mesh.matrix);
        gl.uniformMatrix4fv(loc.mvp, false, M4.mul(vp, mesh.matrix));
        if (mesh.ebo) {
          gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, mesh.ebo);
          gl.drawElements(gl.TRIANGLES, mesh.icount, mesh.uses32 ? gl.UNSIGNED_INT : gl.UNSIGNED_SHORT, 0);
        } else {
          gl.drawArrays(gl.TRIANGLES, 0, mesh.count);
        }
      }
      rafId = requestAnimationFrame(frame);
    }

    const ready = (async () => {
      const res = await fetch(url);
      if (!res.ok) throw new Error("gagal memuat model: HTTP " + res.status);
      let parsed;
      if (ext === "stl") {
        parsed = parseSTL(await res.arrayBuffer());
      } else if (ext === "obj") {
        parsed = parseOBJ(await res.text());
      } else {
        parsed = parseGLB(await res.arrayBuffer());
      }
      state.meshes = parsed.meshes.map(drawMesh);
      state.triangles = parsed.triangles;
      resetView();
      buildGrid();
      stats.textContent = parsed.triangles.toLocaleString("id-ID") + " segitiga · ." + ext;
      ro = new ResizeObserver(() => resize());
      ro.observe(wrap);
    })();

    ready.catch((err) => {
      stats.textContent = "gagal memuat: " + (err && err.message ? err.message : err);
      stats.style.color = "#f87171";
    });

    rafId = requestAnimationFrame(frame);

    return {
      ready,
      dispose() {
        disposed = true;
        cancelAnimationFrame(rafId);
        if (ro) ro.disconnect();
        const lose = gl.getExtension("WEBGL_lose_context");
        if (lose) lose.loseContext();
        wrap.remove();
      },
    };
  }

  window.MAIS3D = { mount, parseGLB, parseSTL, parseOBJ };
})();
