"""Unit test core/swarm/pool.py — loop eksekusi misi dengan worker/critic FAKE.

Offline penuh: settings/db/events + fake_nim dari conftest; worker/critic
disuntik sebagai kelas FAKE duck-type (run_task/build_task/KIND/agent_id)
sehingga test tidak bergantung modul core.swarm.workers.* (dibangun paralel).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from core.contracts import (
    Budget,
    ContextPack,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
    TaskAssign,
    TaskResult,
)
from core.state.dag_repo import DagRepo
from core.swarm.pool import SwarmPool
from tests.conftest import build_sse


@pytest.fixture()
def fast_gap(settings):
    """Nol-kan gap jitter NIM agar test cepat (embed episodic + arbitrase LLM)."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


class FakeWorker:
    """Worker duck-type: gagal `fail_first` kali pertama per node (opsional)."""

    KIND = "fake"
    agent_id = "worker_fake_1"

    def __init__(self, fail_first: int = 0, only_node: str | None = None) -> None:
        self.fail_first = fail_first
        self.only_node = only_node
        self.calls: dict[str, int] = {}

    async def build_task(self, node: dict[str, Any], mission: dict[str, Any]) -> TaskAssign:
        node_type = NodeType(str(node["node_type"]))
        return TaskAssign(
            node_id=str(node["id"]),
            node_type=node_type,
            title=str(node["title"]),
            acceptance_criteria=[str(a) for a in (node.get("acceptance_criteria") or [])],
            context_pack=ContextPack(
                mission_summary=str(mission.get("raw_input") or "")[:500],
                node_brief=str(node["title"]),
            ),
            skill_refs=[str(s) for s in (node.get("skill_refs") or [])],
            runner="network",
            attempt=int(node.get("attempt") or 0) + 1,
        )

    async def run_task(self, task: TaskAssign) -> TaskResult:
        seen = self.calls.get(task.node_id, 0) + 1
        self.calls[task.node_id] = seen
        if (self.only_node is None or task.node_id == self.only_node) and seen <= self.fail_first:
            return TaskResult(
                node_id=task.node_id, attempt=task.attempt, ok=False,
                output=f"E-API-01 kegagalan sengaja percobaan-{seen}",
            )
        return TaskResult(
            node_id=task.node_id, attempt=task.attempt, ok=True,
            output=f"hasil sukses: {task.title}",
        )


class FakeCritic:
    """Critic duck-type: menolak `fail_first` panggilan pertama, lalu selalu ok."""

    KIND = "fake_critic"
    agent_id = "critic_fake"

    def __init__(self, fail_first: int = 0) -> None:
        self.fail_first = fail_first
        self.calls = 0

    async def run_task(self, task: TaskAssign) -> TaskResult:
        self.calls += 1
        ok = self.calls > self.fail_first
        return TaskResult(
            node_id=task.node_id, attempt=task.attempt, ok=ok,
            output="verdict ok" if ok else "verdict gagal",
        )


class FakeSentinel:
    """Sentinel palsu: sehat; media_frozen bisa dinyalakan (injected ke pool)."""

    def __init__(self, *, media_frozen: bool = False) -> None:
        self.paused = False
        self._media_frozen = media_frozen
        self.evaluates = 0

    async def evaluate(self) -> str:
        self.evaluates += 1
        return "L0"

    def should_stop(self) -> bool:
        return False

    def media_frozen(self) -> bool:
        return self._media_frozen


def make_mission(dag: DagRepo, raw: str = "misi uji pool") -> str:
    """Misi minimal sebagai wadah DAG (spec disinkronkan oleh repo)."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim=raw,
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    return dag.create_mission(raw, spec, 10_000, "session_pool")


def build_chain_dag(dag: DagRepo) -> tuple[str, dict[str, str]]:
    """Misi 3 node: research → code → qa (qa dieksekusi worker, tanpa critic)."""
    mission = make_mission(dag)
    ids = {
        "research": dag.create_node(mission, NodeType.RESEARCH, "riset awal", ["cukup"], EstCost()),
        "code": dag.create_node(mission, NodeType.CODE, "tulis kode", ["cukup"], EstCost()),
        "qa": dag.create_node(mission, NodeType.QA, "uji akhir", ["cukup"], EstCost()),
    }
    dag.add_edge(mission, ids["research"], ids["code"])
    dag.add_edge(mission, ids["code"], ids["qa"])
    return mission, ids


def build_single_node_dag(dag: DagRepo, node_type: NodeType) -> tuple[str, str]:
    """Misi 1 node tanpa dependensi (untuk test fokus satu jalur)."""
    mission = make_mission(dag)
    return mission, dag.create_node(mission, node_type, "node solo", ["cukup"], EstCost())


def make_pool(settings, db, events, engine, *, workers, critics, sentinel=None, **kw):
    """SwarmPool dengan FAKE ter-inject; komponen lain default (db/events asli)."""
    return SwarmPool(
        settings, db, events, engine,
        workers=workers, critics=critics,
        sentinel=sentinel if sentinel is not None else FakeSentinel(),
        **kw,
    )


def all_workers(worker: FakeWorker) -> dict[str, FakeWorker]:
    """Dict kind→worker untuk semua kind routing (research/code/qa/asset_*)."""
    return {kind: worker for kind in
            ("research", "code", "qa", "asset_2d", "asset_3d", "asset_video", "asset_audio")}


def payload_of(events, kind: str) -> dict:
    """Payload event terbaru (urut terbaru duluan)."""
    return json.loads(events.recent(kind=kind)[0]["payload"])


# ------------------------------------------------------------------ skenario


async def test_full_success_three_node_chain(db, settings, events, fake_nim, fast_gap):
    """Rantai penuh: worker ok + critic ok → semua passed, misi completed."""
    dag = DagRepo(db)
    mission, ids = build_chain_dag(dag)
    worker, critic = FakeWorker(), FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "completed"
    assert result["counts"].get("passed") == 3
    assert result["steps"] == 3
    assert dag.get_mission(mission)["status"] == "completed"
    for node_id in ids.values():
        assert dag.get_node(node_id)["state"] == "passed"
    # Node qa TIDAK dikritik (critic hanya untuk research + code).
    assert critic.calls == 2
    # Event, cekpoin final, episode memori, metrik jam, span trace.
    assert events.recent(kind="mission_completed")
    assert db.query_one("SELECT * FROM checkpoints WHERE kind='final' AND mission_id=?", (mission,))
    assert len(db.query_all("SELECT * FROM memory_episodes WHERE mission_id=?", (mission,))) >= 3
    done = db.query_one("SELECT COALESCE(SUM(tasks_done), 0) AS n FROM metrics_hourly")
    assert int(done["n"]) >= 3
    spans = db.query_all("SELECT * FROM distributed_traces WHERE span_name='worker'")
    assert len(spans) == 3 and all(s["status"] == "ok" for s in spans)


async def test_worker_fail_requeue_then_success(db, settings, events, fake_nim, fast_gap):
    """Worker gagal 1× → self-healing requeue (attempt naik) → sukses percobaan-2."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(fail_first=1), FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "completed"
    node = dag.get_node(node_id)
    assert node["state"] == "passed"
    assert node["attempt"] == 1  # naik dari 0 setelah requeue
    assert worker.calls[node_id] == 2
    retries = db.query_all("SELECT * FROM retries WHERE task_id=?", (node_id,))
    assert retries and retries[0]["reason"] == "E-API-01"
    assert events.recent(kind="requeue_failed")


async def test_worker_exhausted_to_dlq_mission_failed(db, settings, events, fake_nim, fast_gap):
    """Worker gagal 3× (budget consecutive_failures) → dead_letter, misi failed."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.RESEARCH)
    worker, critic = FakeWorker(fail_first=99), FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "failed"
    assert result["counts"].get("dead_letter") == 1
    assert dag.get_node(node_id)["state"] == "dead_letter"
    assert worker.calls[node_id] == 3
    assert events.recent(kind="node_dead_letter")
    assert dag.get_mission(mission)["status"] == "failed"
    dlq = db.query_one("SELECT COALESCE(SUM(tasks_dlq), 0) AS n FROM metrics_hourly")
    assert int(dlq["n"]) == 1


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

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=build_sse(json.dumps({"final": "pass", "note": "hasil layak dipakai"})),
            headers={"content-type": "text/event-stream"},
        )

    engine = make_nim(handler)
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


async def test_media_freeze_defers_asset_node(db, settings, events, fake_nim, fast_gap):
    """Sentinel media_frozen → node asset_2d ditunda (paused_media), tanpa crash."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.ASSET_2D)
    worker, critic = FakeWorker(), FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic},
                     sentinel=FakeSentinel(media_frozen=True))
    result = await pool.run_mission(mission)

    assert result["status"] == "paused_media"
    assert result["frozen_defer"] >= 1
    node = dag.get_node(node_id)
    assert node["state"] == "ready"  # ditunda, TIDAK dieksekusi
    assert worker.calls == {}
    assert events.recent(kind="media_deferred")
    assert dag.get_mission(mission)["status"] == "paused"


async def test_missing_worker_kind_dead_letters_node(db, settings, events, fake_nim, fast_gap):
    """Kind worker tidak terdaftar di pool → node dead_letter + event worker_missing."""
    dag = DagRepo(db)
    mission, node_id = build_single_node_dag(dag, NodeType.CODE)
    critic = FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers={}, critics={"auditor": critic, "vision_qa": critic})
    result = await pool.run_mission(mission)

    assert result["status"] == "failed"
    assert dag.get_node(node_id)["state"] == "dead_letter"
    missing = payload_of(events, "worker_missing")
    assert missing["kind"] == "code" and missing["node_id"] == node_id


async def test_run_all_processes_each_inflight_mission(db, settings, events, fake_nim, fast_gap):
    """run_all menjalankan tiap misi inflight berurutan sampai selesai."""
    dag = DagRepo(db)
    mission_a, _ = build_single_node_dag(dag, NodeType.RESEARCH)
    mission_b, _ = build_single_node_dag(dag, NodeType.CODE)
    worker, critic = FakeWorker(), FakeCritic()
    pool = make_pool(settings, db, events, fake_nim,
                     workers=all_workers(worker), critics={"auditor": critic,
                                                            "vision_qa": critic})
    results = await pool.run_all()

    assert [r["status"] for r in results] == ["completed", "completed"]
    assert {r["mission_id"] for r in results} == {mission_a, mission_b}
    assert not dag.missions_inflight()
