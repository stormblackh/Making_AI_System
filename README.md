# MAIS — Multi-Agent AI System Swarm

Sistem AI Multi-Agent Swarm otonom yang berjalan **lokal di satu laptop**, memproduksi tiga kelas output — **kode**, **riset**, dan **aset game (2D / 3D / video / audio)** — berbasis NVIDIA NIM (LLM/VLM/embedding), Pollinations.ai (2D image FLUX), edge-tts (TTS neural lokal), Blender headless (Geometry Nodes + PBR), dan FFmpeg.

**Status: Fase 0–6 inti TERIMPLEMENTASI dan teruji — 348 unit/contract/chaos test hijau (100% offline), ruff bersih, 91 file source (~13.700 baris) + 36 file test (~8.150 baris).** Misi kode end-to-end terbukti di CI: plan → DAG → worker menulis kode nyata → **pytest asli di sandbox → exit 0 → auditor pass → completed**. Sisa pekerjaan (validasi API nyata, soak 12-jam, observability eksternal) dirinci di [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).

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

# 4. Validasi endpoint + katalog model (probe mengonfirmasi slug di config)
python -m tools.probe_endpoints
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

# Dashboard (opsional) / watchdog eksternal / util
streamlit run ui/dashboard.py
python scripts/watchdog_main.py --heartbeat memory/session/<run_id>/main_heartbeat.json \
    --command "python -m core.main_entry run latest" --interval 30
python -m tools.chaos zombie               # skenario chaos manual (429_storm|zombie|crash_recovery)
python -m tools.bench --hours 24 --export  # soak ter-simulasi → CSV logs/report/
```

## Arsitektur Singkat

```
1 kalimat ide
   └─ Supreme Orchestrator (intake → clarify ≤2 ronde → GoT 3 kandidat → voting
        critic → DAG acyclic+budget → emit → dispatch)
        └─ Scheduler lane (control 5 > critic 3 > worker_chat 2 > worker_media 1;
             aging + starvation floor 10%/5 menit)
             ├─ Workers: research / coder(+sandbox pytest asli) / asset_2d / asset_3d
             │            / asset_video / asset_audio / librarian / skill_author
             │            — model beda per sub-agen (agent_model_map 18 role, E-API-11)
             ├─ Critics: AuditorWorker (kode/riset) + VisionQaWorker (aset, rubrik
             │           4 sudut, fallback rubrik statistik) — debate depth ≤ 2 →
             │           arbitrator murah (chain router)
             ├─ NIM mesh: 5-key pool LRU + AIMD limiter + circuit breaker + jitter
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
  swarm/                   # scheduler, worker_base, divisions, sentinel, pool, workers/
  localguard/              # guard, reaper, sandbox, reswatch
  memory/                  # embedder, vectors, episodic (decay), cache (gate 0.98)
  skills/                  # registry, loader (T0/T1/T2), matcher, author
  pollinations_client.py edge_tts_client.py ffmpeg_ctl.py blender_ctl.py
  trimesh_validator.py session_memory.py self_healing.py
  watchdog.py health_check.py endurance_monitor.py
  observability/           # trace_recorder (distributed_traces), metrics_hourly, report
  main_entry.py            # CLI mais: plan / run / resume / status / report / probe
assets/                    # Pabrik aset: validators, art2d, three_d (fallback trimesh),
                           # video (slideshow fallback), audio (placeholder fallback)
ui/dashboard.py            # Streamlit (monitor + galeri + kirim misi)
mcp/                       # Server MCP JSON-RPC stdio (filesystem + blender)
skills/                    # 7 seed SKILL.md + index.yaml + _auto/ (auto-authoring)
tools/                     # preflight.sh, probe_endpoints.py, chaos.py, bench.py
scripts/                   # watchdog_main.py, reset_state.py, setup_env.sh
tests/                     # 36 file: unit/ + chaos/ — 348 test, semua offline
```

## Testing

```bash
python -m pytest tests/ -q        # 348 passed (unit + chaos, TANPA jaringan)
ruff check .                      # 0 error
python -m tools.chaos 429-storm   # skenario chaos manual
```

Seluruh test memakai `httpx.MockTransport` (sesuai ROADMAP §5 "mock httpx transport layer") — tidak ada panggilan API sungguhan; test E2E `tests/unit/test_e2e_mission.py` menjalankan misi fizzbuzz lengkap: plan → DAG 2 node → coder worker menulis kode nyata → **pytest asli di sandbox → exit 0 → auditor pass → completed**; artifacts + session timeline + llm_calls + events tercatat; laporan harian tertulis. Chaos suite `tests/chaos/` mengunci E-API-01 (429 storm + AIMD + rate_storm), E-API-02 (stream hang partial-save + breaker skip), E-API-03 (truncation + repair), E-END-04 (crash-recovery idempoten), E-LOC-01 (zombie kill), E-MED-02 (GLB regen ≤ 3), E-SW-04 (cycle runtime).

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
10. **Breaker tidak otomatis mencatat partial-stream** (hanya 5xx/network): pola hang dicatat worker/watchdog via `breaker.record(ok=False)`; chaos E-API-02 mengunci persist + efek skip-nya.
11. **Preflight**: disk < 20 GB / RAM < 8 GB = WARN (tidak fatal) supaya dev di sandbox kecil tetap lolos; promosikan ke fatal di laptop target.
12. **`llm_calls.task_id` tidak pernah diisi worker** (baris antrean transien; FK) — hanya `mission_id`; task_id dipakai untuk idempotensi `retries`/`artifacts`.
13. **`core/swarm/pool.py` 549 baris** (melebihi batas 400 CONVENTIONS) — loop eksekusi utama tidak dapat dipecah file tanpa memecah kepemilikan; kandidat refactor: ekstrak `debate.py`.

## Lisensi

Belum ditentukan pemilik repo — lihat catatan di IMPLEMENTATION_STATUS.md.
