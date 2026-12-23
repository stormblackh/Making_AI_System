---
name: session-memory
version: "0.1.0"
license: MIT
when_to_use: "Gunakan selama sesi berjalan dan saat wind-down: rawat session_state.md, timeline.md, files.md, handoff.md agar crash-recovery dan sesi lanjutan mulus."
description: "SOP memelihara memori sesi: kapan memperbarui session_state.md, timeline.md, files.md, handoff.md, format entri, dan prosedur resume."
tools: ["read", "write"]
x-mais:
  category: "endurance"
  applies_to_nodes: []
  trigger_patterns: ["session_state.md", "timeline.md", "files.md", "handoff.md", "wind-down", "resume"]
---

# Session Memory — SOP Pemeliharaan Memori Sesi

## Kapan dipakai

Sepanjang sesi 12-jam: setiap kejadian besar (transisi node, keputusan, blok)
wajib tercatat; wind-down wajib menulis handoff lengkap.

## Langkah

1. Lokasi wajib: `memory/session/<run_id>/` berisi tepat 4 file —
   `session_state.md`, `timeline.md`, `files.md`, `handoff.md`.
2. `session_state.md` — status sesi sekarang:
   - Header: run_id, waktu mulai, terakhir update, status (ACTIVE/PAUSED/
     COMPLETED/FAILED/RECOVERED), sesi 12-jam.
   - Update setiap ada perubahan status misi utama; format entri:
     `- [HH:MM] <bagian> perubahan: <ringkas>`.
3. `timeline.md` — kronologis kejadian penting:
   - Satu baris per kejadian: timestamp ISO, node/agent, ringkasan, hasil.
   - Tulis saat: node berpindah state, error edge-case (kode E-XXX),
     keputusan GoT orchestrator, dan kejadian recovery.
4. `files.md` — inventaris artifact:
   - Satu entri per file: path, sha256, ukuran, node pemilik, status validasi.
   - Tulis setiap artifact baru dibuat atau divalidasi ulang.
5. `handoff.md` — hanya ditulis saat wind-down atau interupsi:
   - Bagian wajib: misi aktif, node in-flight + state, blockers, langkah
     lanjut prioritas, kuota token terpakai, kunci konfigurasi berubah.
6. Semua penulisan lewat `core/paths.resolve_write` + `atomic_write_text`;
   path ilegal berarti berhenti dan catat event `path_violation`.
7. Resume sesi: baca 4 file berurutan (state -> timeline -> files -> handoff),
   bandingkan dengan checkpoint DB, lalu lanjut dari langkah prioritas.
8. Jangan pernah mencatat nilai API key di file mana pun.

## Format entri standar

```
## <bagian>
- [HH:MM] <aktor> — <kejadian> — <hasil/dampak>
```

## Referensi

- `core/session_memory.py` — pengelola 4 file markdown.
- `memory/session/` — lokasi penyimpanan runtime.
- `SCHEMAS_AND_STATE.md` section 12 — format lengkap tiap file.
