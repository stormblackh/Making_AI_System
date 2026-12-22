# CONVENTIONS.md — Standar Koding MAIS (WAJIB untuk semua modul & kontributor/AI lanjutan)

Dokumen ini adalah kontrak koding untuk seluruh repo. Baca dulu sebelum menulis/ubah kode apa pun.

## 1. Prinsip Dasar (ROADMAP §1)

| Prinsip | Penerapan konkret |
|---------|-------------------|
| 1 file = 1 tanggung jawab | Tidak ada `utils.py` campuran; file > 400 baris wajib dipecah |
| Async-first | Satu event loop; blok-sinkron (`sqlite3`, `psutil`, `subprocess`) hanya via `asyncio.to_thread` |
| Pydantic ≥ 2 di batas modul | Semua data lintas modul = objek dari `core.contracts`; tidak ada dict liar |
| Dependensi minimal | Core: `httpx`, `pydantic`, `pyyaml`, `psutil` — sisanya stdlib. Ekstra opsional di `pyproject.toml` |
| Tidak ada hardcode | Jumlah agen, ID model, timeout, threshold — semua dari `config/swarm_config.yaml` |
| Testing menyatu | Tiap modul punya `tests/unit/test_<modul>.py`; chaos di `tests/chaos/` |

## 2. Bahasa & Penamaan

- **Identifier** (fungsi/kelas/variabel): Inggris — `key_pool`, `assert_transition`, `BlackboardKeeper`.
- **Docstring & komentar**: Bahasa Indonesia, konsisten dengan dokumen blueprint.
- **Tipe**: full type hints (Python 3.11+); `X | None`, `list[T]`, `dict[str, T]`.

## 3. Struktur Direktori

```
config/swarm_config.yaml     # SSOT topologi (satu-satunya tempat tuning)
core/
  ids.py                     # ULID + waktu (murni stdlib)
  paths.py                   # PathJail + tulis atomik (WAJIB untuk semua file agent)
  config_loader.py           # Settings Pydantic dari YAML
  contracts/                 # Kontrak data antar-agen (SCHEMAS §7)
  state/                     # db.py (WAL) + repos (blackboard, dag, queue, checkpoint, events)
  nimmesh/                   # engine + keypool + limiter + breaker + adapters (chat/embeddings)
  structured_output.py       # JSON ketat + repair-pass (E-API-03)
  pollinations_client.py     # 2D image FLUX
  edge_tts_client.py         # TTS lokal
  ffmpeg_ctl.py              # encode video/audio
  blender_ctl.py             # Blender headless (Geometry Nodes + PBR)
  trimesh_validator.py       # gate 3D pre-validation
  orchestrator/              # intake → clarify → GoT → validate → emit DAG → dispatch
  swarm/                     # scheduler, worker_base, divisions, workers/
  localguard/                 # guard (semaphore), reaper (zombie), sandbox, reswatch
  memory/                    # embedder, vectors, episodic, cache, decay
  skills/                    # loader, registry, author, matcher
  self_healing.py  watchdog.py  health_check.py  endurance_monitor.py
  session_memory.py          # 4 file markdown sesi (nemo-rl-session-memory)
  observability/             # trace_recorder, metrics, report
  sentinel (core/swarm/sentinel.py)
assets/                      # Pabrik aset: art2d, three_d, video, audio, validators
ui/dashboard.py              # Streamlit (decoupled)
mcp/                         # Server MCP minimal (filesystem, blender)
tools/  scripts/             # Util non-produksi (preflight, probe, chaos, bench)
tests/                       # unit/ contract/ chaos/ (mirror struktur kode)
skills/                      # SKILL.md per kategori + index.yaml + _auto/
workspace/ state/ logs/ memory/session/   # OUTPUT RUNTIME (gitignored)
```

## 4. Aturan Penting Lintas Modul

1. **Semua penulisan file agen** → `core/paths.py` (`resolve_write` + `atomic_write_text`).
   Pelanggaran → exception `PathViolation` + event `path_violation` (severity `security`).
2. **Semua penulisan tabel state** → hanya lewat repos di `core/state/` (single-writer
   discipline); agen mengirim delta, bukan menulis DB langsung.
3. **Semua panggilan LLM** → `core/nimmesh/engine.py` (limiter + breaker + key pool +
   pencatatan `llm_calls`); jangan pakai `httpx` langsung untuk NIM.
4. **Semua output JSON model** → `core/structured_output.py` (skema Pydantic wajib,
   repair-pass, retry korektif; E-API-03).
5. **Transisi state node** → `core.contracts.assert_transition` sebelum UPDATE
   (illegal → `IllegalTransition`).
6. **Idempotensi**: operasi tulis extern unik per `(task_id, attempt)`;
   artifact unik per `(task_id, kind)`.
7. **Event**: setiap kejadian penting → baris `events` (via `core/state/events_repo.py`)
   dengan `kind` bernama (mis. `rate_storm`, `zombie_killed`, `bb_conflict`,
   `path_violation`, `model_deprecated`, `session_recovered`) + severity.
8. **Kode error edge-case**: gunakan ID dari EDGE_CASES_AND_RESILIENCE.md
   (`E-API-01`, `E-SW-04`, dst.) di kolom `retries.reason`.
9. **Subprocess lokal** (blender/ffmpeg/edge-tts): selalu fresh process per job,
   hard timeout, `-nostdin` untuk ffmpeg, `--factory-startup` untuk blender;
   zombi di-sweep `localguard/reaper.py`.
10. **Log**: stdlib `logging`, level dari config; JANGAN PERNAH mencatat nilai API key.

## 5. Testing

- Lokasi: `tests/unit/test_<nama_modul>.py`, mirror struktur kode.
- Fixture umum: `tests/conftest.py` (`tmp_root`, `settings`, `db`, `fake_nim`).
- Jaringan: SELALU `httpx.MockTransport` di test — tidak ada panggilan API sungguhan.
- Runner: `pytest -q` dari root repo; pytest-asyncio mode `auto`.
- Sebelum lapor selesai: pytest untuk modul sendiri HARUS hijau.

## 6. CLI

Titik masuk: `mais` (lihat `pyproject.toml [project.scripts]` → `core.main_entry:main`).
Subcommand: `plan`, `run`, `resume`, `status`, `report`, `probe`.
