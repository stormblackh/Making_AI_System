# ROADMAP.md — Rencana Implementasi Bertahap (Modular: 1 File = 1 Tanggung Jawab)

**Versi:** 1.0.0 (Draft Perencanaan — Fase 0 Riset & Rekayasa)  
**Status:** Pedoman mutaal untuk fase coding.  
**Prinsip utama:** Satu file Python = satu tanggung jawab. Tidak ada file monolitik. Tidak ada kode `.py` sebelum keempat dokumen blueprint disetujui.  
**Lokasi root proyek:** `/mnt/DATA/sendiri/Real_AI_System`  
**Endpoint NVIDIA NIM:** `https://nvidia.com/v1` (terverifikasi aktif via `curl` Shell)  
**Tanggal:** 21 Desember 2026

---

## 1. Prinsip Implementasi

| Prinsip | Deskripsi |
|---------|-----------|
| **1 file = 1 tanggung jawab** | Tidak ada `utils.py` sampah; tidak ada `main.py` raksasa. File >400 baris wajib dipecah. |
| **Async-first** | Seluruh runtime satu event loop; blok-sinkron (`sqlite3`, psutil) hanya via `asyncio.to_thread`. |
| **Pydantic ≥2 di batas setiap modul** | Kontrak divalidasi di lapisan i/o, tidak ada dict liar lintas modul. |
| **Dependensi minimal** | `httpx`, `pydantic`, `pyyaml`, `psutil`, `pillow`, `sqlite-vec` (ops.) — sisanya stdlib. Tiap dependensi baru wajib satu paragraf justifikasi di PR. |
| **Testing menyatu dengan development** | Unit per modul + contract probe + chaos-test di Fase 6; tidak ada fase "Testing nanti". |
| **Git discipline** | Commit kecil dengan scope `phase-N: <hal>`; branching per fase; squash-merge ke `main` saat fase lulus acceptance. |
| **Dilarang menulis kode melewati fase** | Fase 4 tidak boleh mulai sebelum Fase 3 acceptance lulus (kecuali pekerjaan dokumentasi). |
| **Semua teknik gratis** | Tidak ada layanan berbayar; NVIDIA NIM free tier; Pollinations.ai (FLUX gratis); edge-tts (TTS lokal); Blender MCP + Geometry Nodes (3D gratis); Blender Camera Rig + FFmpeg (video gratis); Docker lokal; Prometheus + Grafana (observability gratis); OpenTelemetry (tracing gratis); NemoGuard (guardrails gratis) |

---

## 2. Struktur Repositori Target

```
Real_AI_System/
├─ ARCHITECTURE.md              # Blueprint arsitektur (SUDAH ADA)
├─ EDGE_CASES_AND_RESILIENCE.md # Analisis kegagalan & self-healing (SUDAH ADA)
├─ SCHEMAS_AND_STATE.md         # Skema DB, state, kontrak data (SUDAH ADA)
├─ ROADMAP.md                   # Rencana implementasi (dokumen ini)
├─ README.md                    # Index + quickstart + status fase
├─ .env                         # NVIDIA_API_KEY, POLLINATIONS_API_KEY (DIAMKAN, gitignored)
├─ .env.example                 # Template key (bisa di-commit)
├─ .gitignore                   # Git ignore ketat (lihat §3)
├─ pyproject.toml               # Dependensi + tool config (ruff, mypy, pytest)
│
├─ config/
│   └─ swarm_config.yaml        # SSOT topologi (spesifikasi di SCHEMAS §6.7)
│
├─ contracts/                   # Skema JSON hasil ekspor Pydantic (versi)
│   └─ envelope.schema.json
│
├─ skills/                      # Dynamic Skill Loader (SOP per kategori, pola NVIDIA/skills)
│   ├─ index.yaml               # Indeks semua SKILL.md
│   ├─ endurance/
│   │   └─ session-memory/SKILL.md
│   ├─ nim-api/
│   │   ├─ endpoint-families/SKILL.md
│   │   └─ rate-limit-recovery/SKILL.md
│   ├─ retrieval/
│   │   └─ retrieval-recipes/SKILL.md
│   ├─ speech/
│   │   └─ speech-api/SKILL.md
│   ├─ 3d/
│   │   └─ usd-blender-tuning/SKILL.md
│   ├─ code/
│   │   └─ sandbox-verification/SKILL.md
│   └─ _auto/                   # Hasil auto-authoring (runtime menulis di sini)
│
├─ core/                        # Mesin inti swarm (1 file = 1 tanggung jawab)
│   ├─ __init__.py
│   ├─ ids.py                   # ULID/time helper (murni, tanpa dependensi)
│   ├─ config_loader.py         # Muat & validasi swarm_config.yaml (Pydantic Settings)
│   ├─ nim_client.py            # Klien NVIDIA NIM (Endpoint A: LLM/VLM/Embedding)
│   ├─ pollinations_client.py   # Klien Pollinations.ai (Endpoint B: 2D Image FLUX)
│   ├─ edge_tts_client.py       # Klien edge-tts (TTS lokal, 100% gratis)
│   ├─ blender_ctl.py           # Blender MCP controller (Geometry Nodes, Shader Nodes PBR, render 4 sudut)
│   ├─ ffmpeg_ctl.py            # FFmpeg encode/decode video dan audio
│   ├─ key_pool.py              # 5-key pool: LRU rotasi, cooldown, health
│   ├─ limiter.py               # AIMD token bucket per key × model
│   ├─ breaker.py               # Circuit breaker per key × model & model global
│   ├─ priority_queue.py        # Antrean tugas berbasis peran (VIP/TINGGI/MENENGAH/RENDAH)
│   ├─ resource_guard.py        # Local Resource Guard (asyncio.Semaphore max 2-3)
│   ├─ structured_output.py     # Wrapper Instructor + Pydantic (auto-retry korektif)
│   ├─ dbos_engine.py           # DBOS / mesin transaksi SQLite WAL (checkpointing, idempotensi)
│   ├─ dag_executor.py          # Eksekusi DAG (topological sort, deteksi deadlock, resume)
│   ├─ supreme_orchestrator.py  # Supreme Brain: GoT + HTN + Auto-Abstraction + DAG
│   ├─ division_critic.py       # Division Heads / Critics (QA & evaluasi)
│   ├─ worker_base.py           # Base class Specialist Worker (identitas, budget, inbox)
│   ├─ divisions.py             # 4 kepala divisi (Research, Engineering, Game Assets, QA & SRE)
│   ├─ scheduler.py             # Lane priority + aging + starvation floor
│   ├─ sentinel.py              # Watchdog: ladder, scaling, decay, backup, wind-down, watchdog proses utama
│   ├─ skill_loader.py          # Dynamic Skill Loader (muat SKILL.md sesuai kategori)
│   ├─ skill_author.py          # Skill Auto-Authoring (tulis SKILL.md baru dari solusi)
│   ├─ skill_registry.py        # Scan + parse frontmatter + sync DB
│   ├─ skill_matcher.py         # Embedding match task ↔ skill
│   ├─ session_memory.py        # Manajemen session_state.md, timeline.md, files.md, handoff.md
│   ├─ vector_memory.py         # Arsitektur memori vektor (SQLite + sqlite-vec / numpy fallback)
│   ├─ embedder.py              # NIM embed + fallback lokal (e5-small)
│   ├─ semantic_cache.py        # Semantic caching (key = sha256, gate 0.98, TTL 24h)
│   ├─ memory_decay.py          # Decay job + archive (τ=14 hari)
│   ├─ mcp_client.py            # Klien MCP (Blender MCP + Filesystem MCP)
│   ├─ trimesh_validator.py     # Fast Headless 3D Pre-Validation (Trimesh 5.2.5)
│   ├─ sandbox_executor.py      # NemoClaw-inspired sandbox eksekusi kode terisolasi
│   ├─ trace_recorder.py        # Pelacakan agent traces (NemoClaw)
│   ├─ self_healing.py          # Protokol pemulihan otomatis (retry, fallback, re-assign)
│   ├─ watchdog.py              # Watchdog proses Blender MCP & sandbox (deteksi zombie)
│   ├─ health_check.py          # Health check NIM + MCP (auto-discovery model down/deprecated)
│   ├─ endurance_monitor.py     # Monitoring 12-jam (RAM, disk, CPU, context compression)
│   ├─ reswatch.py              # RAM/disk/thermal watchdog
│   ├─ paths.py                 # PathJail allowlist (anti path-traversal)
│   └─ main_entry.py            # Titik masuk utama (tidak berisi logika bisnis, hanya wiring)
│
├─ assets/                      # Pabrik aset (2D, 3D, video, audio)
│   ├─ art2d.py                   # Adapter Pollinations → PNG + validasi
│   ├─ three_d.py                 # Blender MCP controller (Geometry Nodes, PBR, render 4 sudut)
│   ├─ video.py                   # Blender Camera Rig + FFmpeg → MP4 1080p/60fps
│   ├─ audio.py                   # edge-tts + FFmpeg normalisasi → WAV/MP3
│   ├─ blender_ctl.py             # Blender headless controller
│   └─ validators.py              # Magic bytes/mesh stats/rubrik entry
│
├─ localguard/                  # Eksekusi lokal terisolasi
│   ├─ guard.py                   # Semaphore + job table
│   ├─ reaper.py                  # Zombie sweep
│   ├─ sandbox.py                 # Eksekusi kode terisolasi (network deny, ulimit)
│   └─ reswatch.py                # RAM/disk/thermal watchdog
│
├─ ui/                          # Streamlit Dashboard (decoupled UI)
│   └─ dashboard.py               # DAG graph, key quota, chat, preview galeri
│
├─ mcp/                         # MCP Server Mode (untuk OpenCode/Kilo Code)
│   ├─ blender_mcp_server.py    # Server MCP untuk Blender (objek, material, kamera, render)
│   └─ filesystem_mcp_server.py # Server MCP untuk Filesystem (baca/tulis, direktori)
│
├─ memory/
│   └─ session/                 # Folder sesi (dibuat runtime per run_id)
│       └─ <run_id>/
│           ├─ session_state.md
│           ├─ timeline.md
│           ├─ files.md
│           └─ handoff.md
│
├─ workspace/                   # Working area agen (dihasilkan runtime)
│   ├─ code/                    # Kode yang dihasilkan agen
│   ├─ assets/
│   │   ├─ images/              # Hasil Pollinations FLUX
│   │   ├─ models/              # Hasil Blender .glb
│   │   └─ video/               # Hasil FFmpeg
│   └─ temp/                    # File sementara (dibersihkan otomatis)
│
├─ state/                       # Database SQLite (gitignored)
│   ├─ mais.db                  # DB utama (WAL mode)
│   ├─ memory.db                # DB vektor (opsional, terpisah I/O)
│   └─ backups/                 # Backup harian (gitignored)
│
├─ logs/                        # Log sistem (dihasilkan runtime)
│   ├─ session.log
│   └─ report/                  # Laporan harian markdown
│
├─ tools/                       # Skrip utilitas (non-produksi)
│   ├─ preflight.sh             # Cek Python ≥3.11, Blender ≥5.0, ffmpeg ≥6.0, disk ≥20 GB, RAM ≥8 GB
│   │   dan koneksi ke https://nvidia.com/v1 + https://gen.pollinations.ai/v1
│   ├─ probe_endpoints.py       # Fase 1: contract probe suite (GET /v1/models)
│   ├─ chaos.py                 # Fase 6: kill -9, 429-fake, zombie-fake
│   └─ bench.py                 # Soak metrics exporter
│
├─ tests/                       # Pengujian per modul (mirror src/)
│   ├─ unit/ (per modul)
│   ├─ contract/ (skema Pydantic vs fixtures)
│   └─ chaos/ (skenario E-XXX dari EDGE_CASES_AND_RESILIENCE.md)
│
├─ scripts/                     # Skrip utilitas (non-produksi)
│   ├─ setup_env.sh
│   ├─ healthcheck_all.py
│   └─ reset_state.py
│
├─ requirements.txt             # Dependensi Python (terkunci versi minimum)
├─ LICENSE                      # Lisensi proyek
└─ docker-compose.yml           # Opsi container untuk seluruh stack
```

**Pemetaan tanggung jawab → file dijaga 1:1.** Contoh: AIMD hanya di `limiter.py`; breaker hanya di `breaker.py`; PathJail ada di `core/paths.py` (satu implementasi, dipakai `sandbox.py` & `assets/validators.py`).

---

## 3. `.gitignore` Ketat (Melindungi `.env` dan Aset Besar)

```gitignore
# ============ SECRETS (prioritas #1) ============
config/keys.env
*.env
!config/keys.env.example
*_api_key*
credentials*

# ============ STATE & DATA LOKAL ============
state/
!state/.gitkeep
*.db
*.db-wal
*.db-shm
backups/
*.sqlite

# ============ OUTPUT RUNTIME ============
work/
assets/
tmp/
output/
artifacts/

# ============ PYTHON ============
__pycache__/
*.py[cod]
.venv/
venv/
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
dist/
build/
*.egg-info/

# ============ TOOL & IDE ============
.idea/
.vscode/
*.swp
.DS_Store

# ============ BERKAS BESA HASIL GENERASI ============
*.glb
*.blend1
*.mp4
*.wav
!docs/examples/*.png

# ============ LOG ============
logs/
*.log
```

**Kebijakan:** Repo hanya berisi kode + konfigurasi + skill + dokumentasi + test. Key, DB, artifact, log — semuanya lokal. `state/`, `work/`, `assets/` dibuat oleh bootstrap (Fase 0) dengan `.gitkeep`.

---

## 4. Rencana Implementasi Bertahap (Fase)

Setiap fase memiliki **acceptance criteria** yang terukur. Satu file = satu tanggung jawab.

### Fase 0 — Bootstrap & Preflight (Saat Ini)

**Tujuan:** Repo siap dikembangkan; dokumen blueprint menjadi baseline; tooling terpasang.

**Tanggung jawab per file:**
- `tools/preflight.sh`: Cek Python ≥3.11, Blender ≥5.0, ffmpeg ≥6.0, disk ≥20 GB, RAM ≥8 GB, koneksi ke `https://nvidia.com/v1` (tanpa key, cukup DNS/TCP), koneksi ke `https://gen.pollinations.ai/v1`, `edge-tts` terpasang.
- `pyproject.toml`: Dependensi terkunci versi minimum + ruff/mypy/pytest config.
- `.gitignore` + `config/keys.env.example` + direktori `state/ work/ assets/ tmp/ logs/` dengan `.gitkeep`.
- `README.md`: Index blueprint, status fase checklist.

**Acceptance criteria (terukur):**
- [ ] `git clone` baru → `bash tools/preflight.sh` exit 0 di laptop target.
- [ ] `ruff check .` + `mypy core/` bersih pada repo kosong-modul.
- [ ] 4 dokumen blueprint ter-commit di `main` dan ter-link di README.

---

### Fase 1 — Fondasi: State, Config, NimMesh

**Tujuan:** Semua panggilan network percaya-diri; DB hidup; kontrak Pydantic beku (freeze) v1.

**Tanggung jawab per file:**
- `core/config_loader.py`: Muat `swarm_config.yaml`, validasi skema, expose settings ke seluruh sistem.
- `core/ids.py`: ULID/time helper (murni, tanpa dependensi eksternal).
- `core/contracts/*`: Model Pydantic (Envelope, MissionSpec, TaskAssign, TaskResult, ArtifactRef, Verdict, SkillProposal, dll.).
- `core/state/db.py` + `core/state/migrations/001.sql`: Koneksi WAL, migrasi, integrity check.
- `core/nimmesh/engine.py`: Pipeline queue → picker → limiter → adapter → recorder.
- `core/nimmesh/keypool.py`: LRU + cooldown + health key (5 key).
- `core/nimmesh/limiter.py`: AIMD token bucket per key × model.
- `core/nimmesh/breaker.py`: Circuit breaker per key × model & model global.
- `core/nimmesh/adapters/chat.py`: SSE + watchdog idle/partial.
- `core/nimmesh/adapters/embeddings.py`: `input_type` + batch ≤32.
- `core/pollinations_client.py`: Pollinations.ai FLUX image generation (OpenAI-compatible, gratis tier).
- `core/edge_tts_client.py`: edge-tts (Microsoft Edge Neural TTS, 100% lokal).
- `tools/probe_endpoints.py`: Contract probe suite (GET /v1/models NIM, GET /v1/models Pollinations, manifest diff).

**Acceptance criteria:**
- [ ] `probe_endpoints.py` dengan 5 key menghasilkan `endpoint_contracts.json`: daftar model union NIM + Pollinations, latency, dan bentuk respons per family — **probe mengonfirmasi atau mengoreksi slug di `swarm_config.yaml`**.
- [ ] 1 panggilan chat sukses per adapter `chat` (streaming, `finish_reason` terbaca) dan `embeddings` (dengan `input_type`) — dengan key idle (tidak mengganggu pool produksi).
- [ ] 1 panggilan image generation sukses via Pollinations.ai (`black-forest-labs/flux.1-schnell`) → menerima file PNG/JPG.
- [ ] 1 panggilan TTS sukses via edge-tts → menerima file .wav/.mp3.
- [ ] Kill -9 proses di tengah transaksi → boot ulang: DB integrity ok, 0 data loss (WAL recover).
- [ ] Limiter: script mengirim 50 RPM pada 1 key → AIMD turun ke floor, tidak ada 429 ke server lebih dari 1× (di-mock server rate-limit di test).
- [ ] Model rotation per sub-agen: 15 sub-agen masing-masing memiliki model default yang berbeda (lihat `agent_model_map` di `swarm_config.yaml`), tidak semua menggunakan satu model yang sama.
- [ ] Fallback model otomatis: jika model default kena 429, worker beralih ke fallback 1, lalu fallback 2, tanpa mengganggu worker lain.
- [ ] Supreme Brain prioritas VIP: antrean VIP terpisah untuk Supreme Orchestrator, tidak terpengaruh beban worker.
- [ ] `pytest tests/unit -q` hijau; mypy bersih.

---

### Fase 2 — Orchestrator, DAG, Blackboard

**Tujuan:** 1 kalimat → DAG valid terjadwal; state machine hidup.

**Tanggung jawab per file:**
- `core/state/blackboard.py`: Single-writer + optimistic-lock.
- `core/state/dag_repo.py`: CRUD node/edge + legal-transition guard.
- `core/state/queue_repo.py`: CRUD antrean eksekusi.
- `core/state/checkpoint.py`: Jurnal + crash-recovery reconcile.
- `core/state/events_repo.py`: Log event.
- `core/orchestrator/orchestrator.py`: Pipeline 6 tahap (Intake → Clarify → GoT → Critique → Emit DAG → Budget & Dispatch).
- `core/orchestrator/clarify.py`: Clarify-loop (max 2 ronde).
- `core/orchestrator/got_decompose.py`: 3 kandidat DAG + self-critique.
- `core/orchestrator/dag_validate.py`: Acyclic/orphan/budget/cost (kode, bukan LLM).
- `core/orchestrator/milestone.py`: Milestone review + roll-up konteks.
- `core/swarm/scheduler.py`: Lane priority + aging + starvation floor.

**Acceptance criteria:**
- [ ] CLI `mais plan "buat tower-defense mini dengan 5 menara"` menghasilkan `missions` + `dag_nodes` (≥6 node, tipe sesuai), `dag_edges` acyclic terbukti, semua node punya acceptance_criteria non-kosong dan `est_cost` terisi.
- [ ] Legal-transition guard: setiap transisi ilegal (mis. `failed→passed`) melempar `IllegalTransition`.
- [ ] Node `failed` dengan attempt<3 dan aksi mutasi → otomatis re-queue (`retries` tercatat, reason kode E-).
- [ ] Blackboard optimistic-lock: dua delta konflik paralel → 1 apply, 1 rebase, event `bb_conflict`.
- [ ] Checkpoint node + heartbeat jalan; restart di tengah → node kembali `ready` bukan `running`-hantu (test kill acak 20×).

---

### Fase 3 — Worker Pool, Divisi, Sandbox

**Tujuan:** Misi kode end-to-end jalan di sandbox; kritik auditor; debate-depth hidup.

**Tanggung jawab per file:**
- `core/swarm/worker_base.py`: Base class Specialist Worker.
- `core/swarm/divisions.py`: 4 kepala divisi (Research, Engineering, Game Assets, QA & SRE).
- `core/swarm/workers/research.py`: Worker riset.
- `core/swarm/workers/coder.py`: Worker coding.
- `core/swarm/workers/auditor.py`: Critic kode.
- `core/localguard/guard.py`: Semaphore + job table.
- `core/localguard/reaper.py`: Zombie sweep.
- `core/localguard/sandbox.py`: Eksekusi kode terisolasi.
- `core/localguard/paths.py`: PathJail allowlist.
- `core/localguard/reswatch.py`: RAM/disk/thermal watchdog.
- `core/memory/embedder.py`: NIM embed + fallback lokal.
- `core/memory/vectors.py`: Store + query + namespace.
- `core/memory/episodic.py`: Write/read episode.
- `core/observability/`: Metrics, report, logging setup.

**Acceptance criteria:**
- [ ] Misi "tulis util CLI fizzbuzz + test pytest" → kode di `work/`, **sandbox** menjalankan test: exit 0 → node `passed`; exit 1 → patch diperbaiki worker (≤2 revisi) tanpa campur tangan.
- [ ] Sandbox: script yang mencoba `socket.connect` → **diblok** (event `security`); script infinite-loop → kena `max_cpu_s` kill, re-queue.
- [ ] PathJail: kode yang menulis `/etc/x` atau `~/x` → ditolak `path_violation`.
- [ ] Debate-depth: fixture critic keras-kepala memicu ping-pong → depth mencapai 2 lalu **arbitr decision-model** memutuskan; tidak ada ronde ke-4.
- [ ] Reaper: fake zombie (proses sleep CPU0) → ter-kill ≤70 s.

---

### Fase 4 — Pabrik Aset (2D/3D/Video/Audio)

**Tujuan:** Modality penuh + closed-loop verification hidup, semua gratis (tanpa GenAI NIM yang error 404).

**Tanggung jawab per file:**
- `core/pollinations_client.py`: Pollinations.ai FLUX image generation → PNG/JPG.
- `core/edge_tts_client.py`: edge-tts (Microsoft Edge Neural TTS) → .wav/.mp3.
- `core/blender_ctl.py`: Blender MCP controller (Geometry Nodes, Shader Nodes PBR, render 4 sudut).
- `core/ffmpeg_ctl.py`: FFmpeg encode/decode video dan audio.
- `assets/art2d.py`: Adapter Pollinations → PNG + validasi.
- `assets/three_d.py`: Blender Geometry Nodes controller → .glb dengan topologi bersih, UV map, PBR material.
- `assets/video.py`: Blender Camera Rig + FFmpeg → .mp4 1080p/60fps.
- `assets/audio.py`: edge-tts + FFmpeg normalize → .wav/.mp3.
- `assets/blender_ctl.py`: Blender headless controller, render 4 sudut, convert.
- `assets/validators.py`: Magic bytes/mesh stats/rubrik entry.
- `core/mcp_client.py`: Klien MCP (Blender MCP + Filesystem MCP).
- `core/trimesh_validator.py`: Fast Headless 3D Pre-Validation.

**Acceptance criteria:**
- [ ] Misi "5 aset low-poly game: crate, barrel, tree, rock, chest" → 5 `.glb` lolos validasi berlapis (magic bytes, mesh stats, size) + render 4-sudut 512px + vision rubrik ≥8/12; Kimi K3.1 Pro mengendalikan Blender MCP via Geometry Nodes (bukan GenAI "satu tembak").
- [ ] `.glb` sengaja-rusak fixture → 3 regen dengan prompt-mutation berbeda, lalu placeholder 2D fallback — misi tetap `completed`.
- [ ] 2D Image via Pollinations FLUX: minimal 1 gambar valid (PNG, ukuran >2KB, non-blank).
- [ ] Video via Blender Camera Rig + FFmpeg: minimal 1 klip 1080p/60fps valid (ffprobe, durasi ≥1 s).
- [ ] Audio via edge-tts: minimal 1 file .wav valid (RMS > -60 dB, suara natural bahasa Indonesia/Inggris).
- [ ] Semaphore 2: menjalankan 4 render paralel hanya 2 concurrent.
- [ ] RAM floor dipicu → job ke-3 ditunda, bukan OOM.

---

### Fase 5 — Memori 3-Lapis & Skill System

**Tujuan:** Self-evolution permanen: retrieval kontekstual + skill loader + auto-authoring.

**Tanggung jawab per file:**
- `core/memory/cache.py`: Semantic cache penuh.
- `core/memory/decay.py`: Decay job + archive.
- `core/skills/loader.py`: Dynamic Skill Loader (T0/T1/T2 progressive disclosure).
- `core/skills/registry.py`: Scan + parse frontmatter + sync DB.
- `core/skills/author.py`: Auto-authoring pipeline + quality gate.
- `core/skills/matcher.py`: Embedding match task ↔ skill.
- `core/swarm/workers/librarian.py`: Worker librarian.
- `core/swarm/workers/skill_author.py`: Worker skill author.
- `skills/`: 7 skill seed (endurance, nim-api, retrieval, speech, 3d, code).

**Acceptance criteria:**
- [ ] Loader: injeksi T1 hanya skill dengan `skill_refs` di node (assert jumlah token prompt ≤ batas).
- [ ] Matcher: node `asset_3d` memilih `usd-blender-tuning` (cosine ≥0.72).
- [ ] Semantic cache: run misi riset berulang 2× → hit-rate ≥25%; cache **tidak** mengembalikan jawaban untuk prompt 1-kata-beda (gate 0.98).
- [ ] Auto-authoring: bug-pattern sukses 2× (fixture) → `SkillProposal` → SKILL.md di `skills/_auto/` lolos lint frontmatter + dedup + status `active` setelah regress-mission kecil PASS.
- [ ] Decay: 100 episode fixture usia 30 hari skor rendah → `archived=1`, index vektor menyusut, p99 query <250 ms.

---

### Fase 6 — Endurance & Self-Healing Hardening

**Tujuan:** Semua edge case di EDGE_CASES_AND_RESILIENCE.md ter-kunci regresi chaos.

**Tanggung jawab per file:**
- `core/swarm/sentinel.py`: Watchdog penuh (ladder, scaling, backup, wind-down).
- `core/state/db.py` (perluasan): WAL truncate policy.
- `core/observability/report.py`: Laporan harian markdown.
- `tools/chaos.py`: Chaos test suite.
- `tools/bench.py`: Soak metrics exporter.

**Acceptance criteria (chaos suite — setiap skenario mereferensikan ID E-):**
- [ ] `E-API-01`: Mock 429 storm (server fake) → throughput turun AIMD; misi tetap maju; event `rate_storm`.
- [ ] `E-API-02/03`: Stream yang hang + JSON terpotong (mock SSE) → watchdog abort, repair-pass, retry ≤3 — DLQ jika tetap.
- [ ] `E-SW-04`: Cycle disuntik manual ke runtime edges → detector menemukan <60 s dan memutuskan (node restart).
- [ ] `E-LOC-01/03/04`: Zombie Blender fake + disk fill fake + RAM fake → ladder jalan berurutan; tidak ada crash proses utama.
- [ ] `E-END-04`: `kill -9` acak 100× selama misi → resume 100%: 0 duplikat artifact, 0 node stuck, output semantik-identik (hash deliverable).
- [ ] 12-jam **simulated soak** (clock-dipercepat 60×, API mock): RAM stable (±10%), fd tidak tumbuh monoton, WAL <200 MB, 0 deadlock antrean.

---

### Fase 7 — E2E Missions & Soak Test 12 Jam

**Tujuan:** Bukti akhir di kondisi nyata (API sungguhan, laptop target, jendela 12 jam).

**Misi referensi:**
1. **Riset:** "Kajian perbandingan model 3D-gen untuk game indie + laporan".
2. **Kode:** "CLI tool CSV→chart + test + README".
3. **Aset:** "Asset pack 10 objek + thumbnail 4-sudut + trailer 10 detik + voiceover".

**Acceptance criteria (akhir):**
- [ ] Ketiganya `completed` dalam satu jendela 12 jam (boleh deferred lanjut sesi, dicatat).
- [ ] Laporan harian: RPM efektif rata-rata ≥120 dari 200 teoretis; hit-cache ≥20%; DLQ <10% node; 0 `path_violation`; 0 `security`.
- [ ] Skill baru minimal 1 ter-auto-authored selama soak dan sudah dipakai ulang di misi berikutnya.
- [ ] Stop di tengah jam-8 → resume besok: progres lanjut tanpa mengulang artifact yang sudah valid (assert hash konsisten).
- [ ] Laptop: tidak ada episode swap-killer; thermal event <3.

---

## Fase 8 — Observability, Guardrails & Self-Healing Hardening

**Tujuan:** Sistem observability lengkap, guardrails yang mencegah ancaman keamanan, dan self-healing yang lebih canggih untuk stabilitas 12 jam nonstop.

**Tanggung jawab per file:**
- `core/observability/prometheus_client.py` — Klien Prometheus untuk metrics
- `core/observability/grafana_dashboard.py` — Konfigurasi dashboard Grafana
- `core/observability/opentelemetry_tracer.py` — Distributed tracing dengan OpenTelemetry
- `core/guardrails/prompt_injection_detector.py` — Deteksi prompt injection
- `core/guardrails/content_safety.py` — Deteksi konten berbahaya
- `core/guardrails/topic_control.py` — Kontrol topologi obrolan
- `core/guardrails/output_guard.py` — Output guardrail
- `core/bulkhead.py` — Isolasi resource per jenis tugas (Bulkhead Pattern)
- `core/backpressure.py` — Backpressure handling untuk antrean tugas
- `core/graceful_degradation.py` — Degradation ladder otomatis

**Acceptance criteria:**
- [ ] Prometheus mengumpulkan metrik dari semua agen (RPM, latency, error rate, RAM, disk)
- [ ] Grafa dashboard menampilkan semua metrik penting secara real-time
- [ ] OpenTelemetry mencatat trace_id untuk setiap tugas dari mulai hingga selesai
- [ ] NemoGuard memblokir prompt injection dengan akurasi ≥95%
- [ ] Output Guardrail memblokir konten berbahaya dengan akurasi ≥90%
- [ ] Bulkhead pattern mencegah satu agen gagal menurunkan seluruh swarm
- [ ] Backpressure handling mencegah overload saat terlalu banyak request
- [ ] Graceful degradation bekerja saat sumber daya terbatas (sistem tetap berjalan dengan kapasitas terbatas)
- [ ] Chaos test untuk semua edge case E-OBS-01 sampai E-OBS-04 lulus
- [ ] 12-jam soak test dengan observability aktif tidak menurunkan performa >10%

---

## 5. Strategi Testing Keseluruhan

| Lapis | Alat | Fokus |
|-------|------|-------|
| Unit | pytest + fixture | Tiap modul mirror; tabel transisi; limiter AIMD; decay math |
| Contract | pytest + jsonschema fixtures | Pydantic ↔ `contracts/` — setiap bump kontrak = major |
| Probe | `tools/probe_endpoints.py` | API nyata NIM; wajib dijalankan ulang tiap sebelum misi besar |
| Chaos | `tools/chaos.py` | E-XXX scenario; mock httpx transport layer & fake OS events |
| Soak | `tools/bench.py` | 12-jam simulasi + riil; mem/fd/WAL/thermal |
| Skill regress | Mini-mission per skill baru | Gate sebelum `active` |

---

## 6. Risk Register

| Risiko | Prob. | Dampak | Mitigasi |
|--------|-------|--------|----------|
| Slug model berubah/rasa riset meleset | Tinggi | Sedang | Probe suite wajib Fase 1; chain fallback; manifest auto-diff |
| Free tier NIM diperketat >40 RPM global | Sedang | Tinggi | AIMD + priority lane; mode energy-saver; skills `rate-limit-recovery` |
| Laptop spek rendah (RAM 8 GB) kurang | Sedang | Tinggi | Semaphore=1 preset `low_spec`; render 256px; malam-media |
| 12-jam: thermal/swap | Sedang | Tinggi | Sentinel ladder; night-shift media opsional; hard_max 14 jam |
| Reflection-loop membakar token | Sedang | Sedang | Debate cap + arbitr murah (E-SW-01) — sudah desain |
| Auto-skill spam duplikat | Sedang | Rendah | Dedup 0.90 + quality gate + quarantine |
| SQLite lock contentions | Rendah | Sedang | Single-writer Keeper; to_thread semua; WAL checkpoint |

---

## 7. Definition of Done Global

Proyek dinyatakan **v1.0** bila:

1. Semua acceptance Fase 0–7 tercentang di README (checklist hidup).
2. 3 misi referensi + soak 12 jam nyata terdokumentasi di `logs/report/`.
3. EDGE_CASES: seluruh kelas A–F punya chaos-test hijau.
4. Skill system: ≥1 skill auto-authored aktif dan terbukti dipakai ulang.
5. `main` bersih: ruff/mypy/pytest hijau; CHANGELOG fase terisi; dokumen blueprint di-update sesuai temuan implementasi.

---

## 8. Urutan Prioritas Implementasi

1. `config/swarm_config.yaml` + `core/config_loader.py` (fondasi)
2. `core/key_pool.py` + `core/nim_client.py` (konektivitas NIM)
3. `core/pollinations_client.py` + `core/edge_tts_client.py` (konektivitas Pollinations 2D + TTS lokal)
4. `core/structured_output.py` (kontrak data)
5. `core/dbos_engine.py` + `core/dag_executor.py` (durability)
6. `core/supreme_orchestrator.py` + `core/worker_base.py` + `core/division_critic.py` (hierarki)
7. `core/skill_loader.py` + `core/skill_author.py` (skill system)
8. `core/mcp_client.py` + `mcp/` (MCP)
9. `core/blender_ctl.py` + `core/ffmpeg_ctl.py` (3D modeling + video/audio encode)
10. `core/trimesh_validator.py` (3D pre-validation)
11. `core/sandbox_executor.py` + `core/watchdog.py` + `core/self_healing.py` (resilience)
12. `core/resource_guard.py` + `core/endurance_monitor.py` + `core/vector_memory.py` (endurance)
13. `tests/` (validasi)
14. `core/main_entry.py` (titik masuk akhir, wiring semua komponen)
15. `ui/dashboard.py` (Streamlit UI)
16. `docker-compose.yml` (container)

---

## 9. Catatan Penting Sebelum Coding

1. **Tidak ada hardcode:** Jumlah agen, ID model, dan semua parameter harus berasal dari `swarm_config.yaml`.
2. **Semua teknik gratis:** Tidak ada layanan berbayar; NVIDIA NIM free tier (LLM/VLM/Embed); Pollinations.ai (2D Image FLUX gratis); edge-tts (TTS lokal gratis); Blender MCP + Geometry Nodes (3D gratis); Blender Camera Rig + FFmpeg (video gratis); Docker lokal; Prometheus + Grafana (observability gratis); OpenTelemetry (tracing gratis); NemoGuard (guardrails gratis) |
3. **Verifikasi dokumentasi:** Sebelum menulis kode, pastikan:
   - Base URL NIM adalah `https://nvidia.com/v1` (terverifikasi via `curl` Shell dengan API Key).
   - Base URL Pollinations adalah `https://gen.pollinations.ai/v1` (OpenAI-compatible).
   - `edge-tts` terpasang (`pip3 install edge-tts`).
   - `ffmpeg` dan `blender` tersedia di sistem.
   - Model-model yang belum diverifikasi harus dicek di katalog NIM atau diganti fallback.
4. **`.env` tidak di-commit:** Gunakan `.gitignore` yang ketat dan `.env.example` sebagai contoh (isi: `NIM_KEY_1..5` + `POLLINATIONS_API_KEY`).
6. **Observability & Guardrails:** Pastikan Prometheus + Grafana untuk monitoring, OpenTelemetry untuk distributed tracing, dan NemoGuard untuk guardrails sudah diintegrasikan sebelum Fase 6. Ini krusial untuk stabilitas 12 jam nonstop dan deteksi ancaman keamanan.

---

*Urutan berikutnya: konfirmasi user untuk mulai **Fase 0 + 1** (bootstrap + fondasi). Belum ada kode yang ditulis sampai konfirmasi itu diterima.*
