"""config_loader — muat & validasi swarm_config.yaml (SSOT topologi).

Seluruh modul lain membaca pengaturan dari sini; TIDAK ADA hardcode
jumlah agen / ID model / parameter di file .py (ROADMAP §9).
Runtime tidak pernah menulis YAML; tuning sesi hidup di DB lalu reset saat restart.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator

from core.contracts.common import AgentPriority
from core.paths import project_root


class ConfigError(Exception):
    """Kesalahan konfigurasi (file hilang / skema tidak cocok)."""


# ---------------------------------------------------------------------------
# Sub-model Pydantic yang MIRROR struktur swarm_config.yaml 1:1
# ---------------------------------------------------------------------------


class SessionCfg(BaseModel):
    mode: str = "daily_window"
    window_hours: int = 12
    start_local: str = "08:00"
    hard_max_hours: int = 14


class MetaCfg(BaseModel):
    name: str = "mais"
    version: int = 1
    timezone: str = "Asia/Jakarta"
    session: SessionCfg = Field(default_factory=SessionCfg)


class PollinationsCfg(BaseModel):
    base_url: str
    image_endpoint: str = "/images/generations"
    auth_env: str = "POLLINATIONS_API_KEY"


class LokalCfg(BaseModel):
    tts: str = "edge-tts"
    video_encode: str = "ffmpeg"
    blender_mcp: str = "blender --background --factory-startup --python"


class ProbeCfg(BaseModel):
    models_endpoint: str = "/models"
    interval_min: int = 10
    on_model_missing: str = "fallback_then_event"


class AimdCfg(BaseModel):
    increase: float = 0.5
    decrease_factor: float = 0.5
    floor_rpm: int = 6


class LimitsCfg(BaseModel):
    assumed_rpm_per_key_model: int = 38
    aimd: AimdCfg = Field(default_factory=AimdCfg)
    burst_max_close: int = 2
    gap_jitter: tuple[float, float] = (0.85, 1.3)
    worker_prompt_max_tokens: int = 16000
    structured_repair_attempts: int = 3  # E-API-03: maks ronde repair-pass JSON


class TimeoutsCfg(BaseModel):
    chat_connect_s: int = 10
    chat_read_s: int = 120
    stream_idle_s: int = 90
    stream_max_s: int = 300
    embeddings_total_s: int = 60
    pollinations_image_s: int = 120
    tts_s: int = 120  # edge-tts: hard timeout per job sintesis
    blender_render_s: int = 1800
    ffmpeg_encode_s: int = 1200


class BaseUrlsCfg(BaseModel):
    chat: str
    embeddings: str


class NimCfg(BaseModel):
    base_urls: BaseUrlsCfg
    pollinations: PollinationsCfg
    lokal: LokalCfg = Field(default_factory=LokalCfg)
    keys_file: str = "config/keys.env"
    probe: ProbeCfg = Field(default_factory=ProbeCfg)
    limits: LimitsCfg = Field(default_factory=LimitsCfg)
    timeouts: TimeoutsCfg = Field(default_factory=TimeoutsCfg)
    media_response_max_mb: int = 100


class PollinationsParams(BaseModel):
    steps: int = 4
    width: int = 1024
    height: int = 1024
    model: str


class BlenderCfg(BaseModel):
    geometry_nodes: bool = True
    shader_nodes_pbr: bool = True
    render_angles: list[int] = Field(default_factory=lambda: [45, 135, 225, 315])
    render_elevation: int = 20
    render_resolution: tuple[int, int] = (1024, 1024)
    video_resolution: tuple[int, int] = (1920, 1080)
    video_fps: int = 60
    video_format: str = "mp4"
    video_codec: str = "h264"


class EdgeTtsCfg(BaseModel):
    voice_id: str = "en-US-AriaNeural"
    voice_id_id: str = "id-ID-ArdiNeural"
    rate: str = "+0%"
    volume: str = "+0%"


class ModelsCfg(BaseModel):
    """Registry chain model per role — indeks 0 = primary, sisanya fallback.

    ``model_params`` (w6): parameter payload per-model — digabung ke request
    chat (mis. ``chat_template_kwargs`` untuk mode thinking Ultra, ``reasoning_budget``
    untuk model reasoning). Kunci ``max_tokens_cap`` memotong max_tokens pemanggil.
    """

    orchestrator: list[str]
    worker: list[str]
    coder: list[str]
    critic_code: list[str]
    vision: list[str]
    router: list[str]
    summarizer: list[str]
    embed: list[str]
    asset_2d: list[str]
    asset_3d: list[str]
    asset_video: list[str]
    asset_audio: list[str]
    pollinations_params: dict[str, PollinationsParams] = Field(default_factory=dict)
    model_params: dict[str, dict[str, Any]] = Field(default_factory=dict)
    blender: BlenderCfg = Field(default_factory=BlenderCfg)
    edge_tts: EdgeTtsCfg = Field(default_factory=EdgeTtsCfg)


class AgentModelEntry(BaseModel):
    primary: str
    fallback: list[str] = Field(default_factory=list)
    priority: AgentPriority = AgentPriority.MENENGAH


class ModelRotationCfg(BaseModel):
    enabled: bool = True
    strategy: str = "fallback_chain"
    cooldown_seconds: int = 900
    max_fallback_attempts: int = 3
    key_rotation_strategy: str = "lru"
    key_pool_size: int = 5
    rpm_per_key_per_model: int = 40
    adaptive_backoff: bool = True
    random_jitter: tuple[float, float] = (0.5, 2.0)


class WorkerRange(BaseModel):
    min: int
    max: int


class ScalingCfg(BaseModel):
    scale_up_queue_depth: int = 8
    idle_retire_minutes: int = 25
    eval_interval_min: int = 5


class EscalationCfg(BaseModel):
    conflict_between_divisions: bool = True
    budget_pct: int = 90
    consecutive_failures: int = 3
    irreversible_action: str = "require_user"


class DebateCfg(BaseModel):
    max_depth: int = 2
    arbitr_model: str = "router"


class TiersCfg(BaseModel):
    command: list[str] = Field(default_factory=list)
    divisions: list[str] = Field(default_factory=list)
    critics: list[str] = Field(default_factory=list)
    workers: dict[str, WorkerRange] = Field(default_factory=dict)


class SwarmCfg(BaseModel):
    tiers: TiersCfg = Field(default_factory=TiersCfg)
    workers: dict[str, WorkerRange] = Field(default_factory=dict)
    scaling: ScalingCfg = Field(default_factory=ScalingCfg)
    escalation: EscalationCfg = Field(default_factory=EscalationCfg)
    debate: DebateCfg = Field(default_factory=DebateCfg)


class QueuesCfg(BaseModel):
    lanes: dict[str, int] = Field(
        default_factory=lambda: {"control": 5, "critic": 3, "worker_chat": 2, "worker_media": 1}
    )
    starvation_floor_pct: int = 10
    aging_per_10min: float = 0.1


class HardTimeoutsCfg(BaseModel):
    blender_s: int = 1800
    sandbox_s: int = 600
    ffmpeg_s: int = 1200


class LocalResourcesCfg(BaseModel):
    heavy_semaphore: int = 2
    jobs: list[str] = Field(default_factory=list)
    hard_timeouts: HardTimeoutsCfg = Field(default_factory=HardTimeoutsCfg)
    reaper_interval_s: int = 60
    zombie_cpu_idle_min: int = 5
    ram_floor_mb: int = 1500
    ram_critical_mb: int = 800
    disk_high_pct: int = 85
    disk_critical_pct: int = 93
    disk_media_quota_mb: int = 20000
    thermal_throttle_c: int = 85
    fd_high_watermark: int = 512  # E-END-03: jumlah fd proses yang memicu alert leak


class VectorCfg(BaseModel):
    backend: str = "sqlite-vec"
    embed_model_namespace: bool = True
    bloat_warn_mb: int = 250  # E-MEM-01: ukuran store memori yang memicu warning
    bloat_vacuum_mb: int = 500  # E-MEM-01: ukuran yang memicu arsip agresif + VACUUM


class DecayCfg(BaseModel):
    formula: str = "0.4*recency + 0.3*frequency + 0.3*success"
    tau_days: int = 14
    archive_below: float = 0.15


class WorkingContextCfg(BaseModel):
    compress_at_pct_window: int = 80
    rollup_max_bullets: int = 10


class SemanticCacheCfg(BaseModel):
    similarity_gate: float = 0.98
    ttl_hours: int = 24
    audit_sample_pct: int = 5


class MemoryCfg(BaseModel):
    vector: VectorCfg = Field(default_factory=VectorCfg)
    decay: DecayCfg = Field(default_factory=DecayCfg)
    working_context: WorkingContextCfg = Field(default_factory=WorkingContextCfg)
    semantic_cache: SemanticCacheCfg = Field(default_factory=SemanticCacheCfg)


class AuthoringCfg(BaseModel):
    trigger_success_bug: int = 2
    trigger_success_prompt: int = 3
    quality_gate: bool = True
    regress_test_mission: str = "smoke_skill_<name>"
    quarantine_usage_below: float = 0.4


class SkillsCfg(BaseModel):
    root: str = "skills/"
    auto_dir: str = "skills/_auto/"
    inject_max_per_task: int = 2
    match_cosine_min: float = 0.72
    dedup_cosine: float = 0.90
    authoring: AuthoringCfg = Field(default_factory=AuthoringCfg)
    adopt_nvidia_pattern: bool = True


class SandboxVerificationCfg(BaseModel):
    network: str = "deny"
    env_minimal: bool = True
    max_procs: int = 1
    max_cpu_s: int = 120


class Asset3dRenderCfg(BaseModel):
    angles: list[int] = Field(default_factory=lambda: [45, 135, 225, 315])
    elevation: int = 20
    px: int = 512
    samples: int = 32


class Asset3dCfg(BaseModel):
    render: Asset3dRenderCfg = Field(default_factory=Asset3dRenderCfg)
    vision_rubric: dict[str, int] = Field(
        default_factory=lambda: {"silhouette": 3, "artifacts": 3, "readability": 3, "texture": 3}
    )
    pass_threshold: int = 8
    regen_max: int = 3


class MediaValidationCfg(BaseModel):
    png_min_bytes: int = 2048
    audio_rms_floor_db: float = -60.0
    video_min_duration_s: float = 1.0


class VerificationCfg(BaseModel):
    sandbox: SandboxVerificationCfg = Field(default_factory=SandboxVerificationCfg)
    asset_3d: Asset3dCfg = Field(default_factory=Asset3dCfg)
    media_validation: MediaValidationCfg = Field(default_factory=MediaValidationCfg)


class CheckpointCfg(BaseModel):
    heartbeat_s: int = 60
    node_transition: bool = True
    session_final: bool = True


class BackupCfg(BaseModel):
    on_winddown: bool = True
    dir: str = "state/backups/"
    keep_days: int = 7


class EnduranceCfg(BaseModel):
    checkpoint: CheckpointCfg = Field(default_factory=CheckpointCfg)
    backup: BackupCfg = Field(default_factory=BackupCfg)
    wal_checkpoint_truncate: str = "quiet"
    degrade_ladder: list[str] = Field(
        default_factory=lambda: ["reduce_parallelism", "freeze_media", "skeleton", "safe_stop"]
    )


class LoggingCfg(BaseModel):
    dir: str = "logs/"
    rotate_mb: int = 50
    keep_files: int = 5
    level: str = "INFO"
    events_also_to_db: bool = True


class PromptInjectionCfg(BaseModel):
    """E-OBS-01 — detektor prompt injection (pola NemoGuard-style, offline)."""

    enabled: bool = True
    action: str = "block"  # block | warn
    score_block: float = 0.7  # skor gabungan >= nilai ini -> blokir
    score_flag: float = 0.35  # skor >= nilai ini -> tandai (flag saja)
    patterns_file: str = ""  # opsional: regex tambahan, satu per baris


class ContentSafetyCfg(BaseModel):
    """E-OBS-02 — deteksi konten berbahaya pada output agen."""

    enabled: bool = True
    action: str = "block"  # block | warn
    score_block: float = 0.7


class TopicControlCfg(BaseModel):
    """Kontrol topik — deteksi drift keluar dari scope misi."""

    enabled: bool = True
    relevance_floor: float = 0.2  # skor relevansi konteks misi di bawah ini -> flag


class OutputGuardCfg(BaseModel):
    """E-OBS-02 — guard output: blokir, retry model fallback, ban sementara."""

    enabled: bool = True
    scan_kinds: list[str] = Field(default_factory=lambda: ["code", "text"])
    retry_with_fallback_model: bool = True
    max_repeats_before_ban: int = 3
    ban_cooldown_s: int = 900


class GuardrailRateLimitCfg(BaseModel):
    """Blokir sementara sumber input yang memicu guardrail berulang (E-OBS-01 #3)."""

    max_triggers_per_window: int = 3
    window_s: int = 600
    cooldown_s: int = 900


class NemoGuardCfg(BaseModel):
    """Skor model NIM (pola NemoGuard JailbreakDetect) — kategori tambahan E-OBS-01.

    Default OFF: heuristik offline tetap memutuskan sendiri. Saat aktif, skor
    model digabung PROBABILISTIK-OR dengan skor heuristik di GuardPipeline.
    Gagal panggilan model (tanpa key / offline / timeout / JSON rusak) TIDAK
    PERNAH mengubah keputusan — heuristik tetap berjalan sebagaimana adanya.
    """

    enabled: bool = False
    model_id: str = "nvidia/nemoguard-jailbreak-detect-v1"
    fallback_models: list[str] = Field(default_factory=list)
    max_tokens: int = 512
    temperature: float = 0.0


class GuardrailsCfg(BaseModel):
    enabled: bool = True
    prompt_injection: PromptInjectionCfg = Field(default_factory=PromptInjectionCfg)
    content_safety: ContentSafetyCfg = Field(default_factory=ContentSafetyCfg)
    topic_control: TopicControlCfg = Field(default_factory=TopicControlCfg)
    output_guard: OutputGuardCfg = Field(default_factory=OutputGuardCfg)
    rate_limit: GuardrailRateLimitCfg = Field(default_factory=GuardrailRateLimitCfg)
    nemoguard: NemoGuardCfg = Field(default_factory=NemoGuardCfg)


class PrometheusCfg(BaseModel):
    """Eksposisi /metrics Prometheus (text format v0.0.4, stdlib http)."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 9101
    path: str = "/metrics"
    scrape_interval_s: int = 15


class OtelCfg(BaseModel):
    """Ekspor OTLP/HTTP JSON ke collector/Jaeger dari tabel distributed_traces."""

    enabled: bool = False
    endpoint: str = "http://127.0.0.1:4318/v1/traces"
    export_interval_s: int = 30
    batch_max_spans: int = 64
    timeout_s: int = 10


class GrafanaCfg(BaseModel):
    dashboard_dir: str = "deploy/grafana/"
    refresh_s: int = 30


class ObservabilityExtCfg(BaseModel):
    """Fase 8 — observability eksternal (fundamen data sudah ada di DB)."""

    prometheus: PrometheusCfg = Field(default_factory=PrometheusCfg)
    otel: OtelCfg = Field(default_factory=OtelCfg)
    grafana: GrafanaCfg = Field(default_factory=GrafanaCfg)


class BulkheadCfg(BaseModel):
    """E-OBS-04 — isolasi resource per lane; satu lane jenuh tidak menyeret yang lain."""

    enabled: bool = True
    per_lane_slots: dict[str, int] = Field(
        default_factory=lambda: {"control": 3, "critic": 2, "worker_chat": 4, "worker_media": 1}
    )
    default_slots: int = 2
    queue_cap: int = 32  # kedalaman antrean per-bulkhead sebelum defer
    saturated_action: str = "defer"  # defer | reject


class BackpressureCfg(BaseModel):
    """E-OBS-03 — tekan balik saat antrean menumpuk; tugas VIP tidak pernah ditolak."""

    enabled: bool = True
    queue_high_watermark: int = 40  # total antrean -> mulai shed (media dulu)
    queue_reject_at: int = 80  # total antrean -> tolak tugas baru
    lane_high_watermark: int = 16
    vip_lanes: list[str] = Field(default_factory=lambda: ["control"])
    shed_media_first: bool = True
    cooldown_s: int = 60


class MaintenanceCfg(BaseModel):
    """Dispatch berkala librarian/skill_author (IMPLEMENTATION_STATUS §3.7)."""

    enabled: bool = True
    librarian_interval_s: int = 3600  # audit decay + cache tiap 1 jam runtime
    skill_author_interval_s: int = 7200  # auto-authoring tiap 2 jam runtime
    run_on_winddown: bool = True
    max_tasks_per_run: int = 4


class EnsemblePolicyEntryCfg(BaseModel):
    """Kebijakan test-time-compute untuk satu tingkat kompleksitas."""

    n_samples: int = 1
    debate: bool = False
    moa: bool = False


class EnsemblesCfg(BaseModel):
    """w6 — lapisan ensemble/test-time-compute (lihat komentar swarm_config.yaml).

    Tujuan: kualitas agregat swarm model gratis mendekati model frontier
    tunggu lewat diversitas model + voting + MoA + reflexion + routing
    kompleksitas. Semua fitur OFF -> perilaku identik pra-w6 (aman mundur).
    """

    enabled: bool = False
    got_cross_model: bool = False
    vote_judges: int = 1
    coder_reflexion_passes: int = 0
    moa_enabled: bool = False
    complexity_gate: bool = False
    policy: dict[str, EnsemblePolicyEntryCfg] = Field(default_factory=dict)


class UiCfg(BaseModel):
    """Control Center — server UI lokal (``ui/control_center.py``, ``mais ui``).

    Server stdlib asyncio (pola ``prometheus_client``) tanpa dependensi baru:
    REST + SSE + static SPA. ``host`` SELALU loopback — UI hanya membaca state
    lokal; misi baru dijalankan sebagai subprocess ``core.main_entry plan/run``
    (guardrail + backpressure tetap di jalur produksi, bukan pintu belakang).
    """

    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 8787
    open_on_start: bool = True
    events_poll_s: float = 1.0
    sse_heartbeat_s: float = 15.0
    max_events: int = 300
    max_missions: int = 100
    max_llm_calls: int = 500
    max_body_bytes: int = 16384
    goal_max_chars: int = 2000
    upload_max_file_bytes: int = 52_428_800  # 50 MiB per berkas lampiran chat
    upload_max_files: int = 10               # jumlah lampiran per misi (dikirim form)
    archive_max_entries: int = 500           # baris maksimum daftar isi arsip
    zip_max_total_bytes: int = 536_870_912   # 512 MiB total unduhan ZIP artifact
    zip_max_files: int = 200                 # jumlah berkas maksimum dalam ZIP


class PathsCfg(BaseModel):
    workspace: str = "workspace/"
    state_db: str = "state/mais.db"
    memory_db: str = "state/memory.db"
    backups_dir: str = "state/backups/"
    memory_session: str = "memory/session/"
    skills_root: str = "skills/"
    contracts: str = "contracts/"
    logs: str = "logs/"
    reports: str = "logs/report/"


class Settings(BaseModel):
    """Root konfigurasi — hasil validasi penuh swarm_config.yaml."""

    meta: MetaCfg
    nim: NimCfg
    models: ModelsCfg
    agent_model_map: dict[str, AgentModelEntry]
    model_rotation: ModelRotationCfg
    swarm: SwarmCfg
    queues: QueuesCfg
    local_resources: LocalResourcesCfg
    memory: MemoryCfg
    skills: SkillsCfg
    verification: VerificationCfg
    endurance: EnduranceCfg
    logging: LoggingCfg
    paths: PathsCfg
    guardrails: GuardrailsCfg = Field(default_factory=GuardrailsCfg)
    observability: ObservabilityExtCfg = Field(default_factory=ObservabilityExtCfg)
    bulkhead: BulkheadCfg = Field(default_factory=BulkheadCfg)
    backpressure: BackpressureCfg = Field(default_factory=BackpressureCfg)
    maintenance: MaintenanceCfg = Field(default_factory=MaintenanceCfg)
    ensembles: EnsemblesCfg = Field(default_factory=EnsemblesCfg)
    ui: UiCfg = Field(default_factory=UiCfg)

    root: Path = Field(exclude=True, default_factory=project_root)

    # ------------------------------------------------------------------
    # Helper path & kunci
    # ------------------------------------------------------------------

    def path(self, rel: str) -> Path:
        """Resolve path relatif terhadap root proyek."""
        return (self.root / rel).resolve()

    def resolve(self, rel_path: str) -> Path:
        """Alias path() untuk keterbacaan."""
        return self.path(rel_path)

    def _load_env_file(self) -> dict[str, str]:
        env_file = self.path(self.nim.keys_file)
        out: dict[str, str] = {}
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip()
        return out

    def nim_keys(self) -> list[str]:
        """5 key NIM dari keys_file/env — nilai TIDAK PERNAH masuk log/DB."""
        file_env = self._load_env_file()
        keys: list[str] = []
        for i in range(1, self.model_rotation.key_pool_size + 1):
            val = os.environ.get(f"NIM_KEY_{i}") or file_env.get(f"NIM_KEY_{i}", "")
            keys.append(val)
        return keys

    def pollinations_key(self) -> str:
        file_env = self._load_env_file()
        return os.environ.get(self.nim.pollinations.auth_env) or file_env.get(
            self.nim.pollinations.auth_env, ""
        )

    def lane_weights(self) -> dict[str, int]:
        return dict(self.queues.lanes)

    @field_validator("agent_model_map")
    @classmethod
    def _check_unique_models(cls, v: dict[str, AgentModelEntry]) -> dict[str, AgentModelEntry]:
        """Sanity: minimal 8 model berbeda terdistribusi (mitigasi E-API-11)."""
        primaries = {e.primary for e in v.values()}
        if len(v) >= 10 and len(primaries) < 6:
            raise ConfigError(
                f"agent_model_map hanya memakai {len(primaries)} model berbeda "
                f"untuk {len(v)} agen — pelanggaran mitigasi E-API-11"
            )
        return v


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------


def load_config(config_path: Path | None = None, root: Path | None = None) -> Settings:
    """Muat swarm_config.yaml -> Settings tervalidasi.

    config_path: default <root>/config/swarm_config.yaml.
    root: default deteksi otomatis (MAIS_ROOT / penanda pyproject).
    """
    if root is not None:
        from core.paths import set_project_root

        set_project_root(Path(root))
    if config_path is None:
        config_path = project_root() / "config" / "swarm_config.yaml"
    if not config_path.exists():
        raise ConfigError(f"file konfigurasi tidak ditemukan: {config_path}")
    try:
        data: dict[str, Any] = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML tidak valid: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError("swarm_config.yaml harus berisi mapping")
    data.setdefault("root", project_root())
    try:
        return Settings.model_validate(data)
    except Exception as e:  # noqa: BLE001 — bungkus semua error validasi pydantic
        raise ConfigError(f"validasi konfigurasi gagal: {e}") from e


_SETTINGS: Settings | None = None


def get_settings(reload: bool = False) -> Settings:
    """Singleton Settings untuk runtime produksi (test memakai load_config langsung)."""
    global _SETTINGS
    if _SETTINGS is None or reload:
        _SETTINGS = load_config()
    return _SETTINGS
