"""intake — tahap-1 pipeline orchestrator: goal mentah -> MissionSpec.

Mengubah ide kasar pengguna menjadi ``MissionSpec`` siap pakai (mission_id ULID
``mission_*``) lewat ``StructuredOutput.generate`` (skema-in-prompt +
repair-pass E-API-03). Kegagalan total LLM maupun rencana yang tidak lolos
validasi tambahan dinaikkan sebagai ``PlanningError`` (caller menentukan
retry/DLQ).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    MissionSpec,
    NodeType,
)
from core.ids import new_id
from core.nimmesh import AllModelsFailed
from core.structured_output import StructuredOutput, StructuredOutputError

# Deskripsi sistem untuk prompt intake — daftar tipe node & jenis deliverable
# diambil dari kontrak (bukan string hardcode terpisah).
_NODE_TYPES = ", ".join(nt.value for nt in NodeType)
_DELIVERABLE_KINDS = ", ".join(kind.value for kind in DeliverableKind)

SYSTEM_DESCRIPTION = (
    "Kamu adalah perencana utama (intake) sistem multi-agent MAIS: orchestrator, "
    "critics, dan specialist workers mengeksekusi DAG tugas bertipe: "
    f"{_NODE_TYPES}. "
    f"Misi menghasilkan deliverable berjenis: {_DELIVERABLE_KINDS}. "
    "Tugasmu: menafsirkan ide mentah pengguna menjadi rencana misi AWAL. "
    "Hasilkan JSON dengan field: goal_verbatim (tujuan pengguna apa adanya), "
    "deliverables (minimal 1; setiap acceptance terukur dan tidak kosong), "
    "assumptions (asumsi yang kamu ambil), budget (tokens WAJIB > 0), "
    "constraints (batasan teknis)."
)


class PlanningError(Exception):
    """Kegagalan tahap planning (intake / clarify / validasi DAG).

    Atribut ``reason`` berisi penjelasan penyebab (siap dipakai untuk
    kolom ``retries.reason`` / event ``planning_failed``).
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class IntakePlan(BaseModel):
    """Skema output LLM intake (model LOKAL tahap planning, bukan kontrak)."""

    goal_verbatim: str
    deliverables: list[Deliverable] = Field(min_length=1)
    assumptions: list[str] = []
    budget: Budget
    constraints: list[str] = []


class IntakeResult(BaseModel):
    """Hasil intake: MissionSpec ber-mission_id baru + info pendukung."""

    spec: MissionSpec  # mission_id sudah diisi new_id("mission_")
    assumptions: list[str] = []
    budget_tokens: int


class Intake:
    """Tahap intake: goal mentah pengguna -> ``IntakeResult``."""

    def __init__(self, settings: Settings, structured: StructuredOutput) -> None:
        self.settings = settings
        self.structured = structured

    async def parse(self, raw_goal: str) -> IntakeResult:
        """Parse goal mentah menjadi MissionSpec via LLM terstruktur.

        Raise ``PlanningError`` bila goal kosong, LLM gagal total
        (StructuredOutputError / AllModelsFailed), atau rencana tidak lolos
        validasi tambahan (acceptance kosong, budget.tokens <= 0,
        deliverables kosong).
        """
        if not raw_goal.strip():
            raise PlanningError("goal mentah kosong")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM_DESCRIPTION},
            {"role": "user", "content": f"Ide mentah pengguna: {raw_goal}"},
        ]
        try:
            result = await self.structured.generate(
                IntakePlan,
                messages,
                chain=self.settings.models.orchestrator,
                lane="control",
            )
        except StructuredOutputError as e:
            raise PlanningError(
                f"intake gagal: output terstruktur tidak valid setelah "
                f"{e.attempts} percobaan ({'; '.join(e.errors)})"
            ) from e
        except AllModelsFailed as e:
            raise PlanningError(
                f"intake gagal: seluruh model chain gagal: {e.models}"
            ) from e
        plan: IntakePlan = result.value
        problems = _validate_plan(plan)
        if problems:
            raise PlanningError("intake gagal: " + "; ".join(problems))
        spec = MissionSpec(
            mission_id=new_id("mission_"),
            goal_verbatim=plan.goal_verbatim,
            deliverables=plan.deliverables,
            assumptions=plan.assumptions,
            budget=plan.budget,
            constraints=plan.constraints,
        )
        return IntakeResult(
            spec=spec,
            assumptions=plan.assumptions,
            budget_tokens=plan.budget.tokens,
        )


def _validate_plan(plan: IntakePlan) -> list[str]:
    """Validasi tambahan di luar jaminan skema Pydantic (spec intake)."""
    problems: list[str] = []
    if not plan.goal_verbatim.strip():
        problems.append("goal_verbatim kosong")
    if len(plan.deliverables) < 1:
        problems.append("minimal 1 deliverable")
    for i, deliverable in enumerate(plan.deliverables):
        if not any(str(item).strip() for item in deliverable.acceptance):
            problems.append(
                f"deliverable[{i}] (kind={deliverable.kind}) acceptance kosong"
            )
    if plan.budget.tokens <= 0:
        problems.append("budget.tokens harus > 0")
    return problems
