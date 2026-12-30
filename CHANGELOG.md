## w7.1 — Control Center v2: UI chat sederhana (30 Des 2026)

### UI baru ala chat (mengganti 6 tab + DAG + palet perintah)
- **Tata letak 3 kolom** ala aplikasi chat modern: **sidebar kiri** (chat baru, pencarian, recent chats = riwayat misi dengan titik status live, kesehatan sistem di footer, bisa diciutkan ke rail mini) · **area chat tengah** (bubble goal pengguna + kartu progres asisten: badge status, progress bar, checklist node per state, log aktivitas, grid artifact saat selesai) · **panel preview kanan** yang bisa dibuka/disembunyikan (tombol Hasil / klik artifact / Esc).
- **Panel preview multi-format**: gambar (png/jpg/webp/gif/svg), **3D GLB/STL/OBJ via WebGL murni offline** (`glb_viewer.js` — parser glTF 2.0 + hierarki node TRS + material baseColor + grid lantai + orbit/zoom/pan + auto-rotate; tanpa CDN/library), audio, video, **teks/kode monospace**, **daftar isi arsip zip/tar** (`/api/artifact/<id>/archive`, anti zip-bomb listing ≤ 500 entri), fallback unduh untuk jenis lain. Strip artifact horizontal + unduh berkas + sha256.
- **Lampiran berkas di komposer**: tombol 📎 + drag-drop; `PUT /api/uploads?name=` (raw bytes, nama disanitasi, PathJail menulis ke `workspace/uploads/`), maks 50 MiB/berkas & 10 berkas/misi (SSOT `ui.upload_*`); nama lampiran otomatis dilampirkan ke goal misi; `GET /api/uploads/<id>` menyajikan ulang.
- **Kompres & unduh**: `GET /api/mission/<id>/artifacts.zip` mengemas semua artifact misi jadi satu ZIP (batas 512 MiB/200 berkas → 413; path korup dilewati, bukan menggagalkan).
- **Deteksi hasil & kegagalan live**: polling ringan (2,5 dtk saat misi aktif); misi selesai → panel preview terbuka otomatis + toast; subprocess gagal → event `ui_mission_failed` (kini membawa `goal` agar bisa dicocokkan) → toast error di UI.
- Perbaikan: `/api/mission/<id>` kini menyertakan `url` file artifact (konsisten dengan `/api/artifacts`).

### Keamanan tetap by-design
- Bind loopback; upload & misi baru hanya saat `ui.enabled`; lampiran lewat PathJail (nama disanitasi, id `upl_<ULID>` pola-ketat, traversal/secret → 404); ZIP artifact lewat `resolve_read` per berkas; body > batas → 413.

### Angka
- **545 test hijau (100% offline)** (+7: upload simpan/saji/validasi/413/503, sanitize nama, listing arsip zip, ZIP misi termasuk path korup & 413, static baru + dag.js dihapus); ruff 0 error; mypy 0 error di 124 file.

---

## w7 — Control Center: app desktop Linux native (29 Des 2026)

### App desktop sungguhan (ala Antigravity/OpenCode UX)
- **`mais ui`**: server UI lokal stdlib asyncio (pola `prometheus_client` — TANPA dependensi baru) + peluncur jendela app `ui/app_window.py` (chromium `--app`, `--class=mais-control-center`; fallback browser) — terasa aplikasi native, bukan "buka website".
- **Pasang ke menu Linux**: `python -m scripts.install_desktop_app` menulis `.desktop` + ikon ke `~/.local/share/` (muncul di GNOME/KDE launcher); `--uninstall` untuk lepas.
- **SPA vanilla** (`ui/static/`, ~65 KB, tanpa framework/CDN): tema gelap, 6 tab (Ringkasan/Misi/Event/Model Mesh/Artifact/Sistem), sparkline canvas, palet perintah **Ctrl-K**, navigasi keyboard **1-6/N/R**, drawer detail node, toast, badge status, responsif sidebar mini. *(Diganti UI chat di w7.1 — lihat seksi di atas.)*

### Fitur inti
- **SSE live** (`/api/events/stream`): event baru mengalir tanpa refresh (keepalive ping, reconnect backoff, jeda saat hover/tombol).
- **REST read-only**: `/api/status /api/missions /api/mission/<id> /api/events /api/models /api/artifacts /api/config /healthz`; file artifact disajikan lewat **PathJail penuh** (secret/traversal → 404).
- **Misi baru dari form** → subprocess `mais plan` + `mais run latest` (guardrail input + backpressure TETAP jalur produksi — UI bukan pintu belakang); event `ui_mission_submitted/finished/failed`.
- **DAG interaktif** (`dag.js`): layout berlapis topologis, edge selesai hijau, klik node → drawer detail (kriteria, dependen, percobaan). *(Dihapus di w7.1 bersama UI lama.)*
- Ringkasan sistem: chain model + kebijakan ensemble + guardrails dari SSOT — **tanpa sekali pun nilai API key keluar server**.

### Keamanan by-design
- Bind SELALU loopback (SSOT `ui.host`); body POST dibatasi `max_body_bytes`; goal dibatasi `goal_max_chars`; `ui.enabled=false` → 503.
- `api_data.py` murni read-only (UI tidak pernah menulis state DB).

### Angka
- **538 test hijau (100% offline)** (+21: rute API/static/POST/SSE socket e2e, PathJail artifact, installer desktop, argv subprocess, app window); ruff 0 error; mypy 0 error di **124 file source** (+`ui/api_data.py` `ui/control_center.py` `ui/app_window.py` `scripts/install_desktop_app.py` `scripts/seed_demo_ui.py`).

---

## w6.2 — Hardening: eskalasi adaptif + konsensus visual + slug guard terverifikasi (29 Des 2026)

### Eskalasi adaptif (retry = lebih banyak compute)
- `BaseWorker.ensemble_policy(mission_id, attempt)`: node yang gagal lalu dicoba ulang OTOMATIS naikkan n_samples (+1 per attempt, cap `ESCALATION_SAMPLE_CAP=4`) + event `ensemble_escalated` — kegagalan = sinyal jawaban mudah tidak cukup; retry dengan compute sama cenderung gagal lagi.
- Semua worker kritis (auditor/research/coder/vision_qa) meneruskan `task.attempt`.

### Konsensus visual (vision_qa)
- Misi hard/critical: skor rubrik VLM via self-consistency (mayoritas kanonik) + event `vision_consensus` — penilaian visual konsisten lintas sampel jauh lebih tahan halusinasi VLM tunggal.

### Validasi & UX
- Slug guardrails DIVERIFIKASI: `nvidia/llama-3.1-nemoguard-8b-content-safety` (katalog: Free Endpoint ada tapi DEPRECATED; klaim w6 sebelumnya "content-control" salah — 404, dikoreksi; heuristik offline tetap primus, nemoguard default OFF).
- `mais probe` tanpa key: pesan jelas "tanpa key NIM — isi config/keys.env dulu" (sebelumnya error kabur "Illegal header value b'Bearer '").
- `probe_endpoints` tanpa key: panduan instalasi keys.env sebelum exit 1 (bukan daftar "model hilang" yang menyesatkan).
- `tools/eval.py` mode baru `bon`: best-of-N 3 draf lintas chain + hakim JudgeDecision (default --mode single,sc,moa,bon).

### Angka
- **517 test hijau (100% offline)** (+4); ruff 0 error; mypy 0 error di 119 file.

---

## w6.1 — God-Tier Push: complexity routing penuh + eval harness (29 Des 2026)

### Complexity routing NYATA (bukan hanya classifier)
- **Migrasi 003**: kolom `missions.complexity` (easy|medium|hard|critical) — diisi otomatis saat `plan()` oleh `classify_complexity` (decision-8b, gate `ensembles.complexity_gate`); event `complexity_classified` + field `PlanOutcome.complexity`.
- **BaseWorker.mission_complexity/ensemble_policy**: seluruh worker kini membaca kebijakan misinya (NULL/gate off -> medium, gagal-aman total).

### Ensemble dijalurkan ke SEMUA worker kritis
- **Auditor**: misi hard/critical -> verdict via self-consistency voting (n_samples sampel, mayoritas kanonik) + event `auditor_consensus` — critic konsisten = gerbang kualitas sistem jauh lebih andal.
- **Research**: misi hard/critical + moa -> `mixture_of_agents_structured`: 3 model menulis laporan paralel -> synthesizer menggabungkan (skema sama, falloff draf pertama) + event `research_moa`.
- **Coder**: misi hard/critical -> **best-of-N lintas model dengan sandbox pytest sebagai JURI NYATA** — kandidat pertama yang lulus verifikasi nyata menang (verifikasi gratis lokal, bukan tebakan model).

### Harness evaluasi terukur — `tools/eval.py`
- 12 soal penalaran deterministik (aritmetika multi-langkah/logika/barisan), 3 mode: `single` vs `sc` (self-consistency n=3) vs `moa` — akurasi + jumlah panggilan diukur per mode; laporan JSON ke `logs/report/eval_*.json`.
- Ini tolok ukur INTERNAL untuk memaksimalkan konfigurasi secara terukur (bukan klaim kosong): ubah policy SSOT -> ukur ulang -> bandingkan.

### Verifikasi pengguna diterima
- **qwen/qwen4-35b-a3b dikonfirmasi BISA DIPAKAI lewat panggilan nyata oleh pemilik repo** (29 Des 2026; structured output + function calling + reasoning, 1M ctx) — dipulihkan ke posisi workhorse: chain worker/critic_code posisi-2, primary untuk worker_research_2 / head_qa_sre / worker_coder_2 (render tag free di halaman katalog memang tidak konsisten; bukti panggilan sukses menang; chain fallback tetap melindungi).

### Angka
- **513 test hijau (100% offline)** (+10); ruff 0 error; mypy 0 error di **119 file source** (+tools/eval.py).

---

# CHANGELOG — MAIS (Multi-Agent AI System Swarm)

Format: satu seksi per gelombang implementasi; angka test = hasil `pytest`
nyata pada akhir gelombang (kalibrasi ulang selalu via pytest, bukan klaim).

## w5.2 — NemoGuard offline + instrumentasi diagnosik CI (Des 2026)

**478 test hijau (+12 baru); ruff bersih; `mypy` 0 error di 117 file sumber
(`core/ tools/ mcp/ ui/ scripts/ assets/`); 117 file source (~19.980 baris)
+ 67 file test (~14.000 baris).**

### Diagnosa CI (run `ci` pertama, `04d7d41` — step "Pytest (offline)" merah kedua matrix)
- **Semua percobaan reproduksi lokal GAGAL menemukan akarnya** (tetap hijau):
  venv segar + versi dependensi persis CI, TZ=UTC + LC_ALL=C.UTF-8, simulasi
  boot-awal `time.monotonic`, CPU starvation 3x, audit urutan direktori —
  ditambah w5.2: **simulasi env runner GitHub Actions lengkap** (`CI=true`,
  `GITHUB_ACTIONS=true`, `RUNNER_*`, `GITHUB_*`, HOME berbeda, `env -i`) pada
  venv dependensi persis CI + editable install → 478/478 hijau; audit SQL
  (vanilla, tak sensitif versi SQLite), psutil (API stabil), tanpa ketergantungan
  `.git`/hardware. Run total hanya 65 dtk vs suite ~31 dtk → indikasi pytest di
  CI gagal cepat (kemungkinan error massal level koleksi/fixture), tapi raw log
  butuh akses admin — tidak terbaca dari API publik.
- **Instrumentasi (aksi nyata)**: `pytest-github-actions-annotate-failures>=0.2`
  masuk extras `dev` — aktif HANYA di runner (`GITHUB_ACTIONS=true`, inert
  lokal), setiap test gagal di CI muncul sebagai anotasi check-run yang bisa
  dibaca via API publik `check-runs/<id>/annotations` tanpa raw log.
- **Minta bantuan user**: paste 50–100 baris TERAKHIR log step "Pytest
  (offline)" yang gagal (menu ⚙ → raw logs) ATAU push bundle ini saja — run
  berikutnya otomatis memunculkan nama test gagal sebagai anotasi.

### NemoGuard — integrasi skor model NIM (E-OBS-01, IMPLEMENTATION_STATUS §3 #3)
- `core/guardrails/nemoguard.py` (117 file source): klien skor model pola
  JailbreakDetect via `NimEngine` + `StructuredOutput` (skema-in-prompt
  `NemoGuardScore {score 0..1, reasons[]}` + repair-pass E-API-03) — kontrak:
  config off (default) / teks kosong / tanpa key / model error / JSON rusak →
  `scan()` None, heuristik TETAP memutuskan sendiri (offline-safe total).
- `GuardPipeline.check_input` langkah 3b: skor model digabung PROBABILISTIK-OR
  (`combine_or`) dengan skor heuristik terhadap ambang SSOT `score_block` —
  model bisa MENDORONG blokir, tidak pernah MEMBATALKAN blokir heuristik;
  event/repo mencatat `model_score` (teks mentah tetap TIDAK disimpan — hash16).
- Wiring produksi: `cmd_plan` menyuntik `NemoGuardClient(rt.settings, rt.engine)`
  (LAZY — klien tidak membangun engine sendiri); SSOT `guardrails.nemoguard`
  (default OFF, slug `nvidia/nemoguard-jailbreak-detect-v1` + fallback_models +
  max_tokens + temperature).
- 12 test offline baru (`tests/unit/test_nemoguard.py`, total 67 file test):
  off-tanpa-panggilan, skor valid/benign, error-500 → None, JSON rusak
  menguras repair-pass (retries tercatat), teks kosong, SSOT default dari YAML,
  pipeline merge mendorong blokir / lolos / heuristik tetap memutuskan saat
  model down / tanpa klien identik pra-integrasi / model tidak membatalkan
  blokir heuristik; privasi (teks mentah tidak pernah masuk event/repo).

### Kalibrasi dokumen
- README, IMPLEMENTATION_STATUS, CHANGELOG dihitung ulang via pytest/git nyata:
  478 test / 117 source / 67 test file; §3 #3 dipindah ke "verifikasi model
  nyata menunggu API key"; keputusan desain NemoGuard dicatat di §4.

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
  RAM/disk/CPU/fd proses, breaker/key/ladder, guardrail 24 jam, cache/mission; stdlib asyncio).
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

## w6 — Astra-Class Upgrade (28 Des 2026)

### Riset & koreksi katalog NIM (jawaban "model ini bisa dipakai atau enggak")
- **Katalog diverifikasi langsung** (build.nvidia.com, 28 Des 2026): Free Endpoint dikonfirmasi untuk super-vl-120b / ultra-550b / lightning-30b / omni-30b / kimi-k3.1-pro / minimax-m3.1-flash / perplexity-decider-v1.3 / decision-8b / llama-3.2-nv-embedqa-1b-v2 / arctic-embed-l.
- **Salah-konfigurasi lama dipangkas**: chain embed lama (`embed-qa-4` halaman 404; `nemotron-3.5-embed-8b/-1b` download-only tanpa hosted gratis) membuat memori 3-lapis SELALU jatuh diam-diam ke hashing 512-dim. Chain embed baru: `llama-3.2-nv-embedqa-1b-v2` → `snowflake/arctic-embed-l` → `local:hashing-embed`. `qwen4-35b-a3b` (tag free tidak terlihat) hanya dipakai sebagai fallback TERAKHIR. Slug nemoguard diganti `nvidia/llama-3.1-nemoguard-8b-content-control`.
- **`tools/probe_endpoints --live`**: 1 panggilan nyata per model (chat 1-token + embed ping) — menjawab definitif "bisa dipakai atau tidak" (manifest saja tidak cukup). Exit 2 bila panggilan nyata gagal. Hasil ikut tertulis ke `contracts/endpoint_contracts.json`.
- **`embed_degraded` event**: degradasi embedding ke hashing kini TERLIHAT (maks 1/10 menit) — tidak lagi membusuk diam-diam.

### Engine NIM (model thinking + per-model params)
- `ChatResult.reasoning` + adapter mengumpulkan `delta.reasoning_content` (Ultra/Omni) — chunk reasoning menjaga watchdog idle tetap hidup (fase thinking panjang ≠ hang).
- `models.model_params` (SSOT): merge payload per-model (`chat_template_kwargs` thinking Ultra, `reasoning_budget` Omni) + `max_tokens_cap` memotong max_tokens pemanggil (anti 400; 24000 → 16384 berbasis sampel resmi).

### Lapisan ensemble test-time-compute (`core/nimmesh/ensembles.py`, gate `ensembles` SSOT)
- **Cross-model GoT**: cabang dekomposisi memakai model BERBEDA (orchestrator/coder/worker) — diversitas model > diversitas prompt.
- **Multi-judge vote**: 3 hakim chain beda → mayoritas (seri → index kecil, deterministik).
- **`best_of_n` / `self_consistency` / `mixture_of_agents`**: pustaka ensemble siap pakai (judge terstruktur / mayoritas hash kanonik / synthesizer layer-2), gagal-aman total ke jalur tunggal.
- **Complexity routing**: `classify_complexity` via decision-8b → kebijakan `ensembles.policy` (n_samples/debate/moa per tingkat).
- **Reflexion coder**: kegagalan pytest → kritik-diri → regen in-worker sebelum requeue pool (hemat siklus scheduler); event `coder_reflexion`.

### Bug nyata dipangkas (ditemukan test w6)
- **Stale `__pycache__`**: regen file berukuran sama dalam detik yang sama → bytecode lama dianggap valid (mtime+size) → sandbox menjalankan kode LAMA; reflexion "tidak pernah sembuh". Fix: `sys.dont_write_bytecode` runner + bersihkan `__pycache__` per ronde (5/5 deterministik).
- **Test tergantung lingkungan**: test "tanpa blender" gagal di laptop pemilik repo (blender asli terinstal). Fix: injeksi BlenderCtl binary mati.
- **Anti-brittle**: 16 file test yang mem-hardcode nilai SSOT ditulis ulang derivatif dari settings (tuning config tidak lagi merusak test); E-OBS-03 memakai cermin murni `evaluate()`.
- Tuning evidence-based: `worker_prompt_max_tokens 16384` (sampel resmi), `similarity_gate 0.95` (0.92 = risiko cache-hit salah), `heavy_semaphore 3` (RAM 8-16 GB), `burst_max_close 2` (3 burst <1 s terlihat abuse), AIMD increase 0.6 / decrease 0.4 / floor 8 dipertahankan (test mengunci kontrak clamp floor).

### Angka
- **503 test hijau (100% offline)** — naik dari 478 (+25: ensembel 14, model-params/reasoning/embed-degraded/probe-live 6, cross-model/multi-judge 4, reflexion 1).
- ruff 0 error; mypy 0 error di **118 file source** (+1 modul baru `core/nimmesh/ensembles.py`).
