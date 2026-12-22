"""Kontrak tugas DAG + state machine node (SCHEMAS §5, §7).

State machine DAG node — transisi di luar tabel LEGAL_TRANSITIONS memicu
exception IllegalTransition (bug kode, bukan kondisi jaringan).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from core.contracts.common import StrEnum


class NodeType(StrEnum):
    """Tipe node DAG (dag_nodes.node_type)."""

    RESEARCH = "research"
    CODE = "code"
    ASSET_2D = "asset_2d"
    ASSET_3D = "asset_3d"
    ASSET_VIDEO = "asset_video"
    ASSET_AUDIO = "asset_audio"
    QA = "qa"
    INTEGRATION = "integration"


class NodeState(StrEnum):
    """State node DAG (dag_nodes.state)."""

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    BLOCKED = "blocked"
    VERIFYING = "verifying"
    PASSED = "passed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    DEAD_LETTER = "dead_letter"
    DEFERRED = "deferred"


class Runner(StrEnum):
    """Runner eksekusi task (task_queue.runner)."""

    NETWORK = "network"
    LOCAL_BLENDER = "local_blender"
    LOCAL_SANDBOX = "local_sandbox"
    LOCAL_EMBED = "local_embed"


class Lane(StrEnum):
    """Lane antrean berbasis peran (task_queue.lane)."""

    CONTROL = "control"
    CRITIC = "critic"
    WORKER_CHAT = "worker_chat"
    WORKER_MEDIA = "worker_media"


class ArtifactKind(StrEnum):
    """Jenis artifact (artifacts.kind)."""

    GLB = "glb"
    PNG = "png"
    MP4 = "mp4"
    WAV = "wav"
    CODE_PATCH = "code_patch"
    MD_REPORT = "md_report"


# Tabel transisi legal (SCHEMAS §5) — dipaksa di kode, bukan di DB.
LEGAL_TRANSITIONS: dict[NodeState, frozenset[NodeState]] = {
    NodeState.PENDING: frozenset({NodeState.READY, NodeState.BLOCKED}),
    NodeState.READY: frozenset({NodeState.RUNNING, NodeState.DEFERRED}),
    NodeState.RUNNING: frozenset({NodeState.VERIFYING, NodeState.INTERRUPTED}),
    NodeState.VERIFYING: frozenset({NodeState.PASSED, NodeState.FAILED}),
    NodeState.FAILED: frozenset({NodeState.READY, NodeState.DEAD_LETTER}),
    NodeState.INTERRUPTED: frozenset({NodeState.READY}),
    NodeState.BLOCKED: frozenset({NodeState.READY}),
    NodeState.DEFERRED: frozenset({NodeState.PENDING}),
    NodeState.PASSED: frozenset(),
    NodeState.DEAD_LETTER: frozenset(),
}


class IllegalTransition(Exception):
    """Transisi state node ilegal — bug kode, wajib dicari penyebabnya."""

    def __init__(self, node_id: str, frm: NodeState, to: NodeState) -> None:
        self.node_id = node_id
        self.frm = frm
        self.to = to
        super().__init__(f"transisi ilegal {frm.value} -> {to.value} pada node {node_id}")


def assert_transition(node_id: str, frm: NodeState, to: NodeState) -> None:
    """Validasi transisi; raise IllegalTransition bila tidak legal."""
    if to not in LEGAL_TRANSITIONS[frm]:
        raise IllegalTransition(node_id, frm, to)


class EstCost(BaseModel):
    """Estimasi biaya node (dag_nodes.est_cost, JSON)."""

    tokens: int = 0
    rpm: int = 0
    local_min: float = 0.0
    disk_mb: float = 0.0


class FileRef(BaseModel):
    """Referensi file dalam ContextPack (path relatif dalam jail)."""

    path: str
    description: str = ""


class ContextPack(BaseModel):
    """Konteks ringkas per worker — anti context-overflow (E-SW-02)."""

    mission_summary: str  # <= 600 token
    node_brief: str  # <= 400 token
    file_refs: list[FileRef] = Field(default_factory=list)
    memory_hits: list[str] = Field(default_factory=list)
    prior_verdicts: list[str] = Field(default_factory=list)


class TaskAssign(BaseModel):
    """Penugasan node ke worker (envelope kind='task_assign')."""

    node_id: str
    node_type: NodeType
    title: str
    acceptance_criteria: list[str]
    context_pack: ContextPack
    skill_refs: list[str] = Field(default_factory=list)
    runner: Runner
    attempt: int = 1
    deadline_at: str | None = None


class Claim(BaseModel):
    """Klaim faktual hasil riset — wajib bersitasi & terverifikasi dua sumber bila kuantitatif."""

    text: str
    url: str | None = None
    verified: bool = False


class CallMetrics(BaseModel):
    """Metrik panggilan LLM per task."""

    prompt_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    retries: int = 0


class ArtifactRef(BaseModel):
    """Referensi artifact hasil worker; path relatif & SELALU dalam PathJail."""

    kind: ArtifactKind
    path: str
    sha256: str
    bytes_size: int
    validation: dict[str, Any] | None = None


class TaskResult(BaseModel):
    """Hasil eksekusi worker untuk sebuah node (envelope kind='task_result')."""

    node_id: str
    attempt: int
    ok: bool
    output: str | None = None
    artifacts: list[ArtifactRef] = Field(default_factory=list)
    claims: list[Claim] | None = None
    metrics: CallMetrics = Field(default_factory=CallMetrics)
    self_report_quality: int = 0  # 0-100


class BlackboardDelta(BaseModel):
    """Delta perubahan state node untuk optimistic locking (E-SW-06)."""

    node_id: str
    version: int
    fields: dict[str, Any]
    tombstones: list[str] | None = None


NODE_TYPE_TO_LANE: dict[NodeType, Lane] = {
    NodeType.RESEARCH: Lane.WORKER_CHAT,
    NodeType.CODE: Lane.WORKER_CHAT,
    NodeType.ASSET_2D: Lane.WORKER_MEDIA,
    NodeType.ASSET_3D: Lane.WORKER_MEDIA,
    NodeType.ASSET_VIDEO: Lane.WORKER_MEDIA,
    NodeType.ASSET_AUDIO: Lane.WORKER_MEDIA,
    NodeType.QA: Lane.CRITIC,
    NodeType.INTEGRATION: Lane.CONTROL,
}

NODE_TYPE_TO_RUNNER: dict[NodeType, Runner] = {
    NodeType.RESEARCH: Runner.NETWORK,
    NodeType.CODE: Runner.NETWORK,
    NodeType.ASSET_2D: Runner.NETWORK,  # Pollinations via http
    NodeType.ASSET_3D: Runner.LOCAL_BLENDER,
    NodeType.ASSET_VIDEO: Runner.LOCAL_BLENDER,
    NodeType.ASSET_AUDIO: Runner.LOCAL_SANDBOX,  # edge-tts subprocess
    NodeType.QA: Runner.NETWORK,
    NodeType.INTEGRATION: Runner.LOCAL_SANDBOX,
}
