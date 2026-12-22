"""Kontrak misi: MissionSpec, Deliverable, Budget (SCHEMAS §7)."""

from __future__ import annotations

from pydantic import BaseModel, Field

from core.contracts.common import StrEnum


class DeliverableKind(StrEnum):
    """Kelas deliverable misi."""

    CODE = "code"
    RESEARCH = "research"
    ASSET_2D = "asset_2d"
    ASSET_3D = "asset_3d"
    ASSET_VIDEO = "asset_video"
    ASSET_AUDIO = "asset_audio"
    INTEGRATION = "integration"


class Deliverable(BaseModel):
    """Satu keluaran misi + daftar kriteria terima yang terukur."""

    kind: DeliverableKind
    acceptance: list[str] = Field(min_length=1)


class Budget(BaseModel):
    """Batas sumber daya misi (token, detak jam, disk)."""

    tokens: int
    wall_clock_s: int
    disk_mb: int


class MissionSpec(BaseModel):
    """Spesifikasi misi hasil Auto-Abstraction; disimpan JSON di tabel missions."""

    mission_id: str
    goal_verbatim: str
    deliverables: list[Deliverable] = Field(min_length=1)
    assumptions: list[str] = Field(default_factory=list)
    budget: Budget
    constraints: list[str] = Field(default_factory=list)
