# CHANGELOG — MAIS (Multi-Agent AI System Swarm)

Format: satu seksi per gelombang implementasi; angka test = hasil `pytest`
nyata pada akhir gelombang (kalibrasi ulang selalu via pytest, bukan klaim).

## w5.1 — Hardening kualitas: mypy penuh + perbaikan flake E-API-01 (Des 2026)

**466 test hijau (+1 regresi baru); ruff bersih; `mypy` 0 error di 116 file
sumber (`core/ tools/ mcp/ ui/ scripts/ assets/`) — deviasi DoD v1.0 (ruff/
mypy/pytest) tertutup penuh.**

### Diperbaiki
- **Flake E-API-01 (bug produksi nyata)**: sentinel `0.0` pada jendela anti-spam
  `rate_storm` menelan event pertama bila `time.monotonic() < 60` — yaitu proses
  yang naik < 1 menit setelah boot mesin (CI runner / container baru). Sentinel
  kini `-inf`; regresi dikunci test `test_rate_storm_tercatat_di_mesa_boot_awal`
  (jam dipatch ke uptime 5 dtk).

### Ditambahkan
- Langkah `mypy` di CI GitHub Actions (ruff → mypy → pytest, 3.11/3.12).

### Diubah (kalibrasi tiping, tanpa perubahan perilaku)
- `Database.transaction/atransaction`: parameter `list[...]` → `Sequence[...]`
  (kovarian — menghapus 3 error invariance di episodic/worker_base tanpa cast).
- `Sentinel.reswatch`: `ResourceWatch | None` → `ReswatchLike | None` (`Protocol`
  struktural `check() -> ResourceSnapshot`) — adapter `_QueueAwareWatch`
  (graceful_degradation) kini tiping-aman tanpa subclass paksa.
- Guard None eksplisit: `BackpressureController._emit` (no-op tanpa repo),
  `Embedder._call_engine` (RuntimeError kontrak), `debate.py` node segar
  (assert pasca-transition), `orchestrator.plan` (assert pasca-_resolve_defaults),
  `ffmpeg.duration_s` (None → FFmpegError), stop/select server prometheus,
  annotasi `resp` di kedua MCP server.

### Menyusul (butuh kunci API / perangkat / keputusan)
- Fase 7 acceptance: 3 misi referensi + soak 12 jam NYATA (butuh `config/keys.env`).
- Validasi jalur Blender asli (`--background --factory-startup --python`).
- Integrasi model NemoGuard nyata (opsional; heuristik saat ini 100% di korpus).
- LICENSE (menunggu keputusan pemilik repo).

## w5 — Fase 8: Guardrails, Observability Eksternal, Bulkhead/Backpressure (Des 2026)

**465 test hijau; ruff bersih.** Enam paket paralel (a-f) + wiring integrator.

### Ditambahkan
- `core/guardrails/` — E-OBS-01/02: detektor prompt-injection heuristik offline
  (5 kategori, EN/ID, deobfuscasi zero-width/homoglyph/leet; akurasi korpus
  110 sampel = 100%, FP 0), content-safety output (destruktif/injeksi/ekfiltrasi,
  mitigasi konteks edukasi), topic-control drift, output guard (retry fallback →
  ban model sementara), rate-limit source berulang; event `guardrail_block`
  severity security + repo `guardrail_events` (hash 16-hex, tanpa teks mentah).
- `core/observability/prometheus_client.py` — eksposisi `/metrics` text v0.0.4
  (34 famili `mais_*`: RPM/latency p50-p99/error rate per model, queue per lane,
  RAM/disk/CPU/fd proses, breaker/key/ladder, guardrail 24 jam; stdlib asyncio).
- `core/observability/opentelemetry_tracer.py` — ekspor OTLP/HTTP JSON ke
  Jaeger dari `distributed_traces` (cursor persist, batch, retry aman).
- `core/observability/grafana_dashboard.py` + `deploy/` — dashboard 8 panel
  (JSON ter-generate), docker-compose prometheus+grafana+jaeger, provisioning.
- `core/bulkhead.py` — slot paralel per lane (E-OBS-04), `set_scale` floor 1.
- `core/backpressure.py` — watermark total/lane, VIP kebal, shed media dulu,
  mode reject-only non-VIP (E-OBS-03).
- `core/graceful_degradation.py` — DegradationSupervisor (snapshot → ladder →
  koordinasi bulkhead/backpressure); reusable standalone.
- `core/swarm/maintenance.py` — MaintenanceScheduler berkala (state persist
  restart-safe) + job NYATA: librarian (decay+audit) & skill_author
  (auto-authoring dari episode success ≥ 80; dedup+quality gate tetap jalan).
- `core/swarm/guards.py` — LaneGuards: fasad admission+bulkhead+output-guard.
- Chaos baru: E-OBS-01/02/03/04, E-END-03 (fd leak → event + pulih), E-MEM-01
  (bloat → arsip+VACUUM 2,99 MB → 0,54 MB, latency < 1 ms), E-LOC-02 (blender
  crash mid-render → retry fresh-process ≤ 3 → fallback trimesh valid).

### Diubah
- `core/swarm/pool.py` 549 → 378 baris: logika debate diekstrak ke
  `core/swarm/debate.py`; pabrik worker/critic ke `divisions.py`; `build_task`
  ke `worker_base.py`. Hook baru: admission backpressure (anti-spin
  `paused_backpressure`), slot bulkhead per lane, output guard, `apply_level`.
- `core/nimmesh/engine.py` — partial-stream otomatis `breaker.record(ok=False)`
  (menutup deviasi README #10).
- `core/swarm/sentinel.py` — hook maintenance `maybe_spawn` tiap siklus +
  `run_winddown` saat hard-max (sekali per sesi, best-effort).
- `core/main_entry.py` — guardrail input di `cmd_plan` (E-OBS-01), tolak misi
  baru saat antrean penuh (E-OBS-03), start/stop exporter observability di
  run/resume.
- `core/localguard/reswatch.py` — pemantau fd (`check_fds`, anti-spam event).
- `core/memory/vectors.py` — `stats()/check_bloat()/defrag()` (WAL+VACUUM).
- Config SSOT: seksi `guardrails/observability/bulkhead/backpressure/maintenance`
  + `fd_high_watermark` + `bloat_*`; fix typo `on_windown` → `on_winddown`.
- CI GitHub Actions (ruff + pytest 3.11/3.12, offline).

### Menyusul (butuh kunci API / perangkat / keputusan)
- Fase 7 acceptance: 3 misi referensi + soak 12 jam NYATA (butuh `config/keys.env`).
- Validasi jalur Blender asli (`--background --factory-startup --python`).
- Integrasi model NemoGuard nyata (opsional; heuristik saat ini 100% di korpus).
- `mypy` penuh (deviasi DoD; baseline saat ini ruff+pytest) — **SELESAI di w5.1**.
- LICENSE (menunggu keputusan pemilik repo).

## w4 — CLI, e2e misi nyata, chaos suite (348 test) — lihat git log
## w3 — 10 workers, Sentinel ladder, SwarmPool (309 test) — lihat git log
## w2 — Orchestrator 6 tahap, pabrik aset (114 test) — lihat git log
## w1 — structured_output, localguard, media clients, skills (138 test) — lihat git log
## G1 — fondasi contracts/state/nimmesh/memory — lihat git log
