"""tests/unit/test_intake.py — test core.orchestrator.intake (offline).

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
from core.contracts import DeliverableKind, MissionSpec
from core.orchestrator.intake import Intake, IntakePlan, PlanningError
from core.structured_output import StructuredOutput
from tests.conftest import build_sse

VALID_PLAN: dict[str, Any] = {
    "goal_verbatim": "buat game puzzle 2D sederhana",
    "deliverables": [
        {"kind": "code", "acceptance": ["kode lolos pytest", "game playable"]},
        {"kind": "asset_2d", "acceptance": ["sprite 1024x1024 PNG"]},
    ],
    "assumptions": ["engine: pygame", "target: desktop"],
    "budget": {"tokens": 50_000, "wall_clock_s": 3_600, "disk_mb": 512},
    "constraints": ["semua proses offline"],
}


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
        idx = min(state["calls"], len(responses)) - 1
        return httpx.Response(
            200,
            text=build_sse(responses[idx]),
            headers={"content-type": "text/event-stream"},
        )

    return handler, state


# --------------------------------------------------------------------- test


async def test_parse_success_produces_valid_mission_spec(
    make_nim, fast_gap: Settings
) -> None:
    """Parse sukses: MissionSpec valid, mission_id baru, budget_tokens terisi."""
    handler, state = seq_handler([json.dumps(VALID_PLAN)])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)
    intake = Intake(fast_gap, structured)

    result = await intake.parse("buat game puzzle 2D sederhana")

    assert state["calls"] == 1  # sukses percobaan pertama
    assert isinstance(result.spec, MissionSpec)
    assert result.spec.mission_id.startswith("mission_")
    assert result.spec.goal_verbatim == VALID_PLAN["goal_verbatim"]
    assert [d.kind for d in result.spec.deliverables] == [
        DeliverableKind.CODE,
        DeliverableKind.ASSET_2D,
    ]
    assert result.assumptions == VALID_PLAN["assumptions"]
    assert result.budget_tokens == VALID_PLAN["budget"]["tokens"]
    assert result.spec.budget.tokens == result.budget_tokens
    assert result.spec.constraints == VALID_PLAN["constraints"]


async def test_parse_uses_orchestrator_chain_and_system_prompt(
    make_nim, fast_gap: Settings
) -> None:
    """Chain model = settings.models.orchestrator; prompt sistem memuat
    deskripsi sistem (tipe node) dan goal mentah dikirim verbatim."""
    handler, state = seq_handler([json.dumps(VALID_PLAN)])
    engine = make_nim(handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    await intake.parse("buat game puzzle 2D sederhana")

    assert state["requests"], "tidak ada panggilan LLM tercatat"
    for request in state["requests"]:
        assert request["model"] == fast_gap.models.orchestrator[0]
    messages = state["requests"][0]["messages"]
    system_parts = [m["content"] for m in messages if m["role"] == "system"]
    assert any("research" in part and "integration" in part for part in system_parts)
    user_parts = [m["content"] for m in messages if m["role"] == "user"]
    assert any("buat game puzzle 2D sederhana" in part for part in user_parts)


async def test_empty_deliverables_fails_after_repair_pass(
    make_nim, fast_gap: Settings
) -> None:
    """JSON dengan deliverables kosong -> skema ditolak -> repair-pass ->
    seluruh percobaan habis -> PlanningError."""
    bad_plan = {**VALID_PLAN, "deliverables": []}
    handler, state = seq_handler([json.dumps(bad_plan)])
    engine = make_nim(handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await intake.parse("buat game puzzle 2D sederhana")

    max_attempts = fast_gap.nim.limits.structured_repair_attempts + 1
    assert state["calls"] == max_attempts  # 1 panggilan + seluruh repair-pass
    assert excinfo.value.reason.startswith("intake gagal")
    assert "deliverables" in excinfo.value.reason


async def test_all_models_failed_raises_planning_error(
    make_nim, fast_gap: Settings
) -> None:
    """Semua key/model mati (401 terus) -> AllModelsFailed -> PlanningError."""

    def deny_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    engine = make_nim(deny_handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await intake.parse("buat game puzzle 2D sederhana")

    assert excinfo.value.reason.startswith("intake gagal")


async def test_blank_acceptance_rejected(make_nim, fast_gap: Settings) -> None:
    """Deliverable dengan acceptance hanya string kosong -> PlanningError."""
    bad_plan = {
        **VALID_PLAN,
        "deliverables": [{"kind": "code", "acceptance": ["", "   "]}],
    }
    handler, state = seq_handler([json.dumps(bad_plan)])
    engine = make_nim(handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await intake.parse("buat game puzzle 2D sederhana")

    assert "acceptance kosong" in excinfo.value.reason
    assert state["calls"] == 1  # lolos skema, ditolak validasi tambahan


async def test_nonpositive_budget_rejected(make_nim, fast_gap: Settings) -> None:
    """budget.tokens <= 0 -> PlanningError tanpa panggilan tambahan."""
    bad_plan = {**VALID_PLAN, "budget": {"tokens": 0, "wall_clock_s": 10, "disk_mb": 1}}
    handler, state = seq_handler([json.dumps(bad_plan)])
    engine = make_nim(handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await intake.parse("buat game puzzle 2D sederhana")

    assert "budget.tokens harus > 0" in excinfo.value.reason


async def test_empty_raw_goal_rejected_without_llm_call(
    make_nim, fast_gap: Settings
) -> None:
    """Goal mentah kosong/blank -> PlanningError cepat, tanpa panggilan LLM."""
    handler, state = seq_handler([json.dumps(VALID_PLAN)])
    engine = make_nim(handler)
    intake = Intake(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(PlanningError) as excinfo:
        await intake.parse("   ")

    assert excinfo.value.reason == "goal mentah kosong"
    assert state["calls"] == 0


def test_intake_plan_schema_is_local_model() -> None:
    """IntakePlan tetap model pydantic lokal dengan guard min 1 deliverable."""
    plan = IntakePlan.model_validate(VALID_PLAN)
    assert len(plan.deliverables) == 2
    assert plan.budget.tokens > 0
