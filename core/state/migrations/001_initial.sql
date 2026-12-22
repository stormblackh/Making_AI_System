-- 001_initial.sql — Skema awal MAIS (SCHEMAS_AND_STATE.md §4, dengan koreksi).
-- Koreksi vs blueprint:
--   1. agent_model_map: kolom `switch_count` duplikat dihapus (bug dokumen).
--   2. agent_model_map: tambah UNIQUE(agent_role) — satu role = satu baris aktif.
--   3. Tabel arsip retensi: llm_calls_archive & memory_episodes_archive (SCHEMAS §13).

-- ============ MIGRASI ============
CREATE TABLE IF NOT EXISTS schema_migrations (
    version        INTEGER PRIMARY KEY,
    applied_at     TEXT NOT NULL
);

-- ============ MISSION & DAG ============
CREATE TABLE IF NOT EXISTS missions (
    id               TEXT PRIMARY KEY,              -- ULID
    raw_input        TEXT NOT NULL,
    mission_spec     TEXT NOT NULL,                  -- JSON MissionSpec (Pydantic)
    status           TEXT NOT NULL DEFAULT 'planning',
                    -- planning|running|paused|completed|failed|deferred_next_session
    assumptions      TEXT,
    alternates       TEXT,
    budget_tokens    INTEGER NOT NULL,
    spent_tokens     INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT NOT NULL,
    ended_at         TEXT,
    session_id       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_missions_session ON missions(session_id, status);

CREATE TABLE IF NOT EXISTS dag_nodes (
    id                TEXT PRIMARY KEY,              -- ULID
    mission_id        TEXT NOT NULL REFERENCES missions(id),
    node_type         TEXT NOT NULL,
                    -- research|code|asset_2d|asset_3d|asset_video|asset_audio|qa|integration
    title             TEXT NOT NULL,
    acceptance_criteria TEXT NOT NULL,                -- JSON list kriteria terukur
    state             TEXT NOT NULL DEFAULT 'pending',
                    -- pending|ready|running|blocked|verifying|passed|failed|interrupted|dead_letter|deferred
    attempt           INTEGER NOT NULL DEFAULT 0,
    est_cost          TEXT NOT NULL,                  -- JSON {tokens, rpm, local_min, disk_mb}
    skill_refs        TEXT,                           -- JSON list skill name
    assigned_worker   TEXT,
    model_used        TEXT,
    debate_depth      INTEGER NOT NULL DEFAULT 0,
    stall_since       TEXT,
    result_summary    TEXT,
    version           INTEGER NOT NULL DEFAULT 1,     -- optimistic lock blackboard (E-SW-06)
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
    lane          TEXT NOT NULL,                      -- control|critic|worker_chat|worker_media
    priority      REAL NOT NULL,
    ready_at      TEXT NOT NULL,
    enqueued_at   TEXT NOT NULL,
    runner        TEXT                               -- network|local_blender|local_sandbox|local_embed
);
CREATE INDEX IF NOT EXISTS idx_queue_lane ON task_queue(lane, priority DESC);

-- ============ EKSEKUSI & OBSERVABILITAS ============
CREATE TABLE IF NOT EXISTS llm_calls (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES task_queue(id),
    mission_id    TEXT,
    key_idx       INTEGER NOT NULL,
    model         TEXT NOT NULL,
    family        TEXT NOT NULL,                      -- chat|genai|cosmos|embeddings
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    http_status   INTEGER,
    error_code    TEXT,
    latency_ms    INTEGER,
    attempt       INTEGER DEFAULT 0,
    started_at    TEXT NOT NULL,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_model_time ON llm_calls(model, started_at);
CREATE INDEX IF NOT EXISTS idx_calls_key_time ON llm_calls(key_idx, started_at);

CREATE TABLE IF NOT EXISTS llm_calls_archive (
    id            TEXT PRIMARY KEY,
    task_id       TEXT,
    mission_id    TEXT,
    key_idx       INTEGER NOT NULL,
    model         TEXT NOT NULL,
    family        TEXT NOT NULL,
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    http_status   INTEGER,
    error_code    TEXT,
    latency_ms    INTEGER,
    attempt       INTEGER DEFAULT 0,
    started_at    TEXT NOT NULL,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_arc_model_time ON llm_calls_archive(model, started_at);

CREATE TABLE IF NOT EXISTS artifacts (
    id            TEXT PRIMARY KEY,
    task_id       TEXT REFERENCES task_queue(id),
    mission_id    TEXT,
    kind          TEXT NOT NULL,                      -- glb|png|mp4|wav|code_patch|md_report
    path          TEXT NOT NULL,
    sha256        TEXT NOT NULL,
    bytes_size    INTEGER NOT NULL,
    validation    TEXT,
    created_at    TEXT NOT NULL,
    UNIQUE (task_id, kind)
);

CREATE TABLE IF NOT EXISTS retries (
    id            TEXT PRIMARY KEY,
    task_id       TEXT NOT NULL,
    attempt       INTEGER NOT NULL,
    reason        TEXT NOT NULL,                      -- kode edge-case E-API-01 dst.
    action        TEXT NOT NULL,                      -- backoff|fallback_model|prompt_mutation|repair_pass|dlq|rotate_key|reassign
    detail        TEXT,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,                      -- node|heartbeat|session|final
    mission_id    TEXT,
    node_id       TEXT,
    state_json    TEXT NOT NULL,
    wal_lsn       INTEGER,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id            TEXT PRIMARY KEY,
    ts             TEXT NOT NULL,
    kind           TEXT NOT NULL,
    severity       TEXT NOT NULL DEFAULT 'info',
    payload        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_kind_ts ON events(kind, ts);

-- ============ NIM MESH STATE ============
CREATE TABLE IF NOT EXISTS key_pool_state (
    key_idx       INTEGER PRIMARY KEY,                -- 1..5
    status        TEXT NOT NULL DEFAULT 'active',     -- active|cooldown|suspect|dead
    capacity_rpm  REAL DEFAULT 38,
    last_used_at  TEXT,
    last_429_at   TEXT,
    consecutive_429 INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS model_health (
    model         TEXT PRIMARY KEY,
    breaker       TEXT NOT NULL DEFAULT 'closed',    -- closed|open|half_open
    err_rate_15m  REAL DEFAULT 0,
    p95_latency    INTEGER,
    present_in_manifest INTEGER DEFAULT 1,
    last_probe_at TEXT
);

-- ============ MEMORI ============
CREATE TABLE IF NOT EXISTS memory_episodes (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,                      -- episodic|procedural|negative
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,
    tags          TEXT,
    mission_id    TEXT,
    task_id       TEXT,
    source_refs   TEXT,
    success       INTEGER,
    use_count     INTEGER DEFAULT 0,
    last_used_at  TEXT,
    decay_score   REAL DEFAULT 1.0,
    created_at    TEXT NOT NULL,
    archived      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memory_kind ON memory_episodes(kind, archived);

CREATE TABLE IF NOT EXISTS memory_episodes_archive (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL,
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,
    tags          TEXT,
    mission_id    TEXT,
    task_id       TEXT,
    source_refs   TEXT,
    success       INTEGER,
    use_count     INTEGER DEFAULT 0,
    last_used_at  TEXT,
    decay_score   REAL DEFAULT 1.0,
    created_at    TEXT NOT NULL,
    archived      INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS memory_vectors (
    id            TEXT PRIMARY KEY REFERENCES memory_episodes(id),
    embed_model   TEXT NOT NULL,
    vec           BLOB NOT NULL,
    dim           INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS semantic_cache (
    cache_key     TEXT PRIMARY KEY,                    -- sha256(model|normalized_prompt|params)
    model         TEXT NOT NULL,
    response      TEXT NOT NULL,
    prompt_hash   TEXT NOT NULL,
    hits          INTEGER DEFAULT 0,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);

-- ============ SKILL ============
CREATE TABLE IF NOT EXISTS skills_registry (
    name          TEXT PRIMARY KEY,                    -- kebab-case <=64
    path          TEXT NOT NULL,
    description   TEXT NOT NULL,
    version       TEXT DEFAULT '0.1.0',
    origin        TEXT NOT NULL DEFAULT 'authored',
    status        TEXT NOT NULL DEFAULT 'active',
    embed_model   TEXT,
    usage_count   INTEGER DEFAULT 0,
    success_rate  REAL,
    last_used_at  TEXT,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_usage (
    id            TEXT PRIMARY KEY,
    skill_name    TEXT NOT NULL REFERENCES skills_registry(name),
    task_id       TEXT,
    helpful       INTEGER,
    ts            TEXT NOT NULL
);

-- ============ METRIK ============
CREATE TABLE IF NOT EXISTS metrics_hourly (
    hour          TEXT PRIMARY KEY,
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

-- ============ AGENT MODEL MAP (E-API-11) ============
CREATE TABLE IF NOT EXISTS agent_model_map (
    agent_id        TEXT PRIMARY KEY,
    agent_role      TEXT NOT NULL,
    model_primary   TEXT NOT NULL,
    model_fallback_1 TEXT,
    model_fallback_2 TEXT,
    priority        TEXT NOT NULL,
    last_model_used TEXT,
    last_switch_at  TEXT,
    switch_count    INTEGER DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_amm_role ON agent_model_map(agent_role);

-- ============ OBSERVABILITY & GUARDRAILS ============
CREATE TABLE IF NOT EXISTS observability_metrics (
    id            TEXT PRIMARY KEY,
    metric_name   TEXT NOT NULL,
    metric_value  REAL NOT NULL,
    model_name    TEXT,
    key_idx       INTEGER,
    agent_id      TEXT,
    timestamp     TEXT NOT NULL,
    tags          TEXT
);
CREATE INDEX IF NOT EXISTS idx_observability_time ON observability_metrics(timestamp);
CREATE INDEX IF NOT EXISTS idx_observability_model ON observability_metrics(model_name);

CREATE TABLE IF NOT EXISTS guardrail_events (
    id            TEXT PRIMARY KEY,
    guardrail_type TEXT NOT NULL,
    input_hash    TEXT,
    output_hash   TEXT,
    action_taken  TEXT NOT NULL,
    confidence    REAL,
    agent_id      TEXT,
    mission_id    TEXT,
    timestamp     TEXT NOT NULL,
    details       TEXT
);
CREATE INDEX IF NOT EXISTS idx_guardrail_time ON guardrail_events(timestamp);
CREATE INDEX IF NOT EXISTS idx_guardrail_type ON guardrail_events(guardrail_type);

CREATE TABLE IF NOT EXISTS distributed_traces (
    id            TEXT PRIMARY KEY,
    trace_id      TEXT NOT NULL,
    span_id       TEXT NOT NULL,
    parent_span_id TEXT,
    span_name     TEXT NOT NULL,
    service_name  TEXT NOT NULL,
    start_time    TEXT NOT NULL,
    end_time      TEXT,
    duration_ms    INTEGER,
    status        TEXT NOT NULL,
    error_message TEXT,
    attributes    TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_trace_id ON distributed_traces(trace_id);
CREATE INDEX IF NOT EXISTS idx_traces_span_id ON distributed_traces(span_id);
CREATE INDEX IF NOT EXISTS idx_traces_start_time ON distributed_traces(start_time);
