# MAIS — Multi-Agent AI System Swarm

Sistem AI Multi-Agent Swarm otonom yang berjalan **lokal di satu laptop**, memproduksi tiga kelas output — **kode**, **riset**, dan **aset game (2D / 3D / video / audio)** — berbasis NVIDIA NIM (LLM/VLM/embedding), Pollinations.ai (2D image FLUX), edge-tts (TTS neural lokal), Blender headless (Geometry Nodes + PBR), dan FFmpeg.

**Status: Fase 0–6 + inti Fase 8 + lapisan w6–w6.2 (katalog NIM terverifikasi langsung; ensembel test-time-compute: cross-model GoT / multi-judge vote / MoA / reflexion / best-of-N; routing kompleksitas + eskalasi adaptif; konsensus visual & auditor; **w7: Control Center — app desktop Linux native (server UI stdlib + SPA + SSE live + jendela app `--app` + entry menu Linux)**) TERIMPLEMENTASI dan teruji — 545 unit/contract/chaos test hijau (100% offline), ruff + mypy bersih (0 error, 124 file source), CI GitHub Actions aktif (ruff → mypy → pytest).** Misi kode end-to-end terbukti: plan → DAG → worker menulis kode nyata → **pytest asli di sandbox → exit 0 → auditor pass → completed** — kini dengan proteksi penuh jalur produksi (guard input/output, admission backpressure, bulkhead per lane). Sisa pekerjaan (validasi API nyata, soak 12-jam, verifikasi NemoGuard dengan model nyata) dirinci di [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).

---

## Dokumen Blueprint

| Dokumen | Isi |
|---------|-----|
| [ARCHITECTURE.md](ARCHITECTURE.md) | Blueprint arsitektur 16 pilar |
| [SCHEMAS_AND_STATE.md](SCHEMAS_AND_STATE.md) | Skema SQLite, state machine, kontrak Pydantic, spesifikasi config |
| [EDGE_CASES_AND_RESILIENCE.md](EDGE_CASES_AND_RESILIENCE.md) | Matriks kegagalan E-XXX + protokol self-healing |
| [ROADMAP.md](ROADMAP.md) | Rencana implementasi Fase 0–8 + acceptance criteria |
| [RESEARCH_DEEP_DIVE.md](RESEARCH_DEEP_DIVE.md) | Riset teknik Kimi K3.1 Pro / Geometry Nodes / TTS |
| [docs/CONVENTIONS.md](docs/CONVENTIONS.md) | Standar koding WAJIB untuk kontributor / AI lanjutan |
| [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md) | Peta status implementasi per fase + sisa pekerjaan |

## Instalasi

```bash
# 1. Dependensi inti
pip install -r requirements.txt
#    Ekstra opsional: pabrik aset / TTS / dashboard / dev
pip install -e ".[assets,tts,ui]"      # trimesh pillow numpy edge-tts streamlit
pip install -e ".[dev]"                # pytest ruff mypy

# 2. Kunci API — SALIN template, isi, mode 0600 (JANGAN di-commit)
cp config/keys.env.example config/keys.env
chmod 600 config/keys.env
#   NIM_KEY_1..NIM_KEY_5  → https://build.nvidia.com (5 key, free tier ~40 RPM/key/model)
#   POLLINATIONS_API_KEY  → https://enter.pollinations.ai/keys

# 3. Preflight (cek Python>=3.11, ffmpeg, disk, RAM, endpoint, keys)
bash tools/preflight.sh

# 4. Validasi endpoint + katalog model
python -m tools.probe_endpoints            # manifest /models per key
python -m tools.probe_endpoints --live     # w6: 1 panggilan NYATA per model
                                           # (chat 1-token + embed ping) — jawab
                                           # definitif "bisa dipakai atau tidak"
```

> **Semua tuning ada di `config/swarm_config.yaml` (SSOT)** — jumlah agen, ID model + fallback chain, timeout, threshold, ladder. Tidak ada hardcode di `.py`.

## Pemakaian

```bash
# Rencanakan misi: 1 kalimat → DAG (GoT 3 kandidat + voting + validasi acyclic)
python -m core.main_entry plan "buat tower-defense mini dengan 5 menara"
python -m core.main_entry plan "tulis util CLI fizzbuzz + test pytest"

# Jalankan misi (worker swarm + critic + sandbox + self-healing otomatis)
python -m core.main_entry run latest       # atau mission_id dari output plan
python -m core.main_entry resume           # crash-recovery 6 langkah → lanjut
python -m core.main_entry status           # misi, node state, lane, key pool, event
python -m core.main_entry report           # laporan harian markdown (logs/report/)
python -m core.main_entry probe            # health check endpoint + model deprecated

# Control Center — app desktop (w7): server UI lokal + jendela app native
mais ui                                  # buka http://127.0.0.1:8787 sebagai
                                          # jendela app (chromium --app) — UI
                                          # chat sederhana: sidebar recent-chat,
                                          # utas progres live, panel preview
                                          # (gambar / 3D GLB-STL-OBJ / teks /
                                          # arsip zip-tar), lampiran berkas;
                                          # misi baru tetap lewat guardrail +
                                          # backpressure subprocess CLI
python -m scripts.install_desktop_app     # pasang entry "MAIS Control Center"
                                          # ke menu aplikasi Linux (GNOME/KDE)
python -m scripts.seed_demo_ui            # (demo) data contoh untuk UI

# Dashboard lama (opsional) / watchdog eksternal / util
streamlit run ui/dashboard.py
python scripts/watchdog_main.py --heartbeat memory/session/<run_id>/main_heartbeat.json \
    --command "python -m core.main_entry run latest" --interval 30
python -m tools.chaos zombie               # skenario chaos manual (429_storm|zombie|crash_recovery)
python -m tools.bench --hours 24 --export  # soak ter-simulasi → CSV logs/report/
python -m tools.eval --mode single,sc,moa   # w6.1: akurasi single vs
                                            # self-consistency vs MoA (12 soal
                                            # penalaran; laporan logs/report/)
```

## Arsitektur Singkat

```
1 kalimat ide
   └─ Supreme Orchestrator (intake → clarify ≤2 ronde → GoT 3 kandidat
        CROSS-MODEL w6 (orchestrator/coder/worker chains) → voting
        MULTI-JUDGE (3 hakim, mayoritas) → DAG acyclic+budget → emit → dispatch)
        └─ Scheduler lane (control 5 > critic 3 > worker_chat 2 > worker_media 1;
             aging + starvation floor 10%/5 menit)
             ├─ Workers: research / coder(+sandbox pytest asli) / asset_2d / asset_3d
             │            / asset_video / asset_audio / librarian / skill_author
             │            — model beda per sub-agen (agent_model_map 18 role, E-API-11)
             ├─ Critics: AuditorWorker (kode/riset) + VisionQaWorker (aset, rubrik
             │           4 sudut, fallback rubrik statistik) — debate depth ≤ 2 →
             │           arbitrator murah (chain router)
             ├─ NIM mesh: 5-key pool LRU + AIMD limiter + circuit breaker + jitter
  │           + model_params per-model (thinking/reasoning_budget/cap) w6
  ├─ Ensembles w6: best_of_n / self_consistency / MoA / complexity routing
  │           (pustaka core/nimmesh/ensembles.py; gagal-aman ke jalur tunggal)
             ├─ LocalGuard: semaphore 2 job berat, reaper zombie, sandbox (netdeny
             │              sitecustomize + static gate + RLIMIT), reswatch RAM/disk/termal
             ├─ Memory 3 lapis: episodic+vektor (decay τ=14d) / semantic cache
             │           (gate 0.98) / prosedural → SKILL.md auto-authored (skills/_auto/)
             ├─ Skill system: registry frontmatter kompatibel NVIDIA/skills + matcher
             │           embedding (cos ≥ 0.72; usd-blender-tuning ↔ asset_3d = 0.84)
             ├─ Sentinel: degradation ladder L0→L4 + heartbeat + steering pause/resume
             └─ DBOS custom: SQLite WAL, transisi legal (IllegalTransition), checkpoint,
                        crash-recovery idempoten 6 langkah (chaos E-END-04 terkunci)
```

## Struktur Repo

```
config/swarm_config.yaml   # SSOT topologi (satu-satunya tempat tuning)
core/
  ids.py paths.py          # ULID + PathJail (semua file agen lewat sini)
  config_loader.py         # Settings Pydantic penuh dari YAML
  contracts/               # Kontrak data antar-agen (SCHEMAS §7)
  state/                   # db WAL + migrasi 001-002 + repos + recovery 6-langkah
  nimmesh/                 # engine: keypool LRU + AIMD + breaker + adapter SSE (E-API-01/02)
  structured_output.py     # JSON ketat + repair-pass lokal + repair-pass LLM (E-API-03)
  orchestrator/            # intake → clarify → got_decompose → dag_validate →
  │                        # milestone → orchestrator (pipeline 6 tahap)
  swarm/                   # scheduler, worker_base, divisions, sentinel, pool,
  │                        # debate (kritik/arbitrase), maintenance (librarian/
  │                        # skill_author berkala), guards (fasad proteksi lane), workers/
  localguard/              # guard, reaper, sandbox, reswatch (RAM/disk/termal/fd)
  memory/                  # embedder, vectors (stats/bloat/defrag), episodic (decay), cache
  skills/                  # registry, loader (T0/T1/T2), matcher, author
  guardrails/              # E-OBS-01/02: prompt-injection, content-safety, topic,
  │                        # output-guard (retry fallback + ban model), pipeline
  bulkhead.py backpressure.py graceful_degradation.py   # E-OBS-03/04
  pollinations_client.py edge_tts_client.py ffmpeg_ctl.py blender_ctl.py
  trimesh_validator.py session_memory.py self_healing.py
  watchdog.py health_check.py endurance_monitor.py
  observability/           # trace_recorder, metrics_hourly, report + prometheus_client
  │                        # (/metrics), opentelemetry_tracer (OTLP→Jaeger),
  │                        # grafana_dashboard (8 panel JSON)
  main_entry.py            # CLI mais: plan / run / resume / status / report / probe
assets/                    # Pabrik aset: validators, art2d, three_d (fallback trimesh),
                           # video (slideshow fallback), audio (placeholder fallback)
ui/dashboard.py            # Streamlit lama (monitor + galeri + kirim misi)
ui/control_center.py       # w7: server UI stdlib asyncio — REST + SSE + SPA
ui/api_data.py             # baca state DB read-only untuk UI (murni; upload ke jail)
ui/app_window.py           # peluncur jendela app desktop (chromium --app)
ui/static/                 # SPA vanilla: chat UI — index.html + app.css/js
                           # + glb_viewer.js (viewer 3D GLB/STL/OBJ via WebGL)
mcp/                       # Server MCP JSON-RPC stdio (filesystem + blender)
skills/                    # 7 seed SKILL.md + index.yaml + _auto/ (auto-authoring)
deploy/                    # docker-compose prometheus+grafana+jaeger + provisioning
tools/                     # preflight.sh, probe_endpoints.py, chaos.py, bench.py
scripts/                   # watchdog_main.py, reset_state.py, setup_env.sh
tests/                     # 70 file: unit/ + chaos/ — 545 test, semua offline
```

## Testing

```bash
python -m pytest tests/ -q        # 545 passed (unit + chaos, TANPA jaringan)
ruff check .                      # 0 error
python -m mypy core/ tools/ mcp/ ui/ scripts/ assets/   # 0 error
python -m tools.chaos 429-storm   # skenario chaos manual
```

Seluruh test memakai `httpx.MockTransport` (sesuai ROADMAP §5 "mock httpx transport layer") — tidak ada panggilan API sungguhan; test E2E `tests/unit/test_e2e_mission.py` menjalankan misi fizzbuzz lengkap: plan → DAG 2 node → coder worker menulis kode nyata → **pytest asli di sandbox → exit 0 → auditor pass → completed** (kini melewati guard input, admission backpressure, bulkhead lane, dan output guard di jalur produksi); artifacts + session timeline + llm_calls + events tercatat; laporan harian tertulis. Chaos suite `tests/chaos/` (14 file) mengunci E-API-01 (429 storm + AIMD), E-API-02 (stream hang partial-save + breaker otomatis), E-API-03 (truncation + repair), E-END-03 (fd leak → event + pulih), E-END-04 (crash-recovery idempoten), E-LOC-01 (zombie kill), E-LOC-02 (blender crash mid-render → retry fresh-process → fallback trimesh), E-MED-02 (GLB regen ≤ 3), E-MEM-01 (vector bloat → arsip + VACUUM), E-SW-04 (cycle runtime), E-OBS-01 (prompt injection → blokir + rate-limit source), E-OBS-02 (model poisoning → retry fallback + ban), E-OBS-03 (resource exhaustion → shed/reject + VIP lolos), E-OBS-04 (cascading failure → isolasi lane).

## Observability Eksternal (opsional, Fase 8)

```bash
# 1. Nyalakan stack monitoring (prometheus :9090, grafana :3000, jaeger :16686)
cd deploy && docker compose up -d
# 2. Aktifkan flag di config/swarm_config.yaml:
#    observability: { prometheus: { enabled: true }, otel: { enabled: true } }
# 3. Jalankan misi — /metrics tersedia di 127.0.0.1:9101, trace mengalir ke Jaeger
python -m core.main_entry run latest
```
Dashboard Grafana "MAIS" (8 panel: RPM/latency/error per model, queue per lane, RAM/disk/CPU, ladder+breaker, guardrail events, cache hit) ter-provision otomatis. Rincian: [deploy/README.md](deploy/README.md).

## Deviasi Terdokumentasi dari Blueprint

1. **Base URL NIM** = `https://integrate.api.nvidia.com/v1` (riset Des 2026; blueprint menulis `nvidia.com/v1`) — ganti kapan pun di config; `tools/probe_endpoints.py` memvalidasi.
2. **`deepseek-v4.1-flash`** diganti `minimaxai/minimax-m3.1-flash` — blueprint sendiri mencatat slug itu tidak ada di katalog (ARCHITECTURE §9.4).
3. **Path runtime** disatukan ke `workspace/` (menggantikan `work/`+`assets/`+`tmp/` supaya tidak bentrok dengan paket kode `assets/`).
4. **Struktur paket bersarang** (`core/state/`, `core/nimmesh/`, dst.) sesuai spesifikasi per-fase ROADMAP.
5. **`agent_model_map` berisi 18 role** (YAML SCHEMAS §8 asli), bukan angka 15/17 di teks naratif blueprint.
6. **`localguard/` pindah ke `core/localguard/`** (mesin inti, dipakai scheduler/sentinel).
7. **Structured output tanpa paket `instructor`** — implementasi sendiri (skema-in-prompt + Pydantic + repair lokal + repair-pass LLM) sesuai prinsip "dependensi minimal" ROADMAP §1; perilaku E-API-03 penuh.
8. **Migrasi 002**: lepas FK `artifacts.task_id → task_queue.id` karena baris antrean bersifat transien.
9. **Sandbox network-deny**: `python -I` ternyata mengabaikan `PYTHONPATH`, sehingga sitecustomize dimuat via bootstrap `_sbx_run.py` (memuat netdeny + runpy) — netdeny tetap efektif (socket.socket → RuntimeError).
10. **~~Breaker tidak otomatis mencatat partial-stream~~ TERPECAHKAN di W5**: engine kini otomatis `breaker.record(ok=False)` + event saat stream berakhir tanpa penanda selesai; chaos E-API-02 mengunci jalur otomatis ini.
11. **Preflight**: disk < 20 GB / RAM < 8 GB = WARN (tidak fatal) supaya dev di sandbox kecil tetap lolos; promosikan ke fatal di laptop target.
12. **`llm_calls.task_id` tidak pernah diisi worker** (baris antrean transien; FK) — hanya `mission_id`; task_id dipakai untuk idempotensi `retries`/`artifacts`.
13. **~~`core/swarm/pool.py` 549 baris~~ TERPECAHKAN di W5**: kini 378 baris — debate diekstrak ke `core/swarm/debate.py`, pabrik worker/critic ke `core/swarm/divisions.py`, `build_task` ke `core/swarm/worker_base.py`, adapter maintenance ke `core/swarm/maintenance.py`.
15. **Chain embed & slug guard diganti hasil verifikasi katalog w6/w6.2**: `nvidia/embed-qa-4` (404) dan `nvidia/nemotron-3.5-embed-8b` (download-only) diganti `nvidia/llama-3.2-nv-embedqa-1b-v2` → `snowflake/arctic-embed-l` → `local:hashing-embed`; slug nemoguard fiktif diganti `nvidia/llama-3.1-nemoguard-8b-content-safety`. Lihat RESEARCH_DEEP_DIVE §7.1.
14. **Guardrails memakai detektor heuristik offline** (akurasi korpus internal 110 sampel = 100% / FP 0) + **integrasi model NIM opsional** (w5.2, pola NemoGuard JailbreakDetect): `core/guardrails/nemoguard.py` menggabungkan skor model probabilistik-OR dengan skor heuristik di `GuardPipeline.check_input` (SSOT `guardrails.nemoguard`, default OFF; model gagal/offline → heuristik tetap memutuskan, keputusan tidak pernah bergantung pada ketersediaan model). Slug diverifikasi katalog 29 Des 2026: `nvidia/llama-3.1-nemoguard-8b-content-safety` (Free Endpoint deprecated — heuristik tetap primus); validasi panggilan nyata via `python -m tools.probe_endpoints --live`.

## Lisensi

Belum ditentukan pemilik repo — lihat catatan di IMPLEMENTATION_STATUS.md.
