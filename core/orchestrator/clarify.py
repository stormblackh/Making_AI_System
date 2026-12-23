"""clarify — tahap-2 pipeline orchestrator: klarifikasi asumsi via Q-A terbatas.

Alur ``Clarify.run`` (spec blueprint):
  ronde-1: LLM mengajukan pertanyaan krusial (maks 3) dari goal + deliverables
  + asumsi; bila kosong -> resolved ronde-0. Jawaban berasal dari
  ``answer_provider`` (async callable) atau self-answer LLM (asumsi masuk akal).
  Setiap Q-A masuk ``spec.assumptions`` sebagai ``"Q: ... — A: ..."``.
  ronde-2: hanya bila LLM menyatakan perlu pertanyaan lanjutan
  (``ClarifyFollowUp``); ``CLARIFY_MAX_ROUNDS`` membatasi total ronde.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel, Field

from core.config_loader import Settings
from core.contracts import MissionSpec
from core.nimmesh import AllModelsFailed
from core.orchestrator.intake import PlanningError
from core.structured_output import StructuredOutput, StructuredOutputError

CLARIFY_MAX_ROUNDS = 2  # batas ronde klarifikasi (blueprint: hard cap 2 ronde)
CLARIFY_MAX_QUESTIONS = 3  # maks pertanyaan krusial per ronde

AnswerProvider = Callable[[list[str]], Awaitable[list[str]]]

_ASK_SYSTEM = (
    "Kamu adalah perencana misi MAIS pada tahap klarifikasi. Analisis goal, "
    "deliverables, dan asumsi; ajukan HANYA pertanyaan krusial yang mengubah "
    f"hasil perencanaan (maksimal {CLARIFY_MAX_QUESTIONS}). Jika goal sudah "
    "cukup jelas untuk dieksekusi, kembalikan questions kosong. Hasilkan JSON."
)

_SELF_ANSWER_SYSTEM = (
    "Kamu adalah perencana misi MAIS. Tidak ada pengguna untuk ditanya, jadi "
    "jawab setiap pertanyaan klarifikasi dengan asumsi yang paling masuk akal "
    "dan konsisten dengan goal. Sebut jawabanmu secara eksplisit sebagai "
    "asumsi (bukan fakta). Hasilkan JSON."
)

_FOLLOW_UP_SYSTEM = (
    "Kamu adalah perencana misi MAIS. Diberikan goal dan pasangan tanya-jawab "
    "klarifikasi yang sudah ada, nilai: apakah MASIH ada pertanyaan krusial "
    "yang mengubah hasil perencanaan? Jika tidak, balas need_more=false dengan "
    "questions kosong. Hasilkan JSON."
)


class ClarifyQuestions(BaseModel):
    """Skema output LLM: daftar pertanyaan krusial (maks 3)."""

    questions: list[str] = Field(max_length=CLARIFY_MAX_QUESTIONS)


class ClarifyAnswers(BaseModel):
    """Skema output LLM self-answer: jawaban atas pertanyaan (sebagai asumsi)."""

    answers: list[str]


class ClarifyFollowUp(BaseModel):
    """Keputusan LLM: masih perlukah ronde pertanyaan lanjutan."""

    need_more: bool
    questions: list[str] = Field(max_length=CLARIFY_MAX_QUESTIONS)


class ClarifyOutcome(BaseModel):
    """Hasil akhir klarifikasi (selalu resolved; ronde dibatasi konstanta)."""

    resolved: bool
    rounds: int
    questions: list[str]
    answers: list[str]
    spec: MissionSpec


class Clarify:
    """Tahap clarify: Q-A terbatas untuk memperkaya asumsi misi."""

    def __init__(
        self,
        settings: Settings,
        structured: StructuredOutput,
        *,
        answer_provider: AnswerProvider | None = None,
    ) -> None:
        self.settings = settings
        self.structured = structured
        self.answer_provider = answer_provider

    async def run(self, raw_goal: str, spec: MissionSpec) -> ClarifyOutcome:
        """Jalankan klarifikasi; selalu berakhir resolved dalam maks 2 ronde.

        Raise ``PlanningError`` bila LLM gagal total di tengah proses.
        """
        first = await self._generate_questions(raw_goal, spec)
        if not first:
            # Goal sudah cukup jelas — tidak ada ronde Q-A.
            return ClarifyOutcome(
                resolved=True, rounds=0, questions=[], answers=[], spec=spec
            )

        rounds = 0
        asked: list[str] = []
        answered: list[str] = []
        current_spec = spec
        questions = first
        while questions and rounds < CLARIFY_MAX_ROUNDS:
            rounds += 1
            answers = await self._resolve_answers(raw_goal, questions)
            # strict=False: jawaban lebih sedikit dari pertanyaan dimaklumi —
            # pasangan Q-A hanya dibentuk untuk jawaban yang tersedia.
            pairs = list(zip(questions, answers, strict=False))
            asked.extend(questions)
            answered.extend(a for _, a in pairs)
            current_spec = current_spec.model_copy(
                update={
                    "assumptions": current_spec.assumptions
                    + [f"Q: {q} — A: {a}" for q, a in pairs]
                }
            )
            if rounds >= CLARIFY_MAX_ROUNDS:
                break  # maks ronde tercapai — abaikan permintaan lanjutan LLM
            follow_up = await self._check_follow_up(raw_goal, current_spec)
            questions = follow_up.questions if follow_up.need_more else []
        return ClarifyOutcome(
            resolved=True,
            rounds=rounds,
            questions=asked,
            answers=answered,
            spec=current_spec,
        )

    # ------------------------------------------------------------- internal

    async def _generate(
        self, model_cls: type[BaseModel], messages: list[dict[str, Any]]
    ) -> Any:
        """Panggil StructuredOutput + petakan gagal-total ke PlanningError."""
        try:
            result = await self.structured.generate(
                model_cls,
                messages,
                chain=self.settings.models.orchestrator,
                lane="control",
            )
        except StructuredOutputError as e:
            raise PlanningError(
                f"clarify gagal: output terstruktur tidak valid setelah "
                f"{e.attempts} percobaan ({'; '.join(e.errors)})"
            ) from e
        except AllModelsFailed as e:
            raise PlanningError(
                f"clarify gagal: seluruh model chain gagal: {e.models}"
            ) from e
        return result.value

    async def _generate_questions(
        self, raw_goal: str, spec: MissionSpec
    ) -> list[str]:
        """Ronde bertanya: hasilkan pertanyaan krusial dari konteks misi."""
        deliverables = "; ".join(
            f"{d.kind.value}: {' | '.join(d.acceptance)}" for d in spec.deliverables
        )
        assumptions = "; ".join(spec.assumptions) if spec.assumptions else "-"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _ASK_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"Goal: {raw_goal}\nDeliverables: {deliverables}\n"
                    f"Asumsi saat ini: {assumptions}"
                ),
            },
        ]
        plan: ClarifyQuestions = await self._generate(ClarifyQuestions, messages)
        cleaned = [q for q in plan.questions if q.strip()]
        return cleaned[:CLARIFY_MAX_QUESTIONS]

    async def _resolve_answers(
        self, raw_goal: str, questions: list[str]
    ) -> list[str]:
        """Ambil jawaban: provider ter-inject, atau self-answer LLM."""
        if self.answer_provider is not None:
            return list(await self.answer_provider(questions))
        listed = "\n".join(f"{i + 1}. {q}" for i, q in enumerate(questions))
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _SELF_ANSWER_SYSTEM},
            {"role": "user", "content": f"Goal: {raw_goal}\nPertanyaan:\n{listed}"},
        ]
        result: ClarifyAnswers = await self._generate(ClarifyAnswers, messages)
        return [a for a in result.answers if a.strip()]

    async def _check_follow_up(
        self, raw_goal: str, spec: MissionSpec
    ) -> ClarifyFollowUp:
        """Cek apakah LLM masih meminta pertanyaan lanjutan (ronde-2)."""
        qa = "\n".join(spec.assumptions) if spec.assumptions else "-"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _FOLLOW_UP_SYSTEM},
            {"role": "user", "content": f"Goal: {raw_goal}\nTanya-jawab:\n{qa}"},
        ]
        follow_up: ClarifyFollowUp = await self._generate(ClarifyFollowUp, messages)
        return follow_up
