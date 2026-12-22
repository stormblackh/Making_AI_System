# SCHEMAS_AND_STATE.md — Desain Database, State Checkpointing, Kontrak Data, & Arsitektur Memori

**Versi:** 1.0.0 (Draft Perencanaan — Fase 0 Riset & Rekayasa)  
**Status:** Pedoman mutaal untuk implementasi lapisan data dan memori.  
**Bahasa implementasi:** Python 3.11+ (terdeteksi Python 3.15.2 di lingkungan ini)  
**Database utama:** SQLite (mode WAL, single-writer discipline, custom state machine sebagai pengganti DBOS)  
**Endpoint NVIDIA NIM terverifikasi:** `https://nvidia.com/v1` (HTTP 200, diverifikasi via `curl` Shell)  
**Lokasi root proyek:** `/mnt/DATA/sendiri/Real_AI_System`

---

## 1. Ringkasan

Dokumen ini mendefinisikan:

1. Skema database **SQLite** untuk state checkpointing durabel (DBOS / custom state machine).
2. Format file memori sesi manusiawi sesuai `nemo-rl-session-memory`: `session_state.md`, `timeline.md`, `files.md`, `handoff.md`.
3. Kontrak data Pydantic/Instructor untuk komunikasi antar-agen.
4. Struktur `config/swarm_config.yaml` lengkap dengan model rotation per 15 sub-agen.
5. Arsitektur memori vektor & decay.

Semua komunikasi antar-agen harus melalui skema Pydantic yang divalidasi oleh Instructor. Tidak ada parsing JSON mentah.

---

## 2. Layer Persistensi & Kebijakan SQLite

- **Satu DB utama** `state/mais.db` (mode WAL, `journal_size_limit=64MB`, `wal_autocheckpoint=1000`, `PRAGMA wal_checkpoint(TRUNCATE)` rutin oleh Sentinel di quiet-period & wind-down).
- **Single-writer discipline**: hanya modul `blackboard` (Blackboard Keeper) yang menulis tabel state; semua agen mengirim *delta* via inbox asyncio → diserialisasi Keeper secara berurutan. Ini mencegah `database is locked` dan bloat WAL.
- **Semua operasi tulis file markdown** (`session_state.md`, `timeline.md`, `files.md`, `handoff.md`) dilakukan secara **atomik** (tulis ke file temp, lalu `os.replace`).
- **`asyncio.Lock` per file markdown** untuk mencegah race condition saat multiple agen ingin menulis file yang sama secara bersamaan.
- **Tabel gandakan `*_archive`** untuk data ter-decay (query operasional tetap cepat).
- Semua timestamp **UTC** ISO-8601; semua ID **ULID** (sortable, cocok untuk event-sourcing ringan).

---

## 3. ERD (Entity Relationship Diagram)

```mermaid
erDiagram
    MISSIONS ||--o{ DAG_NODES : "memiliki"
    DAG_NODES ||--o{ DAG_EDGES : "src"
    DAG_NODES ||--o{ TASK_QUEUE : "menjadi"
    TASK_QUEUE ||--o{ LLM_CALLS : "memicu"
    TASK_QUEUE ||--o{ ARTIFACTS : "menghasilkan"
    TASK_QUEUE ||--o{ RETRIES : "dicoba-ulang"
    DAG_NODES ||--o{ CHECKPOINTS : "ditransisikan"
    MISSIONS ||--o{ EVENTS : "log"
    MEMORY_EPISODES ||--o{ MEMORY_VECTORS : "diembed"
    SKILLS_REGISTRY ||--o{ SKILL_USAGE : "dipakai"
    LLM_CALLS }o--|| KEY_POOL_STATE : "dengan"
    LLM_CALLS }o--|| MODEL_HEALTH : "pada"
    MISSIONS ||--o{ SEMANTIC_CACHE : "men-generate"
    AGENT_MODEL_MAP }o--|| KEY_POOL_STATE : "menggunakan"
```

---

## 4. DDL Lengkap (Skema SQL)

> Skema final Fase 1; tambahan kolom dilarang diam-diam — harus lewat `schema_migrations` versi.

```sql
-- ============ MIGRASI ============
CREATE TABLE IF NOT EXISTS schema_migrations (
    version        INTEGER PRIMARY KEY,
    applied_at     TEXT NOT NULL
);

-- ============ MISSION & DAG ============
CREATE TABLE IF NOT EXISTS missions (
    id               TEXT PRIMARY KEY,              -- ULID
    raw_input        TEXT NOT NULL,                -- 1 kalimat user, verbatim
    mission_spec     TEXT NOT NULL,                -- JSON MissionSpec (Pydantic)
    status           TEXT NOT NULL DEFAULT 'planning',
                    -- planning|running|paused|completed|failed|deferred_next_session
    assumptions      TEXT,                         -- JSON list asumsi yang diambil
    alternates       TEXT,                         -- JSON: 2 DAG kandidat yang kalah (re-route)
    budget_tokens    INTEGER NOT NULL,
    spent_tokens     INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    session_id       TEXT NOT NULL                  -- ULID sesi 12-jam
);
CREATE INDEX IF NOT EXISTS idx_missions_session ON missions(session_id, status);

CREATE TABLE IF NOT EXISTS dag_nodes (
    id                TEXT PRIMARY KEY,             -- ULID
    mission_id        TEXT NOT NULL REFERENCES missions(id),
    node_type         TEXT NOT NULL,
                    -- research|code|asset_2d|asset_3d|asset_video|asset_audio|qa|integration
    title             TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,              -- JSON: list kriteria terukur
    state             TEXT NOT NULL DEFAULT 'pending',
                    -- pending|ready|running|blocked|verifying|passed|failed|interrupted|dead_letter|deferred
    attempt           INTEGER NOT NULL DEFAULT 0,
    est_cost          TEXT NOT NULL,                -- JSON {tokens, rpm, local_min, disk_mb}
    skill_refs        TEXT,                         -- JSON list skill name yang di-load worker
    assigned_worker   TEXT,                         -- worker_id
    model_used        TEXT,                         -- model yang digunakan untuk node ini
    debate_depth      INTEGER NOT NULL DEFAULT 0,   -- anti reflection-loop (EDGE E-SW-01)
    stall_since       TEXT,                         -- terdeteksi tidak maju
    result_summary    TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nodes_mission ON dag_nodes(mission_id);
CREATE INDEX IF NOT EXISTS idx_nodes_state ON dag_nodes(state);

CREATE TABLE IF NOT EXISTS dag_edges (
    id           TEXT PRIMARY KEY,
    mission_id   TEXT NOT NULL REFERENCES missions(id),
    src_node     TEXT NOT NULL REFERENCES dag_nodes(id),
    dst_node     TEXT NOT NULL REFERENCES dag_nodes(id),
    edge_type    TEXT NOT NULL DEFAULT 'dependency',  -- dependency|rework|escalation
    created_at   TEXT NOT NULL,
    UNIQUE (src_node, dst_node)
);

CREATE TABLE IF NOT EXISTS task_queue (
    id            TEXT PRIMARY KEY,
    node_id       TEXT NOT NULL REFERENCES dag_nodes(id),
    lane          TEXT NOT NULL,                 -- control|critic|worker_chat|worker_media
    priority      REAL NOT NULL,                 -- weighted; aging +0.1/10menit
    ready_at      TEXT NOT NULL,                 -- earliest start (setelah dependensi)
    enqueued_at   TEXT NOT NULL,
    runner        TEXT                            -- network|local_blender|local_sandbox|local_embed
);
CREATE INDEX IF NOT EXISTS idx_queue_lane ON task_queue(lane, priority DESC);

-- ============ EKSEKUSI & OBSERVABILITAS ============
CREATE TABLE IF NOT EXISTS llm_calls (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES task_queue(id),
    mission_id    TEXT,
    key_idx       INTEGER NOT NULL,               -- 1..5 (INDEKS key, bukan nilai secret!)
    model         TEXT NOT NULL,
    family        TEXT NOT NULL,                  -- chat|genai|cosmos|embeddings
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    http_status   INTEGER,
    error_code    TEXT,                           -- 429|timeout|json_invalid|...
    latency_ms    INTEGER,
    attempt       INTEGER DEFAULT 0,
    started_at    TEXT NOT NULL,
    finished_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_model_time ON llm_calls(model, started_at);
CREATE INDEX IF NOT EXISTS idx_calls_key_time ON llm_calls(key_idx, started_at);

CREATE TABLE IF NOT EXISTS artifacts (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES task_queue(id),
    mission_id    TEXT,
    kind          TEXT NOT NULL,                  -- glb|png|mp4|wav|code_patch|md_report
    path          TEXT NOT NULL,                  -- relatif ke workdir, SELALU dalam allowlist
    sha256        TEXT NOT NULL,
    bytes_size    INTEGER NOT NULL,
    validation    TEXT,                           -- JSON hasil validator (magic bytes, mesh stats, rubrik)
    created_at    TEXT NOT NULL,
    UNIQUE (task_id, kind)
);

CREATE TABLE IF NOT EXISTS retries (
    id            TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    attempt       INTEGER NOT NULL,
    reason        TEXT NOT NULL,                  -- kode edge-case (E-API-01 dst.)
    action        TEXT NOT NULL,                  -- backoff|fallback_model|prompt_mutation|repair_pass|dlq
    detail        TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,                  -- node|heartbeat|session|final
    mission_id    TEXT,
    node_id       TEXT,
    state_json    TEXT NOT NULL,                  -- snapshot minimal untuk resume
    wal_lsn       INTEGER,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    ts             TEXT NOT NULL,
    kind           TEXT NOT NULL,                 -- model_deprecated|zombie_killed|rate_storm|bb_conflict|path_violation|...
    severity       TEXT NOT NULL DEFAULT 'info',  -- info|warn|error|security
    payload        TEXT                           -- JSON
);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);

-- ============ NIM MESH STATE ============
CREATE TABLE IF NOT EXISTS key_pool_state (
    key_idx       INTEGER PRIMARY KEY,            -- 1..5
    status        TEXT NOT NULL DEFAULT 'active', -- active|cooldown|suspect|dead
    capacity_rpm REAL DEFAULT 38,
    last_used_at  TEXT,
    last_429_at   TEXT,
    consecutive_429 INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS model_health (
    model         TEXT PRIMARY KEY,
    breaker       TEXT NOT NULL DEFAULT 'closed', -- closed|open|half_open
    err_rate_15m  REAL DEFAULT 0,
    p95_latency   INTEGER,
    present_in_manifest INTEGER DEFAULT 1,        -- terakhir terlihat di /v1/models
    last_probe_at TEXT
);

-- ============ MEMORI ============
CREATE TABLE IF NOT EXISTS memory_episodes (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,                 -- episodic|procedural|negative
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,                  -- ringkas, terstruktur
    tags          TEXT,                           -- JSON list
    mission_id    TEXT,
    task_id       TEXT,
    source_refs   TEXT,                           -- JSON: URL / file / llm_call ids
    success       INTEGER,                        -- 0..100 skor outcome
    use_count     INTEGER DEFAULT 0,
    last_used_at  TEXT,
    decay_score   REAL DEFAULT 1.0,
    created_at    TEXT NOT NULL,
    archived      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory_episodes(kind, archived);

CREATE TABLE IF NOT EXISTS memory_vectors (
    id            TEXT PRIMARY KEY REFERENCES memory_episodes(id),
    embed_model   TEXT NOT NULL,                  -- namespace per model embedding (anti drift)
    vec           BLOB NOT NULL,                 -- float32 packed (sqlite-vec / manual)
    dim           INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    cache_key     TEXT PRIMARY KEY,               -- sha256(model|normalized_prompt|params)
    model         TEXT NOT NULL,
    response      TEXT NOT NULL,
    prompt_hash   TEXT NOT NULL,
    hits          INTEGER DEFAULT 0,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);

-- ============ SKILL ============
CREATE TABLE IF NOT EXISTS skills_registry (
    name          TEXT PRIMARY KEY,               -- kebab-case ≤64
    path          TEXT NOT NULL,                  -- skills/<kategori>/<name>/SKILL.md
    description   TEXT NOT NULL,                  -- ≤1024 char, third-person
    version       TEXT DEFAULT '0.1.0',
    origin        TEXT NOT NULL DEFAULT 'authored', -- nvidia-adapted|authored|auto
    status        TEXT NOT NULL DEFAULT 'active', -- active|quarantine|archived|draft
    embed_model   TEXT,
    usage_count   INTEGER DEFAULT 0,
    success_rate  REAL,                            -- rolling 20 pakai
    last_used_at  TEXT,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_usage (
    id            TEXT PRIMARY KEY,
    skill_name    TEXT NOT NULL REFERENCES skills_registry(name),
    task_id       TEXT,
    helpful       INTEGER,                         -- 0|1 (apakah outcome task bagus saat skill dimuat)
    ts            TEXT NOT NULL
);

-- ============ METRIK ============
CREATE TABLE IF NOT EXISTS metrics_hourly (
    hour          TEXT PRIMARY KEY,               -- '2026-12-21T14:00:00Z'
    rpm_avg       REAL,
    total_calls   INTEGER,
    calls_429     INTEGER,
    tokens_in     INTEGER,
    tokens_out    INTEGER,
    tasks_done    INTEGER,
    tasks_dlq     INTEGER,
    media_generated INTEGER,
    disk_free_mb  INTEGER,
    ram_free_mb   INTEGER
);

-- ============ AGENT MODEL MAP (untuk menghindari rate limit per model) ============
CREATE TABLE IF NOT EXISTS agent_model_map (
    agent_id      TEXT PRIMARY KEY,               -- ULID agen
    agent_role    TEXT NOT NULL,                  -- SUPREME, CRITIC_VL, CRITIC_CODE, WORKER_CODING, dll.
    model_primary TEXT NOT NULL,                  -- model default untuk agent ini
    model_fallback_1 TEXT,                        -- fallback 1 saat 429
    model_fallback_2 TEXT,                        -- fallback 2 saat 429
    priority      TEXT NOT NULL,                  -- VIP|TINGGI|MENENGAH|RENDAH
    last_model_used TEXT,                         -- model terakhir yang digunakan
    last_switch_at  TEXT,                         -- terakhir kali ganti model
    switch_count    INTEGER DEFAULT 0             -- jumlah kali switch model
    switch_count    INTEGER DEFAULT 0             -- jumlah kali switch model
);

-- ============ OBSERVABILITY & GUARDRAILS ============
CREATE TABLE IF NOT EXISTS observability_metrics (
    id            TEXT PRIMARY KEY,
    metric_name   TEXT NOT NULL,                  -- rpm, latency, error_rate, cpu, ram, disk
    metric_value  REAL NOT NULL,
    model_name    TEXT,                           -- model yang terkait (jika berlaku)
    key_idx       INTEGER,                        -- key index (jika terkait ke NIM)
    agent_id      TEXT,                           -- agen yang terkait
    timestamp     TEXT NOT NULL,
    tags          TEXT                            -- JSON tag tambahan
);
CREATE INDEX IF NOT EXISTS idx_observability_time ON observability_metrics(timestamp);
CREATE INDEX IF NOT EXISTS idx_observability_model ON observability_metrics(model_name);

CREATE TABLE IF NOT EXISTS guardrail_events (
    id            TEXT PRIMARY KEY,
    guardrail_type TEXT NOT NULL,                  -- prompt_injection, content_safety, topic_control, model_poisoning
    input_hash    TEXT,                           -- hash input yang terdeteksi
    output_hash   TEXT,                           -- hash output yang terdeteksi (jika ada)
    action_taken  TEXT NOT NULL,                  -- blocked, flagged, allowed, rerouted
    confidence    REAL,                           -- confidence score 0-1
    agent_id      TEXT,
    mission_id    TEXT,
    timestamp     TEXT NOT NULL,
    details       TEXT                            -- JSON detail tambahan
);
CREATE INDEX IF NOT EXISTS idx_guardrail_time ON guardrail_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_guardrail_type ON guardrail_events(guardrail_type);

CREATE TABLE IF NOT EXISTS distributed_traces (
    id            TEXT PRIMARY KEY,
    trace_id      TEXT NOT NULL,
    span_id       TEXT NOT NULL,
    parent_span_id TEXT,                          -- null jika root span
    span_name     TEXT NOT NULL,
    service_name  TEXT NOT NULL,                  -- supreme, critic, worker, nim, mcp, etc.
    start_time    TEXT NOT NULL,
    end_time      TEXT,
    duration_ms   INTEGER,
    status        TEXT NOT NULL,                  -- ok, error, timeout
    error_message TEXT,
    attributes    TEXT                            -- JSON atribut tambahan
);
CREATE INDEX IF NOT EXISTS idx_traces_trace_id ON distributed_traces(trace_id);
CREATE INDEX IF NOT EXISTS idx_traces_span_id ON distributed_traces(span_id);
CREATE INDEX IF NOT EXISTS idx_traces_start_time ON distributed_traces(start_time);

-- ============ AGENT MODEL MAP (untuk menghindari rate limit per model) ============
---

## 5. State Machine DAG Node

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> ready : dependensi passed
    pending --> blocked : dependensi failed / rework edge
    ready --> running : worker meng-klaim
    running --> verifying : hasil + artifact diajukan
    verifying --> passed : critic PASS
    verifying --> failed : critic FAIL
    running --> interrupted : crash/restart terdeteksi
    interrupted --> ready : re-queue (idempotent)
    failed --> ready : attempt < retry_max & mutasi ada
    failed --> dead_letter : attempt habis
    blocked --> ready : dependensi terselesaikan via jalur lain
    ready --> deferred : wind-down sesi
    deferred --> pending : sesi berikutnya resume
    dead_letter --> [*]
    passed --> [*]
```

**Tabel transisi legal (dipaksa di kode, bukan di DB):**

| Dari | Ke | Pemicu | Penjaga |
|------|-----|--------|---------|
| running → verifying | Artifacts tercatat + validator jalan | Hash unik |
| verifying → failed | Verdict FAIL atau validator reject | debate_depth++ |
| failed → ready | attempt<3 DAN ada aksi mutasi (prompt/model/param) | retries row wajib |
| running → interrupted | Heartbeat hilang / crash reconcile | Checkpoint terakhir dipakai |

Transisi lain → exception `IllegalTransition` (bug kode, bukan kondisi jaringan).

---

## 6. Protokol Checkpoint & Crash Recovery

**Jurnal transisi:** setiap perubahan state node = transaksi tunggal: `UPDATE dag_nodes` + `INSERT checkpoints(kind='node')` + `INSERT events`. Granular-commit ini yang menjaga WAL ramping.

**Heartbeat 60 s:** Sentinel menulis `checkpoints(kind='heartbeat')` berisi: set node `running` + pid proses lokal aktif + posisi antrean.

**Crash-Recovery (6 langkah boot):**

1. Buka DB → WAL auto-recover; jika `PRAGMA integrity_check` gagal → pulihkan dari backup harian `state/backups/mais-YYYYMMDD.db`.
2. Baca checkpoint `session` terakhir.
3. `UPDATE dag_nodes SET state='interrupted' WHERE state IN ('running','verifying')` (proses yang jelas sudah mati).
4. Artifact tanpa pasangan hash valid → purge + catat.
5. `interrupted` → hitung ulang `ready` (dependensi tetap dicek) → re-enqueue (idempotent `task_id+attempt`).
6. Sweep zombie proses OS → `session_recovered` event → laporan divergensi di milestone pertama.

**Kriteria keberhasilan (Fase 6 chaos-test):** kill -9 di momen acak (100×) → resume selalu menghasilkan: 0 duplikat artifact, 0 node stuck `running` > 60 s setelah boot, misi menghasilkan output identik-secara-semantik.

---

## 7. Kontrak Data Antar-Agen (Pydantic)

Semua pesan antar-agen adalah objek `Envelope`:

```python
from typing import Literal, Optional, List
from pydantic import BaseModel

class Envelope(BaseModel):
    msg_id: str          # ULID
    ts: str              # ISO UTC
    sender: str          # worker/divisi id
    kind: str            # task_assign|task_result|delta|escalation|verdict|proposal
    body: dict           # ter-typed per kind
    mission_id: str
    trace: list[str] = []     # rantai msg_id untuk auditabilitas

class MissionSpec(BaseModel):
    mission_id: str
    goal_verbatim: str
    deliverables: list['Deliverable']
    assumptions: list[str]
    budget: 'Budget'
    constraints: list[str]

class Deliverable(BaseModel):
    kind: str                    # code|research|asset_2d|asset_3d|asset_video|asset_audio
    acceptance: list[str]

class Budget(BaseModel):
    tokens: int
    wall_clock_s: int
    disk_mb: int

class TaskAssign(BaseModel):
    node_id: str
    node_type: Literal["research","code","asset_2d","asset_3d","asset_video","asset_audio","qa","integration"]
    title: str
    acceptance_criteria: list[str]
    context_pack: 'ContextPack'
    skill_refs: list[str] = []
    runner: Literal["network","local_blender","local_sandbox","local_embed"]
    attempt: int
    deadline_at: str | None = None

class ContextPack(BaseModel):           # anti context-overflow (E-SW-02)
    mission_summary: str               # ≤ 600 token
    node_brief: str                    # ≤ 400 token
    file_refs: list['FileRef'] = []
    memory_hits: list[str] = []
    prior_verdicts: list[str] = []

class FileRef(BaseModel):
    path: str
    description: str

class TaskResult(BaseModel):
    node_id: str
    attempt: int
    ok: bool
    output: str | None
    artifacts: list['ArtifactRef'] = []
    claims: list['Claim'] | None
    metrics: 'CallMetrics'
    self_report_quality: int            # 0-100

class ArtifactRef(BaseModel):
    kind: str                           # glb|png|mp4|wav|code_patch|md_report
    path: str                           # relatif, dalam PathJail allowlist
    sha256: str
    bytes_size: int
    validation: dict | None = None

class Claim(BaseModel):
    text: str
    url: str | None = None
    verified: bool = False

class CallMetrics(BaseModel):
    prompt_tokens: int
    output_tokens: int
    latency_ms: int
    retries: int

class BlackboardDelta(BaseModel):
    node_id: str
    version: int                        # optimistic locking
    fields: dict                        # hanya field yang berubah
    tombstones: list[str] | None = None

class Verdict(BaseModel):
    node_id: str
    decision: Literal["pass","fail","needs_rework","escalate"]
    rubric: dict[str, int]
    critique: str                       # ≤ 200 token, actionable
    debate_depth: int

class SkillProposal(BaseModel):         # auto-authoring
    trigger: Literal["bug_solved","prompt_pattern","procedure_repeat"]
    evidence: list[dict]                # llm_call ids / verdict ids
    draft_name: str                     # kebab-case
    draft_body_md: str
    references_needed: list[str] | None = None
```

**Aturan kontrak:** Worker dilarang mengirim apa pun di luar envelope; Keeper menolak & mem-balik `NACK` dengan alasan validasi.

---

## 8. `config/swarm_config.yaml` — Spesifikasi Penuh

```yaml
# config/swarm_config.yaml — SATU-SATUNYA tempat tuning topologi.
# Tidak ada hardcode jumlah agen, model, atau parameter di kode .py.
meta:
  name: mais
  version: 1
  timezone: "Asia/Jakarta"
  session:
    mode: daily_window
    window_hours: 12                # 12-hour endurance
    start_local: "08:00"
    hard_max_hours: 14              # absolute safety guard

nim:
  base_urls:
    chat: "https://nvidia.com/v1"          # LLM / VLM / Embedding (terverifikasi via curl)
    embeddings: "https://nvidia.com/v1"   # Embedding (terverifikasi via curl)
  pollinations:
    base_url: "https://gen.pollinations.ai/v1"   # 2D Image (FLUX) — OpenAI-compatible, gratis tier
    image_endpoint: "/v1/images/generations"
    auth_env: "POLLINATIONS_API_KEY"
  lokal:
    tts: "edge-tts"                                       # Microsoft Edge Neural TTS (100% lokal, gratis)
    video_encode: "ffmpeg"                                # 1080p/60fps MP4
    blender_mcp: "blender --background --python mcp/blender_mcp_server.py"  # Geometry Nodes + PBR
  keys_file: "config/keys.env"      # 0600, gitignored, format: NIM_KEY_1..5 + POLLINATIONS_API_KEY
  probe:
    models_endpoint: "/v1/models"
    interval_min: 10
    on_model_missing: "fallback_then_event"
  limits:
    assumed_rpm_per_key_model: 38   # margin < 40
    aimd:
      increase: 0.5
      decrease_factor: 0.5
      floor_rpm: 6
    burst_max_close: 2             # ≤2 req <1s per key
    gap_jitter: [0.85, 1.3]
  timeouts:
    chat_connect_s: 10
    chat_read_s: 120
    stream_idle_s: 90
    stream_max_s: 300
    embeddings_total_s: 60
    pollinations_image_s: 120
    blender_render_s: 1800
    ffmpeg_encode_s: 1200
  media_response_max_mb: 100

models:                              # registry hasil probe Fase 1
  orchestrator:  ["nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia/nemotron-3-ultra-550b-a55b"]
  worker:        ["nvidia/nemotron-3.5-lightning-30b-a3b", "moonshotai/kimi-k3.1-pro"]
  coder:         ["moonshotai/kimi-k3.1-pro", "nvidia/nemotron-3.5-lightning-30b-a3b"]
  critic_code:   ["qwen/qwen4-35b-a3b", "nvidia/nemotron-3.5-lightning-30b-a3b"]
  vision:        ["nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", "nvidia/nemotron-3.5-super-vl-120b-a12b", "qwen/qwen4-35b-a3b"]
  router:        ["nvidia/nemotron-3.5-decision-8b", "perplexity-ai/perplexity-decider-v1.3"]
  summarizer:    ["nvidia/nemotron-3.5-lightning-30b-a3b"]
  embed:         ["nvidia/embed-qa-4", "local:e5-small"]
  asset_2d:      ["pollinations:black-forest-labs/flux.1-schnell", "pollinations:black-forest-labs/flux.1-dev"]
  asset_3d:      ["local:blender_mcp_geometry_nodes", "local:primitive_mesh"]
  asset_video:   ["local:blender_camera_rig_ffmpeg", "local:ffmpeg_slideshow"]
  asset_audio:   ["local:edge-tts", "local:ffmpeg_normalize"]
  pollinations_params:
    flux_schnell: { steps: 4, width: 1024, height: 1024, model: "black-forest-labs/flux.1-schnell" }
    flux_dev: { steps: 30, width: 1024, height: 1024, model: "black-forest-labs/flux.1-dev" }
  blender:
    geometry_nodes: true
    shader_nodes_pbr: true
    render_angles: [45, 135, 225, 315]
    render_elevation: 20
    render_resolution: [1024, 1024]
    video_resolution: [1920, 1080]
    video_fps: 60
    video_format: "mp4"
    video_codec: "h264"
  edge_tts:
    voice_id: "en-US-AriaNeural"          # default English
    voice_id_id: "id-ID-ArdiNeural"       # default Indonesian
    rate: "+0%"
    volume: "+0%"

agent_model_map:                         # Mapping model per sub-agen untuk menghindari rate limit per model
  supreme_orchestrator:
    primary: "nvidia/nemotron-3.5-super-vl-120b-a12b"
    fallback: ["nvidia/nemotron-3-ultra-550b-a55b"]
    priority: "VIP"
  blackboard_keeper:
    primary: "nvidia/nemotron-3.5-lightning-30b-a3b"
    fallback: ["moonshotai/kimi-k3.1-pro"]
    priority: "VIP"
  sentinel:
    primary: "nvidia/nemotron-3.5-decision-8b"
    fallback: ["perplexity-ai/perplexity-decider-v1.3"]
    priority: "VIP"
  head_research:
    primary: "nvidia/nemotron-3.5-super-vl-120b-a12b"
    fallback: ["qwen/qwen4-35b-a3b"]
    priority: "TINGGI"
  head_engineering:
    primary: "moonshotai/kimi-k3.1-pro"
    fallback: ["deepseek-ai/deepseek-v4.1-flash"]
    priority: "TINGGI"
  head_game_assets:
    primary: "nvidia/nemotron-3.5-super-vl-120b-a12b"
    fallback: ["qwen/qwen4-35b-a3b"]
    priority: "TINGGI"
  head_qa_sre:
    primary: "qwen/qwen4-35b-a3b"
    fallback: ["nvidia/nemotron-3.5-lightning-30b-a3b"]
    priority: "TINGGI"
  worker_research_1:
    primary: "nvidia/nemotron-3.5-super-vl-120b-a12b"
    fallback: ["qwen/qwen4-35b-a3b"]
    priority: "MENENGAH"
  worker_research_2:
    primary: "qwen/qwen4-35b-a3b"
    fallback: ["nvidia/nemotron-3.5-lightning-30b-a3b"]
    priority: "MENENGAH"
  worker_coder_1:
    primary: "moonshotai/kimi-k3.1-pro"
    fallback: ["deepseek-ai/deepseek-v4.1-flash"]
    priority: "MENENGAH"
  worker_coder_2:
    primary: "deepseek-ai/deepseek-v4.1-flash"
    fallback: ["nvidia/nemotron-3.5-lightning-30b-a3b"]
    priority: "MENENGAH"
  worker_asset_2d:
    primary: "pollinations:black-forest-labs/flux.1-schnell"
    fallback: ["pollinations:black-forest-labs/flux.1-dev"]
    priority: "MENENGAH"
  worker_asset_3d:
    primary: "local:blender_mcp_geometry_nodes"
    fallback: ["local:primitive_mesh"]
    priority: "MENENGAH"
  worker_asset_video:
    primary: "local:blender_camera_rig_ffmpeg"
    fallback: ["local:ffmpeg_slideshow"]
    priority: "MENENGAH"
  worker_asset_audio:
    primary: "local:edge-tts"
    fallback: ["local:ffmpeg_normalize"]
    priority: "MENENGAH"
  worker_vision_qa:
    primary: "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"
    fallback: ["nvidia/nemotron-3.5-super-vl-120b-a12b", "qwen/qwen4-35b-a3b"]
    priority: "MENENGAH"
  worker_librarian:
    primary: "nvidia/nemotron-3.5-lightning-30b-a3b"
    fallback: ["nvidia/embed-qa-4"]
    priority: "RENDAH"
  worker_skill_author:
    primary: "moonshotai/kimi-k3.1-pro"
    fallback: ["nvidia/nemotron-3.5-lightning-30b-a3b"]
    priority: "RENDAH"

model_rotation:                         # Mekanisme rotasi model untuk menghindari 429
  enabled: true
  strategy: "fallback_chain"            # primary -> fallback 1 -> fallback 2 -> dead_letter
  cooldown_seconds: 900                 # 15 menit cooldown untuk model yang kena 429
  max_fallback_attempts: 3              # Maksimal 3 kali fallback sebelum dead_letter
  key_rotation_strategy: "lru"          # LRU rotation untuk 5 API key per model
  key_pool_size: 5                      # Jumlah API Key NVIDIA NIM
  rpm_per_key_per_model: 40             # ~40 RPM per model per key
  adaptive_backoff: true                # AIMD adaptive backoff
  random_jitter: [0.5, 2.0]             # Jitter 0.5–2 detik antara panggilan

swarm:                               # 13–21 agen default 17; Sentinel men-tune
  tiers:
    command: [orchestrator, blackboard_keeper, sentinel]
    divisions: [research, engineering, game_assets, qa_sre]
    critics: [code_auditor, visual_inspector]
    workers:
      research: { min: 2, max: 4 }
      coder:    { min: 2, max: 4 }
      asset_2d: { min: 1, max: 2 }
      asset_3d: { min: 1, max: 2 }
      asset_video: { min: 1, max: 1 }
      asset_audio: { min: 1, max: 1 }
      vision_qa: { min: 1, max: 1 }
      librarian: { min: 1, max: 1 }
      skill_author: { min: 1, max: 1 }
  scaling:
    scale_up_queue_depth: 8
    idle_retire_minutes: 25
    eval_interval_min: 5
  escalation:
    conflict_between_divisions: true
    budget_pct: 90
    consecutive_failures: 3
    irreversible_action: "require_user"
  debate:
    max_depth: 2                     # E-SW-01
    arbitr_model: "router"

queues:
  lanes: { control: 5, critic: 3, worker_chat: 2, worker_media: 1 }
  starvation_floor_pct: 10           # tiap lane ≥10% per 5 menit
  aging_per_10min: 0.1

local_resources:                     # Resource Guard (ARCH §6.8)
  heavy_semaphore: 2                 # 2–3
  jobs: [blender, sandbox_exec, ffmpeg, local_embed, local_tts]
  hard_timeouts: { blender_s: 1800, sandbox_s: 600, ffmpeg_s: 1200 }
  reaper_interval_s: 60
  zombie_cpu_idle_min: 5
  ram_floor_mb: 1500
  ram_critical_mb: 800
  disk_high_pct: 85
  disk_critical_pct: 93
  disk_media_quota_mb: 20000
  thermal_throttle_c: 85

memory:
  vector:
    backend: "sqlite-vec"            # fallback: faiss / brute-force numpy
    embed_model_namespace: true      # anti drift (E-MEM-04)
  decay:
    formula: "0.4*recency + 0.3*frequency + 0.3*success"
    tau_days: 14
    archive_below: 0.15
  working_context:
    compress_at_pct_window: 80
    rollup_max_bullets: 10
  semantic_cache:
    similarity_gate: 0.98
    ttl_hours: 24
    audit_sample_pct: 5

skills:
  root: "skills/"
  auto_dir: "skills/_auto/"
  inject_max_per_task: 2
  match_cosine_min: 0.72
  dedup_cosine: 0.90
  authoring:
    trigger_success_bug: 2
    trigger_success_prompt: 3
    quality_gate: true
    regress_test_mission: "smoke_skill_<name>"
    quarantine_usage_below: 0.4
  adopt_nvidia_pattern: true         # frontmatter kompatibel repo NVIDIA/skills

verification:
  sandbox: { network: deny, env_minimal: true, max_procs: 1, max_cpu_s: 120 }
  asset_3d:
    render: { angles: [45, 135, 225, 315], elevation: 20, px: 512, samples: 32 }
    vision_rubric: { silhouette: 3, artifacts: 3, readability: 3, texture: 3 }
    pass_threshold: 8                 # dari 12
    regen_max: 3
  media_validation:
    png_min_bytes: 2048
    audio_rms_floor_db: -60
    video_min_duration_s: 1

endurance:
  checkpoint:
    heartbeat_s: 60
    node_transition: true
    session_final: true
  backup: { on_winddown: true, dir: "state/backups/", keep_days: 7 }
  wal_checkpoint_truncate: "quiet"
  degrade_ladder: [reduce_parallelism, freeze_media, skeleton, safe_stop]

logging:
  dir: "logs/"
  rotate_mb: 50
  keep_files: 5
  level: "INFO"
  events_also_to_db: true

paths:
  work: "work/"
  assets: "assets/"
  tmp: "tmp/"
  state_db: "state/mais.db"
  memory_db: "state/memory.db"
  contracts: "contracts/"
```

**Aturan mutasi config:** File = SSOT; runtime *tidak boleh* menulis ke YAML. Tune runtime Sentinel (paralelisme, limiter) hidup di DB (`key_pool_state`, dsb.) dan **direset** saat restart dari YAML — kebijakan yang hanya berlaku sesi. Perubahan permanen = edit YAML + git commit.

---

## 9. Memori Vektor & Decay

### 9.1 Penyimpanan

- **Penyimpanan:** `memory_vectors` (BLOB float32 + dim) via `sqlite-vec` bila tersedia; fallback brute-force numpy (dataset ribuan vektor masih <50 ms — cukup untuk skala ini; FAISS hanya bila p99 >250 ms).
- **Embedding pipeline:** Konten (`title + content` dikonkatenasi) → `nvidia/embed-qa-4` `input_type="passage"`; query user/task → `input_type="query"`; batch ≤32. Fallback `local:e5-small` di bawah Resource Guard; namespace per embed_model (E-MEM-04).
- **Retrieval saat planning & eksekusi:** top-k=3, cosine ≥0.60; hasil disuntik sebagai `memory_hits` (id saja — worker fetch isi) di `ContextPack` (anti bloat konteks).

### 9.2 Decay Job (Jam Quiet / Wind-down)

```
decay = 0.4·exp(-Δt/14d) + 0.3·min(1, uses/10) + 0.3·success/100
skor < 0.15 → archived=1 (baris tetap, keluar dari index vektor)
VACUUM + REINDEX bulanan (E-MEM-01)
```

### 9.3 Prosedural → SKILL.md

Episode `kind=procedural` dengan success ≥80 & use_count ≥3 menjadi kandidat SkillProposal (auto-authoring) — jadi pengetahuan berpindah dari DB (mudah hilang) ke file git (permanen, human-reviewable). Ini inti *self-evolution permanen*.

---

## 10. Semantic Cache

- **Key:** `sha256(model ‖ normalize(prompt) ‖ json(stable_params))` — normalisasi: trim, collapse whitespace, lowercase untuk perbandingan tapi simpan casing aslinya di response wrapper.
- **Gate kemiripan 0.98** (embedding query vs cached prompt) — *bukan* fuzzy matching lebar, mencegah E-MEM-02 (jawaban mirip untuk maksud beda).
- **TTL 24 jam**; invalidasi massal bila: `model_deprecated` event, `contract_drift` pada family, atau upgrade `meta.version`.
- **Audit sampling 5%:** Cache hit dibandingkan fresh call 1/20 → drift terdeteksi → flush key terkait.
- **Sasaran hit-rate:** ≥25% pada sesi riset berulang (metrik Fase 5).

---

## 11. Skema `SKILL.md` & Registry Skill

Format **identik frontmatter dengan repo resmi `github.com/NVIDIA/skills`** (riset menangkap 2 contoh nyata: `nemo-rl-session-memory`, `nemotron-retrieval-recipes`):

```markdown
---
name: usd-blender-tuning            # kebab-case, ≤64 char
version: "0.1.0"
license: Apache-2.0                 # jika adaptasi NVIDIA; MIT untuk orisinal MAIS
when_to_use: Optimasi aset 3D dan render validasi .glb via Blender headless...
tools: [Read, Bash, Grep]
description: >
  Men-tune parameter render 4-sudut, memvalidasi .glb, mengoptimasi
  geometri/tekstur untuk game-ready assets. Gunakan saat task asset_3d
  memerlukan verifikasi visual atau optimasi ukuran file.
---

# USD/Blender Tuning

## Kapan dipakai
...
## Langkah
...
## Referensi
- references/render-recipes.md   ← dibaca hanya jika perlu (progressive disclosure T2)
```

**Kolom tambahan khusus MAIS (tidak melanggar kompatibilitas — vendor-namespace):**

```yaml
x-mais:
  category: 3d
  applies_to_nodes: [asset_3d, qa]
  trigger_patterns: ["glb", "blender", "render", "low-poly"]
  min_success_rate: 0.6
```

**Aturan registry:**

| Field | Validasi |
|-------|----------|
| `name` | Regex `^[a-z0-9-]{1,64}$`; unik di repo & DB |
| `description` | 1–1024 char; third-person; menyebut *when to use* |
| `version` | Semver string; bump saat isi berubah |
| `status` registry | `draft` → `active` setelah regress-test; `quarantine` bila success <40% @20 pakai; `archived` bila 30 hari tak dipakai & decay rendah |
| Body | ≤500 baris; >itu pecah ke `references/` |

**Sinkronisasi:** Boot = scan `skills/**/SKILL.md` → parse frontmatter → upsert `skills_registry` (path, mtime, sha256) + embedding `description` → index vektor. Perubahan file (git pull / auto-authoring) terdeteksi via mtime+hash → reindex. *Loader runtime tidak pernah mempercayai cache lebih dari hash file.*

---

## 12. Format File Memori Sesi (`nemo-rl-session-memory`)

Empat file markdown ini disimpan di `memory/session/<run_id>/`.

### 12.1 `session_state.md`

```markdown
# Session State — <run_id>

## Meta
- Run ID: <run_id>
- Mulai: <ISO 8601>
- Terakhir Update: <ISO 8601>
- Status: ACTIVE / PAUSED / COMPLETED / FAILED / RECOVERED
- Konfigurasi Hash: <hash swarm_config.yaml>
- Sesi 12-jam: <start> → <end>

## State Utama
- DAG ID: <dag_id>
- Jumlah Tugas Total: <n>
- Tugas Selesai: <n>
- Tugas Gagal: <n>
- Tugas Tunda: <n>
- Token Terpakai: <n> / <budget>

## Agen Aktif
| Agent ID | Peran | Model | Status | Tugas Selesai | Tugas Gagal |
|----------|-------|-------|--------|---------------|-------------|
| ... | ... | ... | ... | ... | ... |

## API Key Pool
| Key IDX | Status | Capacity RPM | RPM Digunakan | Terakhir Digunakan |
|---------|--------|--------------|---------------|-------------------|
| 1 | active | 38 | ... | ... |
| ... | ... | ... | ... | ... |

## Checkpoint Terakhir (DBOS)
- Transaksi Terakhir COMMITTED: <tx_id>
- Timestamp: <ISO 8601>
- Node Tertunda: <node_id> (jika ada)
```

### 12.2 `timeline.md`

```markdown
# Timeline — <run_id>

| Waktu (ISO 8601) | Peristiwa | Detail | Sumber |
|------------------|-----------|--------|--------|
| ... | RUN_STARTED | Input pengguna diterima | Supreme Orchestrator |
| ... | DAG_CREATED | DAG dengan N node dibuat | Supreme Orchestrator |
| ... | NODE_COMMITTED | Node <node_id> selesai | <agent_id> |
| ... | ERROR_DETECTED | JSON validation gagal | Instructor |
| ... | SELF_HEALED | Auto-retry berhasil | Worker <agent_id> |
| ... | SYSTEM_RESTART | Pemulihan dari checkpoint | DBOS |
| ... | RUN_COMPLETED | Semua tugas selesai | Supreme Orchestrator |
```

### 12.3 `files.md`

```markdown
# Files Index — <run_id>

| Path File | Tipe | Ukuran (bytes) | Dibuat pada | Diubah pada | Status | Catatan |
|-----------|------|----------------|-------------|-------------|--------|---------|
| assets/images/flux_output_001.png | image | ... | ... | ... | VALID | Hasil FLUX alternatif |
| assets/models/character.glb | mesh | ... | ... | ... | VALID | Lolos Trimesh |
| logs/session.log | log | ... | ... | ... | ACTIVE | |
```

> Semua operasi file harus melalui Filesystem MCP dan dicatat di `files.md`. Tidak ada operasi file di luar MCP yang tidak tercatat.

### 12.4 `handoff.md`

```markdown
# Handoff — <run_id>

## Ringkasan Eksekutif
<1-2 paragraf tentang apa yang sudah dicapai dan apa yang tersisa>

## Tugas Selesai
- <node_id>: <deskripsi singkat>
- ...

## Tugas Tunda / Gagal
- <node_id>: <deskripsi> — alasan: <alasan>
- ...

## Konteks Penting
- Model yang sedang digunakan: <model>
- API Key aktif: <key_idx>
- Path aset utama: <daftar path>
- Catatan teknis: <catatan>

## Langkah Berikutnya
1. <langkah 1>
2. <langkah 2>
```

---

## 13. Metrik & Retensi

- **`metrics_hourly`** digenerate Sentinel tiap jam penuh dari `llm_calls`/`task_queue`/psutil.
- **Retensi:** `llm_calls` 30 hari → di-agregat lalu baris mentah dipindah `llm_calls_archive` (di-purge 90 hari); `events` severity=security **tidak pernah** di-purge otomatis; checkpoint `node` 7 hari.
- **Laporan harian** (markdown di `logs/report/`): RPM efektif, hit-rate cache, node DLQ top, zombie killed, token spend, skill usage.
- **Audit chain:** `trace` di Envelope + `events` = jejak lengkap untuk rekayasa balik kegagalan (dan bahan chaos-test baru).

---

## 14. Catatan Verifikasi

Sebelum coding:

1. Verifikasi custom SQLite state machine (DBOS custom) kompatibel dengan Python 3.11 (sudah dirancang di DDL di atas, tidak perlu dbos-transact-py).
2. Verifikasi format payload dan respons model NIM yang tercantum di `swarm_config.yaml` terhadap katalog resmi (build.nvidia.com) — terverifikasi via `curl` dengan API Key pada 21 Desember 2026.
3. Verifikasi `https://gen.pollinations.ai/v1` tersedia dan OpenAI-compatible untuk FLUX image generation.
4. Verifikasi `edge-tts` terpasang (`pip3 install edge-tts`, versi 7.4.2 tersedia).
5. Verifikasi `ffmpeg` tersedia di sistem untuk video/audio encode.
6. Verifikasi `blender` tersedia di sistem untuk Blender MCP + Geometry Nodes.
7. Tentukan ukuran vektor embedding yang sesuai dengan model `nvidia/embed-qa-4` atau fallback `local:e5-small`.
8. Verifikasi model-model di `swarm_config.yaml` melalui endpoint `/v1/models` pada Fase 1 (probe suite).
9. Verifikasi `agent_model_map` di `swarm_config.yaml` memiliki 15 entri agen dengan model yang berbeda-beda untuk menghindari rate limit 429.

---

*Bagian dari 4 blueprint MAIS: `ARCHITECTURE.md`, `EDGE_CASES_AND_RESILIENCE.md`, `SCHEMAS_AND_STATE.md`, `ROADMAP.md`. Tidak ada kode `.py` yang ditulis pada tahap ini. Selanjutnya: `ROADMAP.md`.*
