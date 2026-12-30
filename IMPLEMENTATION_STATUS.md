# IMPLEMENTATION_STATUS.md — Peta Implementasi & Handoff Sesi Berikutnya

Dokumen ini ditulis untuk **AI/kontributor lanjutan** yang menuntaskan sisa fase.
Baca dulu: [docs/CONVENTIONS.md](docs/CONVENTIONS.md) (standar wajib), lalu dokumen ini.

**Baseline aktual (terverifikasi ulang per gelombang w7, bukan klaim): 124 file source + 70 file test; `python -m pytest tests/ -q` → 545 passed, 0 failed (100% offline); `ruff check .` bersih; `python -m mypy core/ tools/ mcp/ ui/ scripts/ assets/` → 0 error di 124 file; CI GitHub Actions aktif (`.github/workflows/ci.yml`, Python 3.11+3.12, ruff+mypy+pytest).** Riwayat git: `feat(w5-fondasi)` → … → `feat(w5.2)` → `feat(w6)` → `feat(w6.1)` → `feat(w6.2)` → `feat(w7)` (Control Center app desktop Linux: server UI stdlib + SPA + SSE live + jendela app; detail CHANGELOG w7) → `feat(w7.1)` (UI chat sederhana + panel preview multi-format + upload lampiran; detail CHANGELOG w7.1). Angka SELALU dihitung ulang via pytest/git — jangan percaya angka dokumen sebelumnya.

## 1. Peta Status per Fase ROADMAP

| Fase | Isi | Status | Bukti (file test) |
|------|-----|--------|-------------------|
| 0 | Bootstrap, preflight, pyproject, gitignore, env | ✅ SELESAI | `tools/preflight.sh` exit 0; `python -m core.main_entry status` jalan tanpa key |
| 1 | Config SSOT, ULID, kontrak Pydantic, DB WAL + migrasi 001-002, NIM mesh (keypool LRU + AIMD + breaker + adapter SSE + fallback chain), Pollinations client, edge-tts client, probe | ✅ SELESAI | `test_keypool*`, `test_structured_output`, `test_pollinations`, `test_edge_tts`, `test_probe_endpoints`; kill-transaksi → WAL recover (`test_e_end_04_crash_recovery`) |
| 2 | Blackboard optimistic-lock, dag_repo legal-transition, queue idempoten, checkpoint, recovery 6 langkah, Orchestrator 6 tahap, dag_validate, milestone, scheduler lane+aging+starvation | ✅ SELESAI | `test_intake`, `test_clarify`, `test_dag_validate`, `test_got_decompose`, `test_orchestrator`; `mais plan` → DAG ≥ node acyclic; IllegalTransition + bb_conflict teruji |
| 3 | Worker pool (10 worker), sandbox isolated + static gate + netdeny, reaper zombie, memory 3 lapis, observability dasar, pool executor + debate + arbitrase | ✅ SELESAI | **`test_e2e_mission`: fizzbuzz → kode nyata → pytest asli exit 0 → auditor pass → completed — kini melewati guard/admission/bulkhead jalur produksi**; `test_workers_chat`, `test_sandbox`, `test_pool`, `test_debate`, `test_worker_base` |
| 4 | Pabrik aset 4 modality + fallback chain + vision rubrik | ✅ SELESAI | `test_art2d`, `test_three_d`, `test_video`, `test_audio`, `test_workers_media`, chaos `test_e_med_02_glb_regen` |
| 5 | Skill registry/loader/matcher/auto-authoring + semantic cache + decay | ✅ SELESAI | `test_skills` (cos 0.8408; dedup 0.97 rejected); cache miss 1-kata; decay di `test_endurance_monitor` |
| 6 | Chaos hardening | ✅ SELESAI (11 skenario) | `tests/chaos/` 14 file: E-API-01/02/03, E-END-03/**fd leak**/04, E-LOC-01/**02 blender crash**/04, E-MED-02, E-MEM-01 **vector bloat**, E-SW-04 — semua hijau |
| 7 | E2E misi referensi 3 + soak 12 jam nyata (API sungguhan) | ⬜ MENUNGGU API KEY + HARDWARE | jalankan misi ROADMAP §Fase 7 saat key terpasang; soak ter-simulasi: `python -m tools.bench --hours 24 --export` |
| 8 | Observability eksternal, guardrails, bulkhead/backpressure, maintenance | 🟡 INTI SELESAI (lihat detail) | guardrails `test_guardrails` + chaos E-OBS-01/02 (akurasi korpus 100%); `test_prometheus_client` (34 famili metrik), `test_opentelemetry_tracer`, `test_grafana_dashboard` + `deploy/` docker-compose; `test_bulkhead`/`test_backpressure`/`test_graceful_degradation` + chaos E-OBS-03/04; `test_maintenance` + `test_guards_integration` |

### Detail Fase 8 (apa yang sudah / belum)

**SUDAH (w5):**
- `core/guardrails/` — prompt-injection (heuristik offline, 5 kategori EN/ID + deobfuscasi zero-width/homoglyph/leet; skor probabilistik-OR), content-safety (destruktif/injeksi/ekfiltrasi + mitigasi konteks edukasi), topic-control drift, output-guard (blokir → retry fallback → ban model `ban_cooldown_s`), rate-limit source (window geser + ban). Event `guardrail_block`/`guardrail_flag` + repo `guardrail_events` (hash16, tanpa teks mentah).
- **NemoGuard model NIM opsional (w5.2)**: `core/guardrails/nemoguard.py` — skor model (pola JailbreakDetect) via `NimEngine`+`StructuredOutput`, digabung probabilistik-OR dengan heuristik di `GuardPipeline.check_input` terhadap ambang SSOT `score_block`; default OFF, model gagal → heuristik tetap memutuskan (offline-safe total, 12 test); verifikasi model nyata menunggu API key.
- Wiring produksi: `cmd_plan` → `GuardPipeline.check_input` (E-OBS-01, exit 2 bila blokir + tolak misi baru saat antrean ≥ `queue_reject_at`); pool → output guard sebelum verdict (hasil blokir masuk jalur healing retry/DLQ); `LaneGuards` fasad (`core/swarm/guards.py`).
- `core/observability/prometheus_client.py` — server `/metrics` stdlib (text v0.0.4), 34 famili `mais_*` (RPM/p50/p99/error per model dari `llm_calls`, queue per lane, RAM/disk/CPU/fd proses, breaker/key/ladder, guardrail 24 jam, cache/mission) + passthrough `observability_metrics`.
- `core/observability/opentelemetry_tracer.py` — OTLP/HTTP JSON ke Jaeger (cursor `state/otel_cursor.json`, batch, gagal → span tetap pending).
- `core/observability/grafana_dashboard.py` + `deploy/` — dashboard 8 panel ter-generate + docker-compose (prometheus v3.1.0 :9090, grafana 11.4.0 :3000 admin/mais, jaeger 1.62 :16686/:4318) + provisioning. Default OFF di SSOT; aktif via flag `observability.*.enabled`, start/stop otomatis di `mais run/resume`.
- `core/bulkhead.py` (slot per lane, `set_scale` floor 1) + `core/backpressure.py` (watermark, VIP kebal, shed-media-first, reject-non-vip) + `core/graceful_degradation.py` (DegradationSupervisor standalone); wiring pool: admission anti-spin (`paused_backpressure` setelah 20 defer beruntun), slot di sekelang eksekusi worker (defer aman bila jenuh), `apply_level` koordinasi ladder → scale 0.5 / reject-non-vip.
- `core/swarm/maintenance.py` — dispatch berkala librarian (decay+audit, offline) & skill_author (usulan SKILL.md dari episode success ≥ 80; dedup 0.90 + quality gate tetap memfilter) via Sentinel `maybe_spawn` tiap siklus + `run_winddown` sekali per sesi; state persist `state/maintenance_state.json` (restart-safe).
- `core/nimmesh/engine.py` — partial-stream otomatis mencatat breaker (deviasi lama #10 tertutup).
- Refactor: `pool.py` 549 → **378 baris** (debate → `debate.py`; pabrik worker → `divisions.py`; `build_task` → `worker_base.py`; adapter maintenance → `maintenance.py`).
- `reswatch.check_fds()` (E-END-03, anti-spam, baseline+growth) + `vectors.stats()/check_bloat()/defrag()` (WAL checkpoint + VACUUM).

**BELUM (Fase 8):**
- Verifikasi NemoGuard **dengan model nyata** saat API key aktif (slug `nvidia/nemoguard-jailbreak-detect-v1` menunggu konfirmasi probe — jalur kode + 12 test offline hijau di w5.2; heuristik tetap 100% pada korpus internal 110 sampel).
- Verifikasi `docker compose up -d` + scrape nyata di mesin dengan Docker (YAML tervalidasi parser; sandbox tanpa Docker).
- Soak 12 jam **dengan observability aktif** (kriteria: performa tidak turun >10%) — gabung dengan Fase 7.

> `mypy` penuh SELESAI di w5.1 (0 error, 116 file; kini langkah CI wajib).

## 2. Yang Sudah Berjalan End-to-End

`tests/unit/test_e2e_mission.py` membuktikan jalur penuh **secara offline** (httpx.MockTransport): `cmd_plan` (melewati guardrail input + backpressure gate) → Intake → Clarify(0) → GoT 3 kandidat → vote → DAG 2 node acyclic → enqueue → admission backpressure ALLOW → slot bulkhead lane → CoderWorker menulis `fizzbuzz.py` + `test_fizzbuzz.py` NYATA → **sandbox pytest asli exit 0** → output guard pass → auditor pass → `completed`; artifacts + checkpoints + llm_calls + events + laporan harian tercatat.

Dengan API key asli:
```bash
bash tools/preflight.sh && python -m tools.probe_endpoints
python -m core.main_entry plan "..." && python -m core.main_entry run latest
python -m core.main_entry status && python -m core.main_entry report
```

## 3. Sisa Pekerjaan (Prioritas Turun)

1. **Validasi API nyata (Fase 7 acceptance)**: isi `config/keys.env` → `python -m tools.probe_endpoints --live` (w6: 1 panggilan nyata per model — menjawab "bisa dipakai atau tidak" secara definitif; semua slug chain kini terverifikasi katalog 28 Des 2026, lihat RESEARCH_DEEP_DIVE §7.1) → jalankan 3 misi referensi ROADMAP §Fase 7 → simpan laporan `logs/report/`.
2. **Soak 12 jam nyata dengan observability aktif**: `deploy/docker compose up -d` + flag `observability.*.enabled: true` → soak; kriteria RAM ±10%, fd stabil, WAL < 200 MB, performa tidak turun >10%.
3. **NemoGuard verifikasi model nyata** (opsional, lihat §1 detail — jalur offline selesai w5.2).
4. **Jalur Blender asli**: jalur trimesh fallback teruji CI; jalur `--background --factory-startup --python` menunggu mesin dengan blender (chaos E-LOC-02 memakai stub executable).
5. **LICENSE** — menunggu keputusan pemilik repo (semua deviasi lain tercatat di README §Deviasi).

> Butir lama yang SUDAH selesai di w5: chaos tambahan E-END-03/E-MEM-01/E-LOC-02 ✅, observability eksternal ✅, guardrails ✅, dispatch librarian/skill_author ✅, refactor pool ✅, docker-compose ✅. Selesai di w5.1: `mypy` penuh + perbaikan flake E-API-01 ✅. Selesai di w5.2: integrasi NemoGuard offline (klien + merge skor probabilistik-OR + 12 test) ✅, plugin anotasi pytest di CI ✅. Push GitHub: gelombang w5+w5.1 dikirim ke `origin/main` via API (komit SHA lokal vs API berbeda — sinkronkan mesin lokal dengan `git fetch && git reset origin/main` bila tanpa komit lokal lain).

## 4. Keputusan Penting selama Implementasi (konteks untuk AI lanjutan)

- **Model fiktif vs nyata**: slug konsisten katalog Des 2026 KECUALI `deepseek-v4.1-flash` (→ `minimaxai/minimax-m3.1-flash`). Probe semua slug sebelum misi besar.
- **Guardrails heuristik dulu, model kemudian**: detektor offline 100% di korpus internal; `GuardVerdict.score` dirancang untuk digabung dengan skor model NIM nanti (probabilistik-OR). Severity guardrail = `security` (blokir) / `warn` (flag) — enum `Severity` hanya punya info/warn/error/security.
- **Privasi guardrail**: hanya hash16 (SHA-256 16 hex) yang disimpan — tidak pernah teks mentah; chaos memverifikasi ini.
- **Backpressure di pool = defer, bukan buang**: node misi tidak boleh dibuang; REJECT/SHED mengembalikan node ke antrean (`paused_backpressure` setelah 20 defer beruntun). Penolakan tegas ("reject tugas baru") ada di `cmd_plan` (misi baru ditolak saat antrean ≥ watermark).
- **Admission menghitung +1**: node sudah di-pop saat dicek — kedalaman kedatangan = sisa antrean + 1 (semantik watermark).
- **Bulkhead `set_scale` floor 1 slot** — lane tidak pernah mati total saat reduce_parallelism (0.5 × 1 = 1).
- **Maintenance job = callable async `(max_tasks) -> str`**: worker nyata dibangun LAZY di dalam job (tidak menyentuh NIM di konstruktor); skill_author membungkus episode success ≥ 80 sebagai `SkillProposal` PROMPT_PATTERN — dedup + quality gate registry yang memfilter sampah.
- **Wind-down maintenance** menempel di `Sentinel._apply_window` hard-max (event `wind_down` hanya sekali; `endurance_monitor.hour_tick` TIDAK cocok karena berulang tiap jam).
- **Pool < 400 baris dijaga dengan ekstraksi semantik**: debate → `debate.py`, pabrik → `divisions.py`, `build_task` → `worker_base.py`, maintenance adapter → `maintenance.py`. Bila menambah hook lagi, pertimbangkan fasad `guards.py` dulu.
- **Fallback 3D tanpa Blender**: `local:primitive_mesh` via trimesh — jalur teruji CI; builder bpy ada tapi belum pernah dijalankan blender asli.
- **Steering file**: `memory/session/<run>/steering.md` (`PAUSE`/`RESUME`/`STEER <teks>`); Sentinel mengonsumsi via SessionMemory.
- **E-API-05/FK**: worker tidak pernah mengirim `task_id` ke engine — hanya `mission_id`.
- **NemoGuard offline-safe total** (w5.2): skor model NIM digabung probabilistik-OR dengan heuristik terhadap ambang `score_block` SSOT — model hanya bisa MENDORONG blokir, tidak pernah MEMBATALKAN blokir heuristik; config off / tanpa key / error / JSON rusak → `scan()` None dan heuristik memutuskan sendiri. Klien dibangun LAZY oleh pemanggil (`cmd_plan` menyuntik `rt.engine`), tidak pernah membangun engine sendiri; slug default `nvidia/nemoguard-jailbreak-detect-v1` menunggu konfirmasi probe.
- **Sentinel waktu = `time.monotonic()` = umur boot mesin** (w5.1): jendela anti-spam 1/menit `rate_storm` memakai sentinel `-inf`, bukan `0.0` — `0.0` menelan event pertama bila proses naik < 60 dtk setelah boot (ditemukan via flake CI E-API-01). Pelajaran umum: sentinel numerik untuk jam monotonic harus `-inf`.
- **Duck-typing eksplisit via `Protocol`** (w5.1): adapter `_QueueAwareWatch` (graceful_degradation) memenuhi `ReswatchLike` (sentinel.py) — kontrak struktural `check() -> ResourceSnapshot`; hindari subclass paksa yang mewarisi `sample()` ber-probe.
- **`Database.transaction/atransaction` menerima `Sequence[tuple[str, Sequence[Any]]]`** (w5.1): `list` invarian menolak `list[tuple[str, tuple[object, ...]]]` milik pemanggil; `Sequence` kovarian menyelesaikannya tanpa cast.
- **Test offline total**: semua HTTP via `httpx.MockTransport` (fixture `make_nim`/`build_sse`); subprocess nyata hanya sandbox/ffmpeg/reaper/stub-blender (< 60 dtk suite penuh).
- **Pola kerja subagent yang terbukti** (dipakai w5): worktree git terpisah per agen (`git worktree add`), kontrak config & skema DIKUNCI DI DEPAN oleh integrator (config_loader + YAML ditulis dulu), kepemilikan file EKSKLUSIF per agen, suite penuh wajib hijau per worktree, integrator pusat menyalin + menjalankan suite penuh lagi + wiring sendiri.

## 5. Cara Kerja Berkelanjutan (untuk AI lanjutan)

1. Baca dokumen blueprint + CONVENTIONS + file ini.
2. Jalankan `python -m pytest tests/ -q` — semua harus hijau (545) sebelum menulis kode baru.
3. Ikuti urutan §3; setiap selesai satu butir → tambah chaos/unit test + centang tabel §1.
4. Jangan ubah fondasi (contracts/migrations/config) tanpa migrasi bernomor & paragraf justifikasi di PR.
5. Semua param tetap di `config/swarm_config.yaml` (SSOT) — tidak ada hardcode.
6. Bila memakai subagent paralel: ikuti pola §4 butir terakhir; verifikasi angka sendiri, jangan percaya laporan agen tanpa `pytest` nyata.
