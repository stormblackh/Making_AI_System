"""Unit test core/swarm/debate.py — DebateRunner (pipeline verdict node).

Test debate dipindah dari test_pool.py (W5-d) + kasus baru: depth cap ronde
debat, arbitrase router menghasilkan keputusan, eskalasi DLQ setelah retry
habis, dan tidak ada debate saat critic setuju. Worker/critic FAKE duck-type
dipakai ulang dari tests/unit/test_pool.py.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core.contracts import NodeType, TaskResult
from core.state.dag_repo import DagRepo
from tests.conftest import build_sse
from tests.unit.test_pool import (
    FakeCritic,
    FakeWorker,
    all_workers,
    build_single_node_dag,
    make_pool,
    payload_of,
)


@pytest.fixture()
def fast_gap(settings):
    """Nol-kan gap jitter NIM agar test cepat (embed episodic + arbitrase LLM)."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def arbiter_sse(decision: dict[str, Any]) -> Callable[[httpx.Request], httpx.Response]:
    """Handler NIM yang selalu menjawab JSON keputusan arbiter via SSE."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=build_sse(json.dumps(decision)),
            headers={"content-type": "text/event-stream"},
        )
    return handler


# ------------------------------------------------------------------ skenario


async def test_debate_round_bumps_depth_then_pass(db, settings, events, fake_nim, fast_gap):
    """Critic menolak ronde-1 → debate (debate_depth=1, attempt+1) → passed."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(), FakeCritic(fail_first=1)
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "completed"
    node = dag.get_node(node_id)
    assert node["state"] == "passed"
    assert node["debate_depth"] == 1
    assert node["attempt"] == 1
    rounds = events.recent(kind="debate_round")
    assert len(rounds) == 1
    assert payload_of(events, "debate_round") == {
        "node_id": node_id, "depth": 1, "mission_id": mission,
    }


async def test_arbitration_pass_after_debate_exhausted(db, settings, events, make_nim, fast_gap):
    """Critic selalu menolak → 2 ronde debat → arbitrase LLM router final pass."""
    engine = make_nim(arbiter_sse({"final": "pass", "note": "hasil layak dipakai"}))
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(), FakeCritic(fail_first=99)
    pool = make_pool(settings, db, events, engine,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "completed"
    node = dag.get_node(node_id)
    assert node["state"] == "passed"
    assert node["debate_depth"] == 2  # max_depth habis sebelum arbitrase
    assert len(events.recent(kind="debate_round")) == 2
    arbitrated = payload_of(events, "debate_arbitrated")
    assert arbitrated["final"] == "pass"
    assert arbitrated["node_id"] == node_id


async def test_arbitration_fail_escalates_to_dlq_after_retries(
    db, settings, events, make_nim, fast_gap
):
    """Arbiter final 'fail' setelah debat habis → attempt terbakar → DLQ."""
    engine = make_nim(arbiter_sse({"final": "fail", "note": "hasil tidak layak"}))
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(), FakeCritic(fail_first=99)
    pool = make_pool(settings, db, events, engine,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    # 2 ronde debat membakar attempt sampai 3 (== budget) → arbitrase fail
    # → heal_failure E-SW-02-verdict-final → dead_letter, misi failed.
    assert result["status"] == "failed"
    node = dag.get_node(node_id)
    assert node["state"] == "dead_letter"
    assert node["debate_depth"] == 2
    assert worker.calls[node_id] == 3
    assert len(events.recent(kind="debate_round")) == 2
    arbitrated = payload_of(events, "debate_arbitrated")
    assert arbitrated["final"] == "fail"
    assert arbitrated["node_id"] == node_id
    assert events.recent(kind="node_dead_letter")
    retries = db.query_all("SELECT * FROM retries WHERE task_id=?", (node_id,))
    assert retries and retries[-1]["reason"] == "E-SW-02-verdict-final"
    assert retries[-1]["action"] == "dlq"


async def test_no_debate_when_critic_agrees(db, settings, events, fake_nim, fast_gap):
    """Critic setuju sejak ronde-1 → tanpa debat/arbitrase, node langsung passed."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(), FakeCritic(fail_first=0)
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "completed"
    node = dag.get_node(node_id)
    assert node["state"] == "passed"
    assert int(node.get("debate_depth") or 0) == 0
    assert critic.calls == 1
    assert events.recent(kind="debate_round") == []
    assert events.recent(kind="debate_arbitrated") == []
    assert events.recent(kind="requeue_failed") == []


async def test_arbitrate_returns_arbiter_decision(db, settings, events, make_nim, fast_gap):
    """(direct) arbitrate() mengembalikan keputusan arbiter: pass → True, fail → False."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    node, mission_row = dag.get_node(node_id), dag.get_mission(mission)
    worker_result = TaskResult(node_id=node_id, attempt=1, ok=True, output="hasil worker")
    critic = FakeCritic(fail_first=99)

    pool_pass = make_pool(
        settings, db, events, make_nim(arbiter_sse({"final": "pass", "note": "layak"})),
        workers=all_workers(FakeWorker()), critics={"auditor": critic, "vision_qa": critic},
    )
    assert await pool_pass.debate.arbitrate(node, mission_row, worker_result) is True

    pool_fail = make_pool(
        settings, db, events, make_nim(arbiter_sse({"final": "fail", "note": "tolak"})),
        workers=all_workers(FakeWorker()), critics={"auditor": critic, "vision_qa": critic},
    )
    assert await pool_fail.debate.arbitrate(node, mission_row, worker_result) is False

    # Kedua keputusan terekam sebagai event debate_arbitrated (terbaru duluan).
    finals = [json.loads(e["payload"])["final"]
              for e in events.recent(kind="debate_arbitrated")]
    assert finals == ["fail", "pass"]


async def test_critique_missing_critic_fails_open(db, settings, events, fake_nim, fast_gap):
    """(direct) critique tanpa critic terdaftar → fail-open + event worker_missing."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(FakeWorker()), critics={})
    node, mission_row = dag.get_node(node_id), dag.get_mission(mission)
    result = TaskResult(node_id=node_id, attempt=1, ok=True, output="hasil worker")

    assert await pool.debate.critique(node, mission_row, result) is True
    missing = payload_of(events, "worker_missing")
    assert missing["role"] == "critic" and missing["kind"] == "auditor"
    assert missing["node_id"] == node_id
