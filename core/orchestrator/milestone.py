"""milestone — Milestone Review + roll-up konteks (ARCHITECTURE §6.1.7).

Otak Utama meninjau kemajuan misi dari konteks RINGKAS (bukan full
transkrip) untuk mencegah context overflow:
  - roll-up: satu bullet per node selesai, maks
    settings.memory.working_context.rollup_max_bullets bullet; sisanya
    digabung satu baris "…+N lainnya"; tiap bullet "title — result_summary"
    dipotong BULLET_MAX_CHARS karakter;
  - satu panggilan LLM (chain settings.models.summarizer, lane control)
    menghasilkan ringkasan kemajuan + daftar blocker + keputusan lanjut.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import Lane
from core.structured_output import StructuredOutput

BULLET_MAX_CHARS = 200  # batas teknis panjang satu bullet roll-up

REMAINING_SUFFIX = "…+{n} lainnya"  # baris gabungan untuk bullet yang terpotong


class MilestoneOutcome(BaseModel):
    """Hasil milestone review (objek publik pemanggil)."""

    summary: str
    blockers: list[str] = []
    proceed: bool = True


class MilestoneVerdict(BaseModel):
    """Skema jawaban LLM milestone review (model lokal modul ini)."""

    summary: str
    blockers: list[str] = []
    proceed: bool = True


def cap_bullets(bullets: list[str], max_bullets: int) -> list[str]:
    """Batasi jumlah bullet; kelebihan digabung satu baris '…+N lainnya'."""
    if len(bullets) <= max_bullets:
        return bullets
    remaining = len(bullets) - max_bullets
    return [*bullets[:max_bullets], REMAINING_SUFFIX.format(n=remaining)]


def rollup_done_nodes(done_nodes: list[dict[str, Any]], max_bullets: int) -> list[str]:
    """Roll-up node selesai: bullet 'title — result_summary' dipotong 200 char.

    Kolom `title`/`result_summary` dibaca longgar (baris dag_nodes palsu
    maupun asli sama-sama diterima); nilai kosong dianggap string kosong.
    """
    bullets = [
        f"{node.get('title') or ''} — {node.get('result_summary') or ''}"[
            :BULLET_MAX_CHARS
        ]
        for node in done_nodes
    ]
    return cap_bullets(bullets, max_bullets)


def rollup_pending_titles(pending_nodes: list[dict[str, Any]], max_bullets: int) -> list[str]:
    """Roll-up judul node tertunda (satu judul per bullet, ikut batas jumlah)."""
    return cap_bullets(
        [str(node.get("title") or "") for node in pending_nodes], max_bullets
    )


class MilestoneReviewer:
    """Milestone review: roll-up konteks + LLM ringkasan/blocker/keputusan."""

    def __init__(self, settings: Settings, structured: StructuredOutput) -> None:
        self.settings = settings
        self.structured = structured

    async def review(
        self,
        spec_summary: str,
        done_nodes: list[dict[str, Any]],
        pending_nodes: list[dict[str, Any]],
        *,
        context: str = "",
    ) -> MilestoneOutcome:
        """Tinjau kemajuan; return MilestoneOutcome (summary, blockers, proceed).

        LLM total gagal (setelah repair-pass) -> StructuredOutputError
        diteruskan; pemanggil menentukan perlakuan (mis. pakai outcome default).
        """
        max_bullets = self.settings.memory.working_context.rollup_max_bullets
        done_bullets = rollup_done_nodes(done_nodes, max_bullets)
        pending_titles = rollup_pending_titles(pending_nodes, max_bullets)
        content = self._build_prompt(
            spec_summary, done_bullets, pending_titles, len(pending_nodes), context
        )
        messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
        result = await self.structured.generate(
            MilestoneVerdict,
            messages,
            chain=self.settings.models.summarizer,
            lane=Lane.CONTROL.value,
        )
        verdict = result.value
        return MilestoneOutcome(
            summary=verdict.summary,
            blockers=list(verdict.blockers),
            proceed=verdict.proceed,
        )

    @staticmethod
    def _build_prompt(
        spec_summary: str,
        done_bullets: list[str],
        pending_titles: list[str],
        pending_count: int,
        context: str,
    ) -> str:
        """Rangkai prompt review dari komponen roll-up (murni string, mudah diuji)."""
        done_block = "\n".join(f"- {bullet}" for bullet in done_bullets) or "- (belum ada)"
        pending_block = (
            "\n".join(f"- {title}" for title in pending_titles) or "- (tidak ada)"
        )
        parts = [
            f"RINGKASAN MISI: {spec_summary}",
            "",
            f"NODE SELESAI ({len(done_bullets)} bullet roll-up):",
            done_block,
            "",
            f"NODE TERTUNDA ({pending_count}):",
            pending_block,
        ]
        if context:
            parts += ["", f"KONTEKS TAMBAHAN: {context}"]
        parts += [
            "",
            "Sebagai Otak Utama, tinjau kemajuan misi dari konteks ringkas di atas:",
            "tulis ringkasan kemajuan (summary), daftar blocker yang menghalangi"
            " kemajuan (blockers), dan putuskan lanjut atau tidak (proceed=true bila"
            " misi layak dilanjutkan, false bila perlu rencana ulang / eskalasi).",
        ]
        return "\n".join(parts)


__all__ = [
    "BULLET_MAX_CHARS",
    "MilestoneOutcome",
    "MilestoneReviewer",
    "MilestoneVerdict",
    "cap_bullets",
    "rollup_done_nodes",
    "rollup_pending_titles",
]
