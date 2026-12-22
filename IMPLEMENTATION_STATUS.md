# IMPLEMENTATION_STATUS.md — Peta Implementasi & Handoff Sesi Berikutnya

Dokumen ini ditulis untuk **AI/kontributor lanjutan** yang menuntaskan sisa fase.
Baca dulu: [docs/CONVENTIONS.md](docs/CONVENTIONS.md) (standar wajib), lalu dokumen ini.

**Baseline saat penulisan**: 164 file Python / ±24.300 baris; 64 file test / **444 passed + 1 skipped** (skip = jalur blender, tidak terpasang di sandbox CI); `ruff check .` bersih; git lokal 6 commit bertahap per fase.

---

## 1. Peta Status per Fase ROADMAP

| Fase | Isi | Status | Bukti |
|------|-----|--------|-------|
| 0 | Bootstrap, preflight, pyproject, gitignore, env | ✅ SELESAI | `tools/preflight.sh` exit 0; struktur sesuai ROADMAP §2 |
| 1 | Config SSOT, ULID, kontrak Pydantic, DB WAL + migrasi 001-002, NIM mesh (keypool LRU + AIMD + breaker + adapter SSE + fallback chain), Pollinations client, edge-tts client, probe | ✅ SELESAI | test_keypool/limiter/breaker/engine/structured_output; kill-transaksi → WAL recover (`test_db`) |
| 2 | Blackboard optimistic-lock, dag_repo legal-transition, queue idempoten, checkpoint, recovery 6 langkah, Orchestrator 6 tahap (Intake→Clarify→GoT→Critique→Emit→Dispatch), dag_validate acyclic/budget, milestone, scheduler lane+aging | ✅ SELESAI | `mais plan` menghasilkan ≥6 node acyclic; IllegalTransition teruji; bb_conflict teruji |
| 3 | Worker pool (research/coder/auditor), sandbox isolated + static gate + security DLQ, reaper zombie, memory embedder/vectors/episodic, observability dasar | ✅ SELESAI | misi fizzbuzz E2E: kode nyata → pytest asli exit 0 → passed; sandbox blokir socket//etc/escape; zombie re-kill ≤interval |
| 4 | Pabrik aset: 2D (Pollinations streaming + validasi magic), 3D (skrip bpy + trimesh gate + regen≤3 + fallback primitive/placeholder 2D), video (blender camera-rig + fallback slideshow ffmpeg 1080p60), audio (edge-tts + loudnorm + RMS gate), vision rubrik 4-sudut | ✅ SELESAI | test art2d/three_d/video/audio/asset_workers + chaos `test_e_med_glb_regen` |
| 5 | Skill registry (frontmatter NVIDIA/skills + x-mais), loader T0/T1/T2, matcher cosine ≥0.72, auto-authoring + quality gate + dedup 0.90, semantic cache gate 0.98 + TTL + invalidasi, decay τ=14d | ✅ SELESAI | 7 seed SKILL.md aktif; usd-blender-tuning cocok untuk node asset_3d (cos 0.757); cache 1-kata-bedah → miss |
| 6 | Chaos hardening: 429-storm, stream hang + partial-save, JSON truncasi + repair-pass, crash recovery idempoten, zombie killpg | 🟡 INTI SELESAI (5 skenario kunci) | `tests/chaos/` (E-API-01/02/03, E-END-04, E-LOC-01, E-MED-02) — sisanya lihat §3 |
| 7 | E2E misi referensi 3 + soak 12 jam nyata (API sungguhan) | ⬜ MENUNGGU API KEY + HARDWARE | jalankan `mais plan/run` misi ROADMAP §Fase 7 saat key terpasang |
| 8 | Observability eksternal (Prometheus/Grafana/OTel/Jaeger), NemoGuard guardrails, bulkhead/backpressure, MCP server penuh | ⬜ BELUM (stub dasar ada) | trace_recorder + metrics_hourly + guardrail_events + distributed_traces sudah menyimpan data; ekspor belum |

## 2. Yang Sudah Berjalan End-to-End

`tests/unit/test_e2e_mission.py` membuktikan jalur penuh **secara offline** (httpx.MockTransport):
`cmd_plan("tulis util CLI fizzbuzz + test pytest")` → 4 node DAG → scheduler → coder worker menulis kode nyata → sandbox menjalankan **pytest asli exit 0** → auditor pass → `completed` (±8 dtk); artifacts + session timeline + llm_calls + events tercatat.

Dengan API key asli, jalankan:
```bash
bash tools/preflight.sh && python -m tools.probe_endpoints   # validasi slug vs manifest
mais plan "..." && mais run latest && mais status && mais report
```

## 3. Sisa Pekerjaan (Prioritas Turun)

1. **Validasi API nyata (Fase 1-7 acceptance)**: isi `config/keys.env` → `probe_endpoints.py` koreksi slug model (mis. `nemotron-3-ultra-550b-a55b` belum terverifikasi katalog; fallback `kimi-k3.1-pro` terkonfirmasi) → jalankan 3 misi referensi ROADMAP Fase 7 → simpan laporan ke `logs/report/`.
2. **Soak 12 jam (Fase 6/7)**: `tools/bench.py` belum dibuat — ekspor `metrics_hourly` → grafik RAM/fd/WAL/thermal per jam; clock-dipercepat 60× + API mock.
3. **Chaos tambahan**: E-SW-04 cycle runtime (detector ada di dag_validate; perlu test suntik edge saat runtime), E-LOC-02 blender crash mid-render (perlu blender), E-END-03 fd leak soak, E-MEM-01 vector bloat 500MB.
4. **Fase 8 observability eksternal**: `core/observability/prometheus_client.py` (ekspos `/metrics` HTTP), exporter OTel → Jaeger dari tabel `distributed_traces`, docker-compose prometheus+grafana. Struktur DB siap (`observability_metrics`, `distributed_traces`, `guardrail_events`).
5. **Fase 8 guardrails**: `core/guardrails/` — detektor prompt-injection (input riset web, E-SW-08 filter dasar SUDAH ada di research worker), content safety, topic control; tabel `guardrail_events` siap.
6. **Fase 8 bulkhead/backpressure/graceful_degradation**: sebagian sudah terwujud alami (semaphore=ResourceGuard, backpressure=lane priority + aging, ladder=Sentinel) — formalisasi + test terpisah bila diminta.
7. **MCP penuh**: server stdio minimal ada (`mcp/`); integrasi protokol MCP resmi (initialize/capabilities) untuk OpenCode/Kilo Code bila dipakai di IDE.
8. **docker-compose.yml** & LICENSE: menunggu keputusan pemilik repo.

## 4. Keputusan Penting selama Implementasi (konteks untuk AI lanjutan)

- **Model fiktif vs nyata**: slug model blueprint konsisten katalog Des 2026 KECUALI `deepseek-v4.1-flash` (tidak ada → `minimaxai/minimax-m3.1-flash`). Probe-lah semua slug sebelum misi besar.
- **Fallback 3D tanpa Blender**: `local:primitive_mesh` dibangun via trimesh langsung (bukan hanya konsep) — jalur ini yang teruji di CI; jalur Blender `--background --factory-startup --python` menunggu mesin dengan blender.
- **Kritik asset visual** dipilih otomatis oleh DivisionHead (asset_* → VisionQa, lainnya → Auditor); VisionQa menerima dict node ATAU TaskAssign.
- **Steering file**: `memory/session/<run>/steering.md` berisi `PAUSE` / `RESUME` / `STEER <teks>`; Sentinel mengonsumsi dan mengosongkannya.
- **Batas turn subagent**: modul lapisan resilience sempat gagal di subagent (max turns) dan dirampungkan manual — bila melanjutkan dengan subagent, pecah tugas lebih kecil.

## 5. Cara Kerja Berkelanjutan (untuk AI lanjutan)

1. Baca dokumen blueprint + CONVENTIONS + file ini.
2. Jalankan `python -m pytest tests/ -q` — semua harus hijau sebelum menulis kode baru.
3. Ikuti urutan §3; setiap selesai satu butir → tambah chaos/unit test + centang tabel §1.
4. Jangan ubah fondasi (contracts/migrations/config) tanpa migrasi bernomor & paragraf justifikasi di PR.
5. Semua param tetap di `config/swarm_config.yaml` (SSOT) — tidak ada hardcode.
