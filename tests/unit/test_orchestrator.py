"""Unit test core/orchestrator/orchestrator.py — pipeline plan() 6 tahap.

Semua komponen intake/clarify/decomposer/validator adalah FAKE yang di-inject
(mengikuti kontrak W2-a1); test TIDAK mengimport modul W2-a1 sama sekali —
integrasi penuh dilakukan integrator. Hanya DB SQLite tmp yang dipakai.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
)
from core.ids import new_id
from core.orchestrator.got_decompose import GotCandidate, NodeDraft
from core.orchestrator.orchestrator import (
    DECOMPOSE_ROUNDS,
    Orchestrator,
    _planning_error_cls,
)
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo

RAW_GOAL = "buat tower-defense mini"


# ------------------------------------------- fake komponen (kontrak W2-a1)


class FakeIntakeResult(BaseModel):
    """Kontrak intake: spec + assumptions + budget_tokens."""

    spec: MissionSpec
    assumptions: list[str] = []
    budget_tokens: int = 0


class FakeIntake:
    def __init__(self, spec: MissionSpec, assumptions: list[str], budget: int) -> None:
        self.spec, self.assumptions, self.budget_tokens = spec, assumptions, budget
        self.raw_goals: list[str] = []

    async def parse(self, raw_goal: str) -> FakeIntakeResult:
        self.raw_goals.append(raw_goal)
        return FakeIntakeResult(
            spec=self.spec, assumptions=self.assumptions, budget_tokens=self.budget_tokens
        )


class FakeClarifyOutcome(BaseModel):
    """Kontrak clarify: resolved/rounds/questions/answers + spec final."""

    resolved: bool = True
    rounds: int = 0
    questions: list[str] = []
    answers: list[str] = []
    spec: MissionSpec


class FakeClarify:
    def __init__(self) -> None:
        self.calls: list[tuple[str, MissionSpec]] = []

    async def run(self, raw_goal: str, spec: MissionSpec) -> FakeClarifyOutcome:
        self.calls.append((raw_goal, spec))
        return FakeClarifyOutcome(spec=spec)  # spec intake == spec final


class FakeValidationResult(BaseModel):
    """Kontrak dag_validate: ok/errors/warnings/est_tokens_total."""

    ok: bool
    errors: list[str] = []
    warnings: list[str] = []
    est_tokens_total: int = 0


def _is_acyclic(nodes: list[dict[str, Any]], edges: list[tuple[str, str]]) -> bool:
    """Deteksi siklus sederhana (Kahn) — pengganti DagValidator W2-a1 di test."""
    ids = [str(n["id"]) for n in nodes]
    if not ids:
        return True
    indeg = {i: 0 for i in ids}
    adj: dict[str, list[str]] = {i: [] for i in ids}
    for src, dst in edges:
        if src in adj and dst in indeg:
            adj[src].append(dst)
            indeg[dst] += 1
    frontier = [i for i in ids if indeg[i] == 0]
    visited = 0
    while frontier:
        cur = frontier.pop()
        visited += 1
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                frontier.append(nxt)
    return visited == len(ids)


class FakeValidator:
    """Validator palsu: kandidat bersiklus ditolak, lainnya lolos."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def validate(
        self,
        *,
        nodes: list[dict[str, Any]],
        edges: list[tuple[str, str]],
        budget_tokens: int,
    ) -> FakeValidationResult:
        self.calls.append(
            {"nodes": [dict(n) for n in nodes], "edges": list(edges),
             "budget_tokens": budget_tokens}
        )
        ok = _is_acyclic(nodes, edges)
        est = sum(int((n.get("est_cost") or {}).get("tokens") or 0) for n in nodes)
        return FakeValidationResult(
            ok=ok, errors=[] if ok else ["E-DAG-01: siklus terdeteksi"],
            warnings=[], est_tokens_total=est,
        )


class FakeDecomposer:
    """Decomposer palsu: daftar kandidat per ronde; vote memilih `pick_index`."""

    def __init__(self, rounds: list[list[GotCandidate]], *, pick_index: int = 0) -> None:
        self._rounds = list(rounds)
        self.pick_index = pick_index
        self.decompose_calls = 0
        self.vote_calls = 0
        self.contexts: list[str] = []

    async def decompose(self, spec: MissionSpec, *, context: str = "") -> list[GotCandidate]:
        idx = min(self.decompose_calls, len(self._rounds) - 1)
        self.decompose_calls += 1
        self.contexts.append(context)
        return list(self._rounds[idx])

    async def vote(
        self, candidates: list[GotCandidate], spec: MissionSpec
    ) -> tuple[GotCandidate, str]:
        self.vote_calls += 1
        return candidates[min(self.pick_index, len(candidates) - 1)], "vote palsu"


# ------------------------------------------------------------ data builder


def make_spec() -> MissionSpec:
    """MissionSpec hasil intake palsu (mission_id intake disinkronkan repo)."""
    return MissionSpec(
        mission_id="mission_intake",
        goal_verbatim=RAW_GOAL,
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["6 menara"])],
        assumptions=["asumsi-intake"],
        budget=Budget(tokens=1000, wall_clock_s=600, disk_mb=100),
    )


def draft(key: str, node_type: NodeType, title: str, tokens: int) -> NodeDraft:
    return NodeDraft(
        key=key, node_type=node_type, title=title,
        acceptance=["lolos"], est=EstCost(tokens=tokens),
    )


def bad_candidate() -> GotCandidate:
    """Kandidat bermasalah: siklus a -> b -> c -> a."""
    return GotCandidate(
        nodes=[draft("a", NodeType.RESEARCH, "riset-a", 10),
               draft("b", NodeType.CODE, "kode-b", 20),
               draft("c", NodeType.QA, "qa-c", 30)],
        edges=[("a", "b"), ("b", "c"), ("c", "a")],
        rationale="siklus",
    )


def good_candidate() -> GotCandidate:
    """Kandidat sehat: n1 -> n2 -> n3 (est.tokens total 350)."""
    return GotCandidate(
        nodes=[draft("n1", NodeType.RESEARCH, "riset", 100),
               draft("n2", NodeType.CODE, "kode", 200),
               draft("n3", NodeType.QA, "uji", 50)],
        edges=[("n1", "n2"), ("n2", "n3")],
        rationale="sehat",
    )


def make_orchestrator(
    db: Database, settings: Settings, events: EventsRepo, fake_nim: Any,
    *, decomposer: FakeDecomposer, validator: FakeValidator | None = None,
) -> Orchestrator:
    """Orchestrator dengan SEMUA komponen W2-a1 diganti fake (ter-inject)."""
    return Orchestrator(
        settings, db, events, fake_nim,
        intake=FakeIntake(make_spec(), ["asumsi-intake"], 1000),
        clarify=FakeClarify(),
        decomposer=decomposer,
        validator=validator if validator is not None else FakeValidator(),
    )


# ------------------------------------------------------------------- test


async def test_plan_full_pipeline_materializes_and_dispatches(
    db, settings, events, fake_nim
) -> None:
    """plan() penuh: misi+node+edge di DB, kandidat siklus dilewati
    (candidates_considered == 2), node ready ter-enqueue, checkpoint + event ada."""
    decomposer = FakeDecomposer([[bad_candidate(), good_candidate()]])
    validator = FakeValidator()
    orch = make_orchestrator(db, settings, events, fake_nim,
                             decomposer=decomposer, validator=validator)

    outcome = await orch.plan(RAW_GOAL, session_id="sess_abc")

    # --- misi di DB; spec.mission_id tersinkron dengan PK baris.
    dag = DagRepo(db)
    mission = dag.get_mission(outcome.mission_id)
    assert mission is not None
    assert mission["raw_input"] == RAW_GOAL
    assert mission["session_id"] == "sess_abc"
    assert mission["budget_tokens"] == 1000
    assert mission["mission_spec"]["mission_id"] == outcome.mission_id
    assert mission["mission_spec"]["goal_verbatim"] == RAW_GOAL

    # --- node DAG di DB: 3 node kandidat sehat, est_cost + acceptance terisi.
    nodes = dag.nodes_by_mission(outcome.mission_id)
    assert outcome.node_count == 3
    assert outcome.node_ids == [str(n["id"]) for n in nodes]
    assert [str(n["title"]) for n in nodes] == ["riset", "kode", "uji"]
    assert all(n["acceptance_criteria"] == ["lolos"] for n in nodes)
    assert [n["est_cost"]["tokens"] for n in nodes] == [100, 200, 50]
    assert dag.is_acyclic(outcome.mission_id)

    # --- edge diterjemahkan dari key kandidat ke node_id DB.
    edges = db.query_all(
        "SELECT src_node, dst_node FROM dag_edges WHERE mission_id=?",
        (outcome.mission_id,),
    )
    assert {(str(e["src_node"]), str(e["dst_node"])) for e in edges} == {
        (outcome.node_ids[0], outcome.node_ids[1]),
        (outcome.node_ids[1], outcome.node_ids[2]),
    }

    # --- kandidat siklus dicoba lalu dilewati; kandidat sehat dipilih.
    assert outcome.candidates_considered == 2
    assert outcome.est_tokens == 350  # jumlah est.tokens kandidat terpilih
    assert outcome.validation_ok is True
    assert outcome.assumptions == ["asumsi-intake"]
    assert outcome.warnings == []
    # 2 validasi kandidat (row palsu ber-key) + 1 validasi ulang node DB asli.
    assert len(validator.calls) == 3
    assert [str(n["id"]) for n in validator.calls[0]["nodes"]] == ["a", "b", "c"]
    assert all(str(n["id"]).startswith("node") for n in validator.calls[2]["nodes"])
    assert validator.calls[2]["budget_tokens"] == 1000
    assert set(validator.calls[2]["edges"]) == {
        (outcome.node_ids[0], outcome.node_ids[1]),
        (outcome.node_ids[1], outcome.node_ids[2]),
    }

    # --- dispatch: akar DAG (n1) ready dan ter-enqueue ke lane worker_chat.
    assert QueueRepo(db).depth_by_lane() == {"worker_chat": 1}
    assert str(dag.get_node(outcome.node_ids[0])["state"]) == "ready"
    assert str(dag.get_node(outcome.node_ids[1])["state"]) == "pending"

    # --- checkpoint sesi ada dengan stage 'planned'.
    ckpt = CheckpointRepo(db).latest("session")
    assert ckpt is not None
    assert ckpt["mission_id"] == outcome.mission_id
    assert ckpt["state_json"] == {"stage": "planned", "raw_goal": RAW_GOAL}

    # --- event mission_planned tercatat dengan payload lengkap.
    logged = events.recent(kind="mission_planned")
    assert len(logged) == 1
    assert json.loads(logged[0]["payload"]) == {
        "mission_id": outcome.mission_id, "nodes": 3, "est_tokens": 350,
    }

    # --- komponen tersambung benar: intake/clarify terpanggil sekali.
    assert orch.intake.raw_goals == [RAW_GOAL]
    assert orch.clarify.calls[0][0] == RAW_GOAL
    assert decomposer.vote_calls == 1


async def test_plan_tries_voted_candidate_first(db, settings, events, fake_nim) -> None:
    """Urutan coba mengikuti vote: kandidat terpilih (buruk) dicoba dulu,
    kandidat lain menyusul — misi tetap termaterialisasi dari kandidat sehat."""
    decomposer = FakeDecomposer([[good_candidate(), bad_candidate()]], pick_index=1)
    orch = make_orchestrator(db, settings, events, fake_nim, decomposer=decomposer)

    outcome = await orch.plan(RAW_GOAL)

    assert decomposer.vote_calls == 1
    assert outcome.candidates_considered == 2  # buruk dulu, lalu sehat
    nodes = DagRepo(db).nodes_by_mission(outcome.mission_id)
    assert [str(n["title"]) for n in nodes] == ["riset", "kode", "uji"]


async def test_plan_redecomposes_once_then_succeeds(db, settings, events, fake_nim) -> None:
    """Ronde-1 semua gagal -> decompose ulang SEKALI (DECOMPOSE_ROUNDS) -> lolos."""
    decomposer = FakeDecomposer([[bad_candidate()], [good_candidate()]])
    orch = make_orchestrator(db, settings, events, fake_nim, decomposer=decomposer)

    outcome = await orch.plan(RAW_GOAL)

    assert decomposer.decompose_calls == 2  # ronde awal + 1 ronde ulang
    assert decomposer.vote_calls == 2
    assert outcome.candidates_considered == 2  # 1 gagal ronde-1 + 1 lolos ronde-2
    assert outcome.node_count == 3
    assert DagRepo(db).is_acyclic(outcome.mission_id)


async def test_plan_no_valid_candidate_raises_planning_error(
    db, settings, events, fake_nim
) -> None:
    """Semua kandidat gagal di SEMUA ronde -> PlanningError; DB tetap bersih."""
    decomposer = FakeDecomposer([[bad_candidate()]])
    orch = make_orchestrator(db, settings, events, fake_nim, decomposer=decomposer)

    with pytest.raises(_planning_error_cls(), match="tidak ada kandidat valid"):
        await orch.plan("misi mustahil")

    assert decomposer.decompose_calls == DECOMPOSE_ROUNDS
    assert DagRepo(db).missions_inflight() == []
    assert events.recent(kind="mission_planned") == []
    assert CheckpointRepo(db).latest("session") is None


async def test_plan_generates_session_id_when_missing(db, settings, events, fake_nim) -> None:
    """session_id None -> misi dibuat dengan session id baru berprefiks 'sess_'."""
    decomposer = FakeDecomposer([[good_candidate()]])
    orch = make_orchestrator(db, settings, events, fake_nim, decomposer=decomposer)

    outcome = await orch.plan(RAW_GOAL)

    mission = DagRepo(db).get_mission(outcome.mission_id)
    assert mission is not None
    session = str(mission["session_id"])
    assert session.startswith("sess_")
    assert len(session) == len(new_id("sess_"))  # prefiks + ULID 26 char


async def test_plan_passes_clarify_answers_as_context(db, settings, events, fake_nim) -> None:
    """Jawaban klarifikasi user diteruskan sebagai konteks decompose."""

    class ClarifyWithAnswers(FakeClarify):
        async def run(self, raw_goal: str, spec: MissionSpec) -> FakeClarifyOutcome:
            self.calls.append((raw_goal, spec))
            return FakeClarifyOutcome(
                questions=["berapa menara?"], answers=["5 menara"], spec=spec
            )

    decomposer = FakeDecomposer([[good_candidate()]])
    orch = Orchestrator(
        settings, db, events, fake_nim,
        intake=FakeIntake(make_spec(), [], 1000),
        clarify=ClarifyWithAnswers(),
        decomposer=decomposer,
        validator=FakeValidator(),
    )

    await orch.plan(RAW_GOAL)

    assert decomposer.contexts == ["Klarifikasi user: Q: berapa menara? A: 5 menara"]
