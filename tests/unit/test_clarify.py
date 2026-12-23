"""tests/unit/test_clarify.py — test core.orchestrator.clarify (offline).

100% offline: NimEngine lewat fixture ``make_nim`` (httpx.MockTransport);
handler berurutan memakai closure ber-state. Tidak ada panggilan API sungguhan.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.contracts import Budget, Deliverable, DeliverableKind, MissionSpec
from core.orchestrator.clarify import (
    CLARIFY_MAX_ROUNDS,
    Clarify,
    ClarifyOutcome,
)
from core.orchestrator.intake import PlanningError
from core.structured_output import StructuredOutput
from tests.conftest import build_sse

QUESTIONS_R1 = {"questions": ["framework apa?", "target platform?"]}
ANSWERS_R1 = {"answers": ["asumsi: pygame", "asumsi: desktop"]}
FOLLOW_UP_NONE = {"need_more": False, "questions": []}
FOLLOW_UP_MORE = {"need_more": True, "questions": ["butuh aset 2D khusus?"]}
ANSWERS_R2 = {"answers": ["asumsi: sprite generik dulu"]}


# ------------------------------------------------------------------ fixture


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan gap jitter antar-panggilan agar test cepat."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def seq_handler(
    responses: list[str],
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler MockTransport berurutan: panggilan ke-n membalas responses[n-1]
    (elemen terakhir diulang). state['calls'] = jumlah panggilan,
    state['requests'] = daftar payload request."""
    state: dict[str, Any] = {"calls": 0, "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["requests"].append(json.loads(request.content))
        return httpx.Response(
            200,
            text=build_sse(responses[min(state["calls"], len(responses)) - 1]),
            headers={"content-type": "text/event-stream"},
        )

    return handler, state


def make_spec() -> MissionSpec:
    """MissionSpec dasar untuk clarify."""
    return MissionSpec(
        mission_id="mission_tes",
        goal_verbatim="buat game puzzle",
        deliverables=[
            Deliverable(kind=DeliverableKind.CODE, acceptance=["kode lolos pytest"])
        ],
        assumptions=["engine belum ditentukan"],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=64),
    )


# --------------------------------------------------------------------- test


async def test_round0_resolved_when_no_questions(make_nim, fast_gap: Settings) -> None:
    """Pertanyaan kosong -> resolved ronde-0, spec tidak berubah."""
    handler, state = seq_handler([json.dumps({"questions": []})])
    engine = make_nim(handler)
    clarify = Clarify(fast_gap, StructuredOutput(engine, fast_gap))
    spec = make_spec()

    outcome = await clarify.run("buat game puzzle", spec)

    assert isinstance(outcome, ClarifyOutcome)
    assert outcome.resolved is True
    assert outcome.rounds == 0
    assert outcome.questions == []
    assert outcome.answers == []
    assert outcome.spec == spec  # asumsi tidak ditambah
    assert state["calls"] == 1  # hanya panggilan pertanyaan ronde-1


async def test_round1_with_injected_answer_provider(
    make_nim, fast_gap: Settings
) -> None:
    """answer_provider ter-inject: jawaban manual, asumsi bertambah Q-A,
    tanpa panggilan LLM self-answer."""
    handler, state = seq_handler(
        [json.dumps(QUESTIONS_R1), json.dumps(FOLLOW_UP_NONE)]
    )
    engine = make_nim(handler)
    provided: list[list[str]] = []

    async def provider(questions: list[str]) -> list[str]:
        provided.append(questions)
        return ["pygame", "desktop"]

    clarify = Clarify(
        fast_gap, StructuredOutput(engine, fast_gap), answer_provider=provider
    )
    spec = make_spec()

    outcome = await clarify.run("buat game puzzle", spec)

    assert provided == [QUESTIONS_R1["questions"]]  # provider menerima pertanyaan
    assert outcome.resolved is True
    assert outcome.rounds == 1
    assert outcome.questions == QUESTIONS_R1["questions"]
    assert outcome.answers == ["pygame", "desktop"]
    # asumsi lama dipertahankan + pasangan Q-A baru bergaya "Q: ... — A: ..."
    assert outcome.spec.assumptions == [
        "engine belum ditentukan",
        "Q: framework apa? — A: pygame",
        "Q: target platform? — A: desktop",
    ]
    assert outcome.spec.mission_id == spec.mission_id
    assert spec.assumptions == ["engine belum ditentukan"]  # spec asli tak diubah
    assert state["calls"] == 2  # pertanyaan + follow-up (tanpa self-answer)


async def test_self_answer_path_resolves_in_one_round(
    make_nim, fast_gap: Settings
) -> None:
    """Tanpa provider: LLM menjawab pertanyaannya sendiri (sebagai asumsi)."""
    handler, state = seq_handler(
        [
            json.dumps(QUESTIONS_R1),
            json.dumps(ANSWERS_R1),
            json.dumps(FOLLOW_UP_NONE),
        ]
    )
    engine = make_nim(handler)
    clarify = Clarify(fast_gap, StructuredOutput(engine, fast_gap))
    spec = make_spec()

    outcome = await clarify.run("buat game puzzle", spec)

    assert outcome.resolved is True
    assert outcome.rounds == 1
    assert outcome.rounds <= CLARIFY_MAX_ROUNDS
    assert outcome.spec.assumptions == [
        "engine belum ditentukan",
        "Q: framework apa? — A: asumsi: pygame",
        "Q: target platform? — A: asumsi: desktop",
    ]
    assert state["calls"] == 3  # pertanyaan + self-answer + follow-up


async def test_max_two_rounds_even_if_llm_keeps_asking(
    make_nim, fast_gap: Settings
) -> None:
    """LLM selalu minta pertanyaan lagi -> ronde terhenti di CLARIFY_MAX_ROUNDS
    (tidak ada panggilan lanjutan setelah ronde ke-2)."""
    handler, state = seq_handler(
        [
            json.dumps(QUESTIONS_R1),
            json.dumps(ANSWERS_R1),
            json.dumps(FOLLOW_UP_MORE),
            json.dumps(ANSWERS_R2),
        ]
    )
    engine = make_nim(handler)
    clarify = Clarify(fast_gap, StructuredOutput(engine, fast_gap))
    spec = make_spec()

    outcome = await clarify.run("buat game puzzle", spec)

    assert outcome.resolved is True
    assert outcome.rounds == CLARIFY_MAX_ROUNDS == 2
    assert state["calls"] == 4  # 2 ronde Q-A + 1 cek follow-up, tidak lebih
    assert outcome.questions == QUESTIONS_R1["questions"] + FOLLOW_UP_MORE["questions"]
    assert outcome.answers == ANSWERS_R1["answers"] + ANSWERS_R2["answers"]
    assert outcome.spec.assumptions == [
        "engine belum ditentukan",
        "Q: framework apa? — A: asumsi: pygame",
        "Q: target platform? — A: asumsi: desktop",
        "Q: butuh aset 2D khusus? — A: asumsi: sprite generik dulu",
    ]


async def test_follow_up_without_questions_stops_at_round_one(
    make_nim, fast_gap: Settings
) -> None:
    """need_more=True tetapi questions kosong -> tidak ada ronde-2."""
    handler, state = seq_handler(
        [
            json.dumps(QUESTIONS_R1),
            json.dumps(ANSWERS_R1),
            json.dumps({"need_more": True, "questions": []}),
        ]
    )
    engine = make_nim(handler)
    clarify = Clarify(fast_gap, StructuredOutput(engine, fast_gap))

    outcome = await clarify.run("buat game puzzle", make_spec())

    assert outcome.resolved is True
    assert outcome.rounds == 1
    assert state["calls"] == 3


async def test_all_models_failed_raises_planning_error(
    make_nim, fast_gap: Settings
) -> None:
    """Semua key/model mati (401 terus) -> AllModelsFailed -> PlanningError."""

    def deny_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    engine = make_nim(deny_handler)
    clarify = Clarify(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await clarify.run("buat game puzzle", make_spec())

    assert excinfo.value.reason.startswith("clarify gagal")
