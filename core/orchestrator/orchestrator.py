"""orchestrator — pipeline perencanaan 6 tahap (ROADMAP Fase 2).

Intake -> Clarify -> GoT -> Critique/Vote -> Emit DAG -> Budget & Dispatch:

  1. Intake.parse(raw_goal)               -> MissionSpec + asumsi + budget_tokens;
  2. Clarify.run(raw_goal, spec)          -> spec final (hasil klarifikasi user);
  3. GotDecompose.decompose(spec)         -> kandidat DAG (GoT multi-cabang);
  4. GotDecompose.vote(candidates, spec)  -> urutan coba [terpilih, lainnya...];
  5. validasi berurutan per kandidat (row palsu, tanpa tulis DB): kandidat valid
     pertama dipilih; semua gagal -> decompose ulang (maks DECOMPOSE_ROUNDS
     ronde) -> masih gagal -> PlanningError("tidak ada kandidat valid");
  6. Emit DAG: create_mission + create_node + add_edge (repo, atomik per baris),
     lalu validasi ULANG dengan node DB asli (ok wajib);
  7. Budget & Dispatch: scheduler.enqueue_ready + checkpoint sesi + event
     'mission_planned' -> PlanOutcome.

Komponen intake/clarify/dag_validate adalah milik W2-a1 dan di-import LAZY di
method factory default (modul tersebut bisa belum ada selama pengembangan
paralel). Test menyuntikkan komponen palsu sehingga jalur default tidak pernah
dieksekusi di unit test modul ini; integrasi penuh dilakukan integrator.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import logging
from typing import Any

from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import MissionSpec
from core.ids import new_id
from core.nimmesh import NimEngine
from core.nimmesh.ensembles import classify_complexity
from core.orchestrator.got_decompose import GotCandidate, GotDecompose
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.structured_output import StructuredOutput
from core.swarm.scheduler import Scheduler

DECOMPOSE_ROUNDS = 2  # konstanta: maks ronde decompose+vote (ronde awal + 1 ulang)

logger = logging.getLogger(__name__)


class PlanOutcome(BaseModel):
    """Hasil plan(): misi ter-materialisasi + metrik perencanaan.

    candidates_considered: jumlah kandidat yang dicoba ke validator,
    kumulatif lintas ronde decompose. est_tokens: jumlah est.tokens node
    kandidat terpilih. complexity (w6.1): hasil classify_complexity —
    dipakai worker untuk kebijakan test-time-compute (n_samples/moa).
    """

    mission_id: str
    node_ids: list[str]
    node_count: int
    est_tokens: int
    candidates_considered: int
    validation_ok: bool
    warnings: list[str] = []
    assumptions: list[str] = []
    complexity: str = "medium"


class _PlanningErrorFallback(Exception):
    """PlanningError lokal — HANYA untuk jendela paralel sebelum intake.py ada.

    Integrator: setelah core/orchestrator/intake.py (W2-a1) tersedia,
    _planning_error_cls() otomatis memakai intake.PlanningError yang asli
    dan kelas ini tidak terpakai lagi.
    """


def _planning_error_cls() -> type[Exception]:
    """Kelas PlanningError: lazy dari core.orchestrator.intake (W2-a1).

    Bila modul intake belum ada (pengembangan paralel), pakai fallback lokal;
    bila modul ada tapi rusak, error import diteruskan (bug tidak ditelan).
    """
    if importlib.util.find_spec("core.orchestrator.intake") is None:
        return _PlanningErrorFallback
    from core.orchestrator.intake import PlanningError

    return PlanningError


async def _await_maybe(value: Any) -> Any:
    """Tunggu nilai bila awaitable — komponen injeksi boleh sync maupun async."""
    if inspect.isawaitable(value):
        return await value
    return value


def candidate_to_rows(candidate: GotCandidate) -> list[dict[str, Any]]:
    """Materialisasi kandidat murni menjadi dict row palsu untuk validator.

    Row memakai key kandidat sebagai 'id' (belum ID DB) — bentuk kolomnya
    mengikuti baris dag_nodes hasil decode (kontrak validate() W2-a1).
    """
    return [
        {
            "id": node.key,
            "node_type": node.node_type.value,
            "title": node.title,
            "acceptance_criteria": list(node.acceptance),
            "est_cost": node.est.model_dump(),
        }
        for node in candidate.nodes
    ]


def _clarify_context(clarify_outcome: Any) -> str:
    """Konteks tambahan untuk decompose: tanya-jawab hasil klarifikasi (bila ada)."""
    questions = list(getattr(clarify_outcome, "questions", None) or [])
    answers = list(getattr(clarify_outcome, "answers", None) or [])
    if not answers:
        return ""
    qa = "; ".join(
        f"Q: {q} A: {a}" for q, a in zip(questions, answers, strict=False)
    )
    return f"Klarifikasi user: {qa}"


class Orchestrator:
    """Pipeline perencanaan 6 tahap; semua komponen bisa di-inject (DI)."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        engine: NimEngine,
        *,
        intake: Any | None = None,
        clarify: Any | None = None,
        decomposer: Any | None = None,
        validator: Any | None = None,
        scheduler: Scheduler | None = None,
        dag: DagRepo | None = None,
        checkpoint: CheckpointRepo | None = None,
        structured: StructuredOutput | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.engine = engine
        # Default dari modul yang SUDAH ada boleh dibuat eager di sini.
        self.structured = structured if structured is not None else StructuredOutput(
            engine, settings
        )
        self.dag = dag if dag is not None else DagRepo(db)
        self.scheduler = scheduler if scheduler is not None else Scheduler(
            settings, db, events
        )
        self.checkpoint = checkpoint if checkpoint is not None else CheckpointRepo(db)
        # Komponen W2-a1: None -> diselesaikan LAZY saat plan() pertama.
        self.intake = intake
        self.clarify = clarify
        self.decomposer = decomposer
        self.validator = validator

    # ------------------------------------------------- factory default (lazy)

    def _default_intake(self) -> Any:
        """Intake default — lazy import modul W2-a1 (belum tentu ada)."""
        from core.orchestrator.intake import Intake

        return Intake(self.settings, self.structured)

    def _default_clarify(self) -> Any:
        """Clarify default — lazy import modul W2-a1 (belum tentu ada)."""
        from core.orchestrator.clarify import Clarify

        return Clarify(self.settings, self.structured)

    def _default_decomposer(self) -> GotDecompose:
        """Decomposer default: GoT milik modul ini (tanpa dependensi W2-a1)."""
        return GotDecompose(self.settings, self.structured)

    def _default_validator(self) -> Any:
        """DagValidator default — lazy import modul W2-a1 (belum tentu ada)."""
        from core.orchestrator.dag_validate import DagValidator

        return DagValidator(self.settings)

    def _resolve_defaults(self) -> None:
        """Isi komponen yang belum di-inject (factory lazy, di-cache di self)."""
        if self.intake is None:
            self.intake = self._default_intake()
        if self.clarify is None:
            self.clarify = self._default_clarify()
        if self.decomposer is None:
            self.decomposer = self._default_decomposer()
        if self.validator is None:
            self.validator = self._default_validator()

    # ------------------------------------------------------------------ plan

    async def plan(self, raw_goal: str, *, session_id: str | None = None) -> PlanOutcome:
        """Rencanakan satu misi dari goal mentah; return PlanOutcome.

        Raise PlanningError (dari intake, lazy) bila tidak ada kandidat valid
        setelah DECOMPOSE_ROUNDS ronde, atau bila validasi ulang DAG DB gagal.
        """
        self._resolve_defaults()
        # Pasca-kondisi _resolve_defaults: semua komponen terpasang (mypy tidak
        # bisa melihat pengisian lewat pemanggilan metode).
        assert self.intake is not None
        assert self.clarify is not None
        assert self.decomposer is not None
        assert self.validator is not None

        # Tahap 1 — Intake: goal mentah -> MissionSpec + asumsi + budget.
        intake_result = await _await_maybe(self.intake.parse(raw_goal))
        spec: MissionSpec = intake_result.spec
        assumptions = list(intake_result.assumptions)
        budget_tokens = int(intake_result.budget_tokens)

        # Tahap 2 — Clarify: klarifikasi user -> spec final.
        clarify_outcome = await _await_maybe(self.clarify.run(raw_goal, spec))
        spec = clarify_outcome.spec

        # Tahap 2b — w6.1 complexity routing: klasifikasi kompleksitas misi
        # via chain router (decision-8b); disimpan ke missions.complexity
        # (migrasi 003) dan dipakai worker memilih kebijakan ensemble.
        complexity = "medium"
        if self.settings.ensembles.enabled and self.settings.ensembles.complexity_gate:
            verdict = await classify_complexity(self.structured, raw_goal)
            complexity = verdict.complexity
            await self.events.alog(
                "complexity_classified",
                "info",
                {"complexity": complexity, "reason": verdict.reason[:200]},
            )

        # Tahap 3-5 — GoT decompose + vote + validasi berurutan per kandidat.
        context = _clarify_context(clarify_outcome)
        considered = 0
        chosen: GotCandidate | None = None
        chosen_warnings: list[str] = []
        for round_no in range(1, DECOMPOSE_ROUNDS + 1):
            candidates = await _await_maybe(
                self.decomposer.decompose(spec, context=context)
            )
            if not candidates:
                logger.warning("plan: ronde %d tanpa kandidat sama sekali.", round_no)
                continue
            # Tahap 4 — vote: kandidat terpilih dicoba lebih dulu.
            picked, _critique = await _await_maybe(
                self.decomposer.vote(candidates, spec)
            )
            ordered = [picked, *(c for c in candidates if c != picked)]
            for candidate in ordered:
                considered += 1
                verdict = await _await_maybe(
                    self.validator.validate(
                        nodes=candidate_to_rows(candidate),
                        edges=[(src, dst) for src, dst in candidate.edges],
                        budget_tokens=budget_tokens,
                    )
                )
                if verdict.ok:
                    chosen = candidate
                    chosen_warnings = list(verdict.warnings)
                    break
            if chosen is not None:
                break
            logger.warning(
                "plan: ronde %d: %d kandidat tidak ada yang valid.", round_no, len(candidates)
            )
        if chosen is None:
            raise _planning_error_cls()("tidak ada kandidat valid")

        est_tokens = sum(node.est.tokens for node in chosen.nodes)

        # Tahap 6 — Emit DAG: materialisasi misi + node + edge (tulisan via repo).
        mission_id, node_ids = await asyncio.to_thread(
            self._materialize, raw_goal, spec, budget_tokens, session_id, chosen,
            complexity,
        )

        # Tahap 7 — validasi ulang dengan node DB ASLI (hasil wajib ok).
        final_nodes = await asyncio.to_thread(self.dag.nodes_by_mission, mission_id)
        final_edges = await asyncio.to_thread(self._mission_edges, mission_id)
        final = await _await_maybe(
            self.validator.validate(
                nodes=final_nodes, edges=final_edges, budget_tokens=budget_tokens
            )
        )
        if not final.ok:
            raise _planning_error_cls()(f"validasi ulang DAG DB gagal: {final.errors}")

        # Tahap 8 — Budget & Dispatch: node ready masuk antrean lane.
        await asyncio.to_thread(self.scheduler.enqueue_ready, mission_id)

        # Tahap 9 — checkpoint sesi (crash-recovery mengenali misi terencana).
        await asyncio.to_thread(
            self.checkpoint.write,
            "session",
            mission_id,
            None,
            {"stage": "planned", "raw_goal": raw_goal},
        )

        # Tahap 10 — event observability.
        await self.events.alog(
            "mission_planned",
            "info",
            {"mission_id": mission_id, "nodes": len(node_ids), "est_tokens": est_tokens},
        )

        return PlanOutcome(
            mission_id=mission_id,
            node_ids=node_ids,
            node_count=len(node_ids),
            est_tokens=est_tokens,
            candidates_considered=considered,
            validation_ok=bool(final.ok),
            warnings=[*chosen_warnings, *list(final.warnings)],
            assumptions=assumptions,
            complexity=complexity,
        )

    # ------------------------------------------------------------- helpers

    def _materialize(
        self,
        raw_goal: str,
        spec: MissionSpec,
        budget_tokens: int,
        session_id: str | None,
        chosen: GotCandidate,
        complexity: str = "medium",
    ) -> tuple[str, list[str]]:
        """Sinkron (dipanggil via asyncio.to_thread): tulis missions + DAG ke DB.

        create_mission mensinkronkan spec.mission_id ke PK baris — semua ID
        node/edge/checkpoint berikutnya memakai mission_id hasil sinkronisasi.
        """
        mission_id = self.dag.create_mission(
            raw_goal, spec, budget_tokens, session_id or new_id("sess_"),
            complexity=complexity,
        )
        key_to_id: dict[str, str] = {}
        node_ids: list[str] = []
        for node in chosen.nodes:
            node_id = self.dag.create_node(
                mission_id,
                node.node_type,
                node.title,
                list(node.acceptance),
                node.est,
                list(node.skill_refs) if node.skill_refs else None,
            )
            key_to_id[node.key] = node_id
            node_ids.append(node_id)
        for src, dst in chosen.edges:
            self.dag.add_edge(mission_id, key_to_id[src], key_to_id[dst])
        return mission_id, node_ids

    def _mission_edges(self, mission_id: str) -> list[tuple[str, str]]:
        """Daftar edge misi dari DB: [(src_node, dst_node), ...]."""
        rows = self.db.query_all(
            "SELECT src_node, dst_node FROM dag_edges WHERE mission_id=?", (mission_id,)
        )
        return [(str(r["src_node"]), str(r["dst_node"])) for r in rows]


__all__ = [
    "DECOMPOSE_ROUNDS",
    "Orchestrator",
    "PlanOutcome",
    "candidate_to_rows",
]
