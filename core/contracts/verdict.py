"""Kontrak verdict critic (SCHEMAS §7) + rubrik vision (SCHEMAS §8 verification)."""

from __future__ import annotations

from pydantic import BaseModel, Field

from core.contracts.common import StrEnum


class Decision(StrEnum):
    """Keputusan critic terhadap hasil node."""

    PASS = "pass"
    FAIL = "fail"
    NEEDS_REWORK = "needs_rework"
    ESCALATE = "escalate"


class Verdict(BaseModel):
    """Hasil evaluasi critic; critique <= 200 token & actionable (bukti eksekusi, E-API basis)."""

    node_id: str
    decision: Decision
    rubric: dict[str, int] = Field(default_factory=dict)
    critique: str = ""
    debate_depth: int = 0
    evidence: list[str] = Field(default_factory=list)  # path artifact / log yang jadi dasar
