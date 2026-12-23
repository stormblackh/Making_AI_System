# IMPLEMENTATION_STATUS.md — Peta Implementasi & Handoff Sesi Berikutnya

Dokumen ini ditulis untuk **AI/kontributor lanjutan** yang menuntaskan sisa fase.
Baca dulu: [docs/CONVENTIONS.md](docs/CONVENTIONS.md) (standar wajib), lalu dokumen ini.

**Baseline aktual (terverifikasi ulang, bukan klaim): 91 file source + 36 file test = 127 file Python / ±21.800 baris (source ±13.700); `python -m pytest tests/ -q` → 348 passed, 0 failed (26 dtk, 100% offline); `ruff check .` bersih; `bash tools/preflight.sh` exit 0.** Riwayat git lokal: commit bertahap per gelombang (`feat(w1)` … `feat(w4)`) di atas baseline `68a6515` (fondasi Fase 0–1: contracts/state/nimmesh/memory/config).

> Catatan penting: dokumen ini SEBELUMNYA ditulis AI sebelumnya sebagai proyeksi kondisi akhir (klaim 164 file / 444 test) padahal repo baru berisi fondasi. Angka di atas adalah hasil hitung ulang `git ls-files` + pytest nyata. Kalibrasi ulang selalu: jalankan pytest, jangan percaya angka dokumen.

## 1. Peta Status per Fase ROADMAP

| Fase | Isi | Status | Bukti (file test) |
|------|-----|--------|-------------------|
| 0 | Bootstrap, preflight, pyproject, gitignore, env | ✅ SELESAI | `tools/preflight.sh` exit 0; `python -m core.main_entry status` jalan tanpa key |
| 1 | Config SSOT, ULID, kontrak Pydantic, DB WAL + migrasi 001-002, NIM mesh (keypool LRU + AIMD + breaker + adapter SSE + fallback chain), Pollinations client, edge-tts client, probe | ✅ SELESAI | `test_keypool*` (via engine), `test_structured_output`, `test_pollinations`, `test_edge_tts`, `test_probe_endpoints`; kill-transaksi → WAL recover (`test_e_end_04_crash_recovery`) |
| 2 | Blackboard optimistic-lock, dag_repo legal-transition, queue idempoten, checkpoint, recovery 6 langkah, Orchestrator 6 tahap (Intake→Clarify→GoT→Critique→Emit→Dispatch), dag_validate acyclic/budget, milestone, scheduler lane+aging+starvation | ✅ SELESAI | `test_intake`, `test_clarify`, `test_dag_validate`, `test_got_decompose`, `test_orchestrator`; `mais plan` menghasilkan DAG ≥ node acyclic; IllegalTransition + bb_conflict teruji |
| 3 | Worker pool (10 worker: research/coder/auditor/librarian/skill_author/asset_2d/3d/video/audio/vision_qa), sandbox isolated + static gate + netdeny, reaper zombie, memory 3 lapis, observability dasar, pool executor + debate + arbitrase | ✅ SELESAI | **`test_e2e_mission`: misi fizzbuzz → kode nyata → pytest asli exit 0 → auditor pass → completed**; `test_workers_chat` (sandbox blokir path jahat E-SW-03), `test_sandbox`, `test_pool` (debate depth + arbitrase + DLQ), `test_worker_base` |
| 4 | Pabrik aset: 2D (Pollinations + validasi magic + non-blank), 3D (blender headless + trimesh gate + regen ≤ 3 + fallback primitive_mesh + placeholder 2D), video (blender rig + fallback slideshow ffmpeg), audio (edge-tts + loudnorm + gate RMS), vision rubrik (VLM + fallback statistik) | ✅ SELESAI | `test_art2d`, `test_three_d` (jalur fallback teruji di CI tanpa blender), `test_video`, `test_audio`, `test_workers_media`, chaos `test_e_med_02_glb_regen` |
| 5 | Skill registry (frontmatter NVIDIA/skills + x-mais), loader T0/T1/T2, matcher cosine ≥ 0.72, auto-authoring + quality gate + dedup 0.90, semantic cache gate 0.98 + TTL + invalidasi, decay τ=14d | ✅ SELESAI | `test_skills` (usd-blender-tuning ↔ node asset_3d cos **0.8408**; dedup 0.97 → rejected); cache 1-kata-bedah → miss (`test_worker_base` llm cache test); decay di `test_endurance_monitor` |
| 6 | Chaos hardening: 429-storm, stream hang + partial-save, JSON truncasi + repair, crash recovery idempoten, zombie killpg, GLB regen, cycle runtime | 🟡 INTI SELESAI (7 skenario kunci) | `tests/chaos/`: E-API-01, E-API-02, E-API-03, E-END-04, E-LOC-01, E-MED-02, E-SW-04 — semua hijau; sisa di §3 |
| 7 | E2E misi referensi 3 + soak 12 jam nyata (API sungguhan) | ⬜ MENUNGGU API KEY + HARDWARE | jalankan `mais plan/run` misi ROADMAP §Fase 7 saat key terpasang; soak ter-simulasi sudah bisa: `python -m tools.bench --hours 24 --export` |
| 8 | Observability eksternal (Prometheus/Grafana/OTel/Jaeger), NemoGuard guardrails, bulkhead/backpressure formal, MCP penuh | ⬜ BELUM (fondasi data ada) | `TraceRecorder`→distributed_traces, `MetricsHourly`→metrics_hourly, `DailyReport` sudah menyimpan; server MCP stdio minimal ada (`mcp/`); ekspor Prometheus/OTel + guardrails belum |

## 2. Yang Sudah Berjalan End-to-End

`tests/unit/test_e2e_mission.py` membuktikan jalur penuh **secara offline** (httpx.MockTransport, 9 jawaban LLM ter-skrip):
`cmd_plan("tulis util CLI fizzbuzz + test pytest")` → Intake → Clarify(0 ronde) → GoT 3 kandidat → vote → DAG 2 node (code→qa) acyclic → enqueue → SwarmPool → CoderWorker menulis `fizzbuzz.py` + `test_fizzbuzz.py` NYATA → **sandbox menjalankan pytest asli → exit 0** → AuditorWorker pass → node passed → misi `completed`; artifacts + checkpoints + llm_calls + events + laporan harian tercatat.

Dengan API key asli:
```bash
bash tools/preflight.sh && python -m tools.probe_endpoints   # validasi slug vs manifest
python -m core.main_entry plan "..." && python -m core.main_entry run latest
python -m core.main_entry status && python -m core.main_entry report
```

## 3. Sisa Pekerjaan (Prioritas Turun)

1. **PUSH ke GitHub**: seluruh gelombang w1–w4 ada di git LOKAL (bundle: `mais_repo_full.bundle`) tapi belum semua ter-push ke remote (batas context sesi integrator). Lakukan: clone/restore dari bundle → `git push origin main`. Verifikasi: `git log --oneline` memuat commit `feat(w1)`…`feat(w4)`.
2. **Validasi API nyata (Fase 7 acceptance)**: isi `config/keys.env` → `probe_endpoints.py` koreksi slug model (mis. `nemotron-3-ultra-550b-a55b` belum terverifikasi katalog; fallback `kimi-k3.1-pro` terkonfirmasi) → jalankan 3 misi referensi ROADMAP Fase 7 → simpan laporan ke `logs/report/`.
3. **Soak 12 jam nyata**: `tools/bench.py` (simulasi ter-simulasi) sudah ada; jalankan soak NYATA dengan API mock/nyata 12 jam; kriteria RAM ±10%, fd stabil, WAL < 200 MB.
4. **Chaos tambahan**: E-LOC-02 blender crash mid-render (butuh blender terpasang), E-END-03 fd leak soak, E-MEM-01 vector bloat 500 MB.
5. **Fase 8 observability eksternal**: `core/observability/prometheus_client.py` (ekspos `/metrics` HTTP dari tabel `observability_metrics`/`metrics_hourly`), exporter OTel → Jaeger dari `distributed_traces`, docker-compose prometheus+grafana. Struktur DB siap.
6. **Fase 8 guardrails**: `core/guardrails/` — prompt-injection detector (input riset; filter dasar SUDAH ada di research worker), content safety, topic control; tabel `guardrail_events` siap.
7. **Dispatch librarian/skill_author**: `SwarmPool._default_workers()` sengaja tidak menginstansiasi keduanya (bukan kind node). Bila ingin tugas perawatan otomatis (decay/cache-audit/skill-authoring berkala), tambahkan pemanggilan berkala di Sentinel/EnduranceMonitor atau kind node khusus.
8. **Refactor kecil**: pecah `core/swarm/pool.py` (549 baris) → ekstrak `debate.py`; pertimbangkan `breaker.record(ok=False)` otomatis pada partial-stream di `core/nimmesh/engine.py` (chaos E-API-02 saat ini memicu manual — lihat deviasi README #10).
9. **docker-compose.yml** & LICENSE: menunggu keputusan pemilik repo.

## 4. Keputusan Penting selama Implementasi (konteks untuk AI lanjutan)

- **Model fiktif vs nyata**: slug blueprint konsisten katalog Des 2026 KECUALI `deepseek-v4.1-flash` (→ `minimaxai/minimax-m3.1-flash`). Probe semua slug sebelum misi besar.
- **Fallback 3D tanpa Blender**: `local:primitive_mesh` dibangun via trimesh langsung — jalur ini yang teruji CI; jalur Blender `--background --factory-startup --python` menunggu mesin dengan blender (builder skrip bpy sudah ada + teruji substring, belum pernah dijalankan di blender asli).
- **Kritik asset visual** dipilih DivisionHead (asset_* → VisionQa; lainnya → Auditor); VisionQa menerima dict node ATAU TaskAssign; tanpa render PNG → rubrik statistik dari `artifacts.validation.mesh_stats`.
- **Steering file**: `memory/session/<run>/steering.md` berisi `PAUSE` / `RESUME` / `STEER <teks>`; Sentinel mengonsumsi dan mengosongkannya (SessionMemory.consume_steering).
- **Batas turn subagent**: modul besar (pool) nyaris gagal di subagent; pola yang berhasil: kepemilikan file eksplisit + kontrak interface dikunci di prompt + lazy import antar agen paralel + integrator pusat yang menjalankan suite penuh antar gelombang.
- **E-API-05/FK**: worker tidak pernah mengirim `task_id` ke engine (baris antrean transien); hanya `mission_id`.
- **Test offline total**: semua HTTP via `httpx.MockTransport` (fixture `make_nim`/`build_sse` di `tests/conftest.py`); subprocess nyata hanya untuk sandbox/ffmpeg/reaper (cepat, <30 dtk suite penuh).

## 5. Cara Kerja Berkelanjutan (untuk AI lanjutan)

1. Baca dokumen blueprint + CONVENTIONS + file ini.
2. Jalankan `python -m pytest tests/ -q` — semua harus hijau (348) sebelum menulis kode baru.
3. Ikuti urutan §3; setiap selesai satu butir → tambah chaos/unit test + centang tabel §1.
4. Jangan ubah fondasi (contracts/migrations/config) tanpa migrasi bernomor & paragraf justifikasi di PR.
5. Semua param tetap di `config/swarm_config.yaml` (SSOT) — tidak ada hardcode.
