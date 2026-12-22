# MAIS — Multi-Agent AI System Swarm

Sistem AI Multi-Agent Swarm otonom yang berjalan **lokal di satu laptop**, memproduksi tiga kelas output — **kode**, **riset**, dan **aset game (2D / 3D / video / audio)** — berbasis NVIDIA NIM (LLM/VLM/embedding), Pollinations.ai (2D image FLUX), edge-tts (TTS neural lokal), Blender headless (Geometry Nodes + PBR), dan FFmpeg.

**Status: Fase 0–5 inti TERIMPLEMENTASI dan teruji (444 unit/contract/chaos test hijau, ruff bersih).** Sisa fase (observability eksternal penuh, guardrails NemoGuard, soak 12 jam, MCP penuh) dirinci di [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md).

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
mais plan "buat tower-defense mini dengan 5 menara"
mais plan "tulis util CLI fizzbuzz + test pytest"
mais plan "asset pack low-poly: crate, barrel, tree + voiceover"

# Jalankan misi (worker swarm + critic + sandbox + self-healing otomatis)
mais run latest            # atau mission_id dari output plan
mais run <mission_id>

# Pantau / pulih / laporkan
mais status                # misi, node state, key pool, lane, event terakhir
mais resume                # crash-recovery 6 langkah → lanjut dari checkpoint
mais report                # laporan harian markdown (logs/report/)
mais probe                 # health check endpoint + deteksi model deprecated

# Dashboard (opsional)
streamlit run ui/dashboard.py
# External watchdog (proses terpisah, restart main bila heartbeat stale)
python scripts/watchdog_main.py --heartbeat memory/session/<run_id>/main_heartbeat.json \
    --command "mais run latest" --interval 30
```

## Arsitektur Singkat

```
1 kalimat ide
   └─ Supreme Orchestrator (GoT 3 kandidat → voting critic → DAG acyclic → budget)
        └─ Scheduler lane (control 5 > critic 3 > worker_chat 2 > worker_media 1; aging)
             ├─ Workers: research / coder(+sandbox pytest) / asset_2d / asset_3d
             │            / asset_video / asset_audio — model berbeda per sub-agen (E-API-11)
             ├─ Critics: AuditorWorker (kode/riset) + VisionQaWorker (aset, rubrik 4 sudut)
             │           debate_depth ≤ 2 → arbitrator murah (router model)
             ├─ NIM mesh: 5-key pool LRU + AIMD limiter + circuit breaker + jitter
             ├─ LocalGuard: semaphore 2-3 job berat, reaper zombie, sandbox (network-deny
             │              + static gate + ulimit), reswatch RAM/disk/thermal
             ├─ Memory 3 lapis: episodic+vektor (decay τ=14d) / semantic cache (gate 0.98)
             │            / prosedural → SKILL.md auto-authored (skills/_auto/)
             ├─ Skill system: registry frontmatter kompatibel NVIDIA/skills + matcher embedding
             ├─ Sentinel: degradation ladder L0→L4 + heartbeat checkpoint + steering pause
             └─ DBOS custom: SQLite WAL, transisi legal, crash-recovery idempoten 6 langkah
```

## Struktur Repo

```
config/swarm_config.yaml   # SSOT topologi (satu-satunya tempat tuning)
core/
  ids.py paths.py          # ULID + PathJail (semua file agen lewat sini)
  config_loader.py         # Settings Pydantic penuh dari YAML
  contracts/               # Kontrak data antar-agen (SCHEMAS §7)
  state/                   # db WAL + repos (dag/queue/blackboard/checkpoint/events/recovery)
  nimmesh/                 # engine: keypool LRU + AIMD + breaker + adapter SSE (E-API-01/02)
  structured_output.py     # JSON ketat + repair-pass (E-API-03)
  orchestrator/            # intake → clarify → GoT → validate → emit → dispatch
  swarm/                   # scheduler, worker_base, divisions, sentinel, workers/
  localguard/              # guard, reaper, sandbox, reswatch
  memory/                  # embedder, vectors, episodic, cache
  skills/                  # registry, loader (T0/T1/T2), matcher, author
  pollinations_client.py edge_tts_client.py ffmpeg_ctl.py blender_ctl.py
  trimesh_validator.py session_memory.py self_healing.py
  watchdog.py health_check.py endurance_monitor.py
  observability/           # trace_recorder (distributed_traces), metrics_hourly, report
  main_entry.py            # CLI mais: plan / run / resume / status / report / probe
assets/                    # Pabrik aset: art2d, three_d (fallback trimesh), video, audio
ui/dashboard.py            # Streamlit (monitor + galeri + kirim misi)
mcp/                       # Server MCP minimal JSON-RPC stdio (filesystem + blender)
skills/                    # 7 seed SKILL.md + index.yaml + _auto/ (auto-authoring)
tools/ scripts/            # preflight, probe_endpoints, chaos, watchdog_main, reset
tests/                     # 64 file: unit/ contract/ chaos/ — 444 test, semua offline
```

## Testing

```bash
python -m pytest tests/ -q        # 444 passed (unit + contract + chaos, TANPA jaringan)
ruff check .                      # 0 error
python -m tools.chaos run 429-storm   # skenario chaos manual
```

Seluruh test memakai `httpx.MockTransport` (sesuai ROADMAP §5 "mock httpx transport layer") — tidak ada panggilan API sungguhan; test E2E `tests/unit/test_e2e_mission.py` menjalankan misi fizzbuzz lengkap: plan → DAG → worker menulis kode nyata → **pytest asli di sandbox → exit 0 → critic pass → completed**.

## Deviasi Terdokumentasi dari Blueprint

1. **Base URL NIM** = `https://integrate.api.nvidia.com/v1` (riset Des 2026; blueprint menulis `nvidia.com/v1`) — ganti kapan pun di config; `tools/probe_endpoints.py` memvalidasi.
2. **`deepseek-v4.1-flash`** diganti `minimaxai/minimax-m3.1-flash` — blueprint sendiri mencatat slug itu tidak ada di katalog (ARCHITECTURE §9.4) tapi masih memakainya di agent_model_map.
3. **Path runtime** disatukan ke `workspace/` (menggantikan `work/`+`assets/`+`tmp/` supaya tidak bentrok dengan paket kode `assets/`).
4. **Struktur paket bersarang** (`core/state/`, `core/nimmesh/`, dst.) sesuai spesifikasi per-fase ROADMAP (pohon §2 yang flat sudah kalah oleh spesifikasi fase).
5. **agent_model_map berisi 18 role** (YAML SCHEMAS §8 asli), bukan angka 15/17 di teks naratif blueprint.
6. **`localguard/` pindah ke `core/localguard/`** (mesin inti, dipakai scheduler/sentinel).
7. **Structured output tanpa paket `instructor`** — implementasi sendiri (skema-in-prompt + Pydantic + repair-pass) sesuai prinsip "dependensi minimal" ROADMAP §1; perilaku E-API-03 penuh.
8. **Migrasi 002**: lepas FK `artifacts.task_id → task_queue.id` karena baris antrean bersifat transien (dihapus saat claim).

## Lisensi

Belum ditentukan pemilik repo — lihat catatan di IMPLEMENTATION_STATUS.md.
