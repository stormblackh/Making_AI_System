"""got_decompose — Graph-of-Thoughts dekomposisi misi: 3 kandidat DAG + voting.

Tahap 3-4 pipeline perencanaan (ROADMAP Fase 2; ARCHITECTURE §6.1 pilar 1):
  - decompose(): GOT_CANDIDATES cabang penalaran independen ke LLM (chain
    settings.models.orchestrator, lane control), masing-masing dengan sudut
    pandang berbeda — A sekuensial-aman, B paralel-agresif minim dependensi,
    C risiko-minimal dengan node qa/integration ekstra — hasilnya
    list[GotCandidate];
  - vote(): Self-Consistency Voting (ARCHITECTURE §6.1.2) — satu panggilan
    LLM memilih kandidat terbaik + critique; return (kandidat, critique).

Validasi pasca-parse tiap kandidat (murni kode, bukan LLM):
  - edge yang merujuk key node yang tidak ada dibuang (+ warning log);
  - node_type dijamin valid oleh enum NodeType (validator Pydantic);
  - kandidat tanpa node sama sekali dilewati (skip).
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

from pydantic import BaseModel, Field

from core.config_loader import Settings
from core.contracts import EstCost, Lane, MissionSpec, NodeType
from core.structured_output import StructuredOutput, StructuredOutputError

GOT_CANDIDATES = 3  # konstanta blueprint: jumlah cabang GoT (ARCHITECTURE §6.1)

# Sudut pandang per cabang GoT — identitas cabang, bukan parameter tuning.
PERSPECTIVES: tuple[tuple[str, str], ...] = (
    (
        "sekuensial_aman",
        "Kandidat A — dekomposisi SEKUENSIAL AMAN: urutan tahap jelas dan dependensi "
        "beruntut demi kepastian kualitas; paralelisme hanya sekunder.",
    ),
    (
        "paralel_agresif",
        "Kandidat B — dekomposisi PARALEL-AGRESIF: minimalkan dependensi antar node "
        "sehingga sebanyak mungkin node dapat dikerjakan serentak.",
    ),
    (
        "risiko_minimal",
        "Kandidat C — dekomposisi RISIKO-MINIMAL: tambahkan node qa/integration ekstra "
        "sebagai gerbang pengaman di titik-titik berisiko tinggi.",
    ),
)

# Critique default saat vote gagal / index di luar jangkauan (fallback kandidat 1).
DEFAULT_CRITIQUE = (
    "vote tidak valid (index di luar jangkauan / LLM gagal); fallback kandidat pertama."
)

logger = logging.getLogger(__name__)


class NodeDraft(BaseModel):
    """Draft node hasil dekomposisi — `key` adalah id lokal kandidat (belum ID DB)."""

    key: str
    node_type: NodeType
    title: str
    acceptance: list[str] = Field(min_length=1)
    est: EstCost
    skill_refs: list[str] = []


class GotPlan(BaseModel):
    """Skema jawaban LLM satu cabang dekomposisi (model lokal modul ini)."""

    nodes: list[NodeDraft]
    edges: list[tuple[str, str]]
    rationale: str = ""


class GotCandidate(BaseModel):
    """Satu kandidat DAG hasil validasi pasca-parse (siap divote / divalidasi)."""

    nodes: list[NodeDraft]
    edges: list[tuple[str, str]]
    rationale: str = ""


class VoteDecision(BaseModel):
    """Skema jawaban tahap voting (model lokal modul ini)."""

    chosen_index: int
    critique: str
    merge_notes: str = ""


def _spec_brief(spec: MissionSpec) -> str:
    """Ringkasan MissionSpec untuk prompt dekomposisi (tanpa mission_id)."""
    lines = [f"GOAL (verbatim): {spec.goal_verbatim}"]
    for deliverable in spec.deliverables:
        acceptance = "; ".join(deliverable.acceptance)
        lines.append(f"DELIVERABLE [{deliverable.kind.value}]: {acceptance}")
    if spec.assumptions:
        lines.append("ASUMSI: " + "; ".join(spec.assumptions))
    if spec.constraints:
        lines.append("KENDALA: " + "; ".join(spec.constraints))
    budget = spec.budget
    lines.append(
        f"BUDGET: tokens={budget.tokens} wall_clock_s={budget.wall_clock_s}"
        f" disk_mb={budget.disk_mb}"
    )
    return "\n".join(lines)


def _sanitize_candidate(plan: GotPlan) -> GotCandidate | None:
    """Validasi pasca-parse satu kandidat; None berarti kandidat dilewati.

    Edge dengan src/dst yang tidak merujuk key node manapun dibuang
    (+ warning log); kandidat tanpa node sama sekali -> skip (return None).
    """
    if not plan.nodes:
        return None
    keys = {node.key for node in plan.nodes}
    edges: list[tuple[str, str]] = []
    for src, dst in plan.edges:
        if src in keys and dst in keys:
            edges.append((src, dst))
        else:
            logger.warning(
                "got_decompose: edge %s->%s merujuk key node yang tidak ada; dibuang.",
                src,
                dst,
            )
    return GotCandidate(nodes=plan.nodes, edges=edges, rationale=plan.rationale)


class GotDecompose:
    """Tahap GoT: decompose (3 cabang) + vote (self-critique / multi-judge w6).

    w6 (``ensembles.enabled`` + ``got_cross_model``): cabang dekomposisi memakai
    MODEL BERBEDA (chain orchestrator / coder / worker) — diversitas model >
    diversitas prompt (inti Mixture-of-Agents). ``vote_judges > 1``: vote
    dilakukan HAKIM BERBEDA dan diputuskan mayoritas (anti bias satu model).
    Semua gate OFF -> perilaku identik pra-w6.
    """

    def __init__(self, settings: Settings, structured: StructuredOutput) -> None:
        self.settings = settings
        self.structured = structured

    # ------------------------------------------------------------ decompose

    def _branch_chains(self) -> list[list[str]]:
        """Chain per cabang: model beda (w6) atau chain orchestrator seragam."""
        ens = self.settings.ensembles
        if ens.enabled and ens.got_cross_model:
            return [
                self.settings.models.orchestrator,
                self.settings.models.coder,
                self.settings.models.worker,
            ]
        return [self.settings.models.orchestrator]

    async def decompose(
        self, spec: MissionSpec, *, context: str = ""
    ) -> list[GotCandidate]:
        """Jalankan GOT_CANDIDATES cabang penalaran paralel; return kandidat valid.

        Cabang yang jawabannya tidak bisa diparse (setelah repair-pass) atau
        menghasilkan kandidat kosong dilewati; bila SEMUA cabang gagal parse,
        error percobaan terakhir (StructuredOutputError) di-raise ulang.
        """
        chains = self._branch_chains()
        tasks = [
            self._one_branch(spec, idx, context, chains[idx % len(chains)])
            for idx in range(GOT_CANDIDATES)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        candidates: list[GotCandidate] = []
        last_error: BaseException | None = None
        for result in results:
            if isinstance(result, BaseException):
                last_error = result
                logger.warning("got_decompose: satu cabang gagal: %s", result)
                continue
            if result is not None:
                candidates.append(result)
        if not candidates and last_error is not None:
            raise last_error
        return candidates

    async def _one_branch(
        self, spec: MissionSpec, idx: int, context: str, chain: list[str]
    ) -> GotCandidate | None:
        """Satu cabang GoT: panggilan LLM dengan sudut pandang ke-i + sanitasi."""
        name, instruction = PERSPECTIVES[idx % len(PERSPECTIVES)]
        content = (
            f"{_spec_brief(spec)}\n"
            + (f"KONTEKS TAMBAHAN: {context}\n" if context else "")
            + f"\nSUDUT PANDANG: {instruction}\n\n"
            "Uraikan misi menjadi node DAG (node_type salah satu dari: research, code,"
            " asset_2d, asset_3d, asset_video, asset_audio, qa, integration) plus edge"
            " dependensi (src -> dst, merujuk key node). Setiap node wajib punya"
            " acceptance criteria terukur dan estimasi biaya (est)."
        )
        messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
        result = await self.structured.generate(
            GotPlan,
            messages,
            chain=chain,
            lane=Lane.CONTROL.value,
        )
        candidate = _sanitize_candidate(result.value)
        if candidate is None:
            logger.warning(
                "got_decompose: cabang %s menghasilkan kandidat kosong; dilewati.", name
            )
        return candidate

    # ------------------------------------------------------------ vote

    def _judge_chains(self) -> list[list[str]]:
        """Chain hakim vote: model beda (w6) atau chain orchestrator tunggal."""
        ens = self.settings.ensembles
        if ens.enabled and ens.vote_judges > 1:
            pool = [
                self.settings.models.orchestrator,
                self.settings.models.critic_code,
                self.settings.models.summarizer,
            ]
            return pool[: max(1, ens.vote_judges)]
        return [self.settings.models.orchestrator]

    async def vote(
        self, candidates: list[GotCandidate], spec: MissionSpec
    ) -> tuple[GotCandidate, str]:
        """Self-critique: LLM memilih kandidat terbaik; return (kandidat, critique).

        w6 multi-judge: tiap hakim memilih chosen_index secara independen;
        kandidat dengan suara terbanyak menang ( seri -> index terkecil,
        deterministik ). chosen_index di luar jangkauan suatu hakim dihitung
        sebagai suara kandidat 0 (konservatif). Semua hakim gagal parse ->
        fallback kandidat pertama + DEFAULT_CRITIQUE (pipeline tetap lanjut;
        validator tahap berikutnya tetap menyaring kandidat).
        """
        if not candidates:
            raise ValueError("vote: tidak ada kandidat untuk divote")
        content = (
            f"GOAL MISI: {spec.goal_verbatim}\n\n"
            f"{self._candidate_digest(candidates)}\n\n"
            "Sebagai kritikus, nilai kandidat-kandidat dekomposisi di atas berdasarkan"
            " konsistensi terhadap goal, kelayakan dependensi, dan cakupan acceptance"
            " criteria. Pilih SATU index kandidat terbaik (chosen_index) dan tulis"
            " critique singkat (merge_notes untuk saran penggabungan bila ada)."
        )
        messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
        chains = self._judge_chains()
        if len(chains) == 1:
            idx, critique = await self._vote_single(messages, chains[0], candidates)
            return candidates[idx], critique
        # w6: multi-judge paralel + mayoritas.
        judgements = await asyncio.gather(
            *(self._vote_single(messages, chain, candidates) for chain in chains),
            return_exceptions=True,
        )
        votes: Counter[int] = Counter()
        critiques: dict[int, str] = {}
        for judgement in judgements:
            if isinstance(judgement, BaseException):
                logger.warning("got_decompose: satu hakim gagal: %s", judgement)
                continue
            votes[judgement[0]] += 1
            critiques.setdefault(judgement[0], judgement[1])
        if not votes:  # semua hakim gagal -> kandidat pertama
            return candidates[0], DEFAULT_CRITIQUE
        # mayoritas suara; seri antara pemenang -> index terkecil (deterministik)
        top = max(votes.values())
        best = min(idx for idx, n in votes.items() if n == top)
        return candidates[best], critiques.get(best, DEFAULT_CRITIQUE)

    async def _vote_single(
        self, messages: list[dict[str, Any]], chain: list[str], candidates: list[GotCandidate]
    ) -> tuple[int, str]:
        """Satu hakim: return (chosen_index valid, critique)."""
        try:
            result = await self.structured.generate(
                VoteDecision,
                messages,
                chain=chain,
                lane=Lane.CONTROL.value,
            )
        except StructuredOutputError as exc:
            logger.warning("got_decompose: vote gagal diparse; fallback kandidat 1: %s", exc)
            return 0, DEFAULT_CRITIQUE
        decision = result.value
        if not 0 <= decision.chosen_index < len(candidates):
            logger.warning(
                "got_decompose: vote chosen_index=%d di luar jangkauan; fallback kandidat 1.",
                decision.chosen_index,
            )
            return 0, DEFAULT_CRITIQUE
        return decision.chosen_index, decision.critique

    @staticmethod
    def _candidate_digest(candidates: list[GotCandidate]) -> str:
        """Ringkasan kandidat untuk prompt voting: judul node + jumlah edge + alasan."""
        lines: list[str] = []
        for idx, candidate in enumerate(candidates):
            titles = "; ".join(node.title for node in candidate.nodes)
            lines.append(
                f"[KANDIDAT {idx}] {len(candidate.nodes)} node,"
                f" {len(candidate.edges)} edge — {titles}\n"
                f"  alasan: {candidate.rationale}"
            )
        return "\n".join(lines)


__all__ = [
    "DEFAULT_CRITIQUE",
    "GOT_CANDIDATES",
    "PERSPECTIVES",
    "GotCandidate",
    "GotDecompose",
    "GotPlan",
    "NodeDraft",
    "VoteDecision",
]
