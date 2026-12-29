"""Unit test core/swarm/scheduler.py — enqueue ready, bobot lane, starvation, aging.

Semua test OFFLINE: hanya DB SQLite tmp + clock palsu, tanpa jaringan.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta

import pytest

from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
)
from core.ids import now_iso, parse_iso
from core.state.dag_repo import DagRepo
from core.state.queue_repo import QueueRepo
from core.swarm.scheduler import Scheduler


class FakeClock:
    """Clock palsu berbasis epoch nyata; bisa dimajukan antar operasi."""

    def __init__(self) -> None:
        self._now = time.time()

    def __call__(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds


def iso_of(dt: datetime) -> str:
    """Format datetime ke bentuk now_iso() (UTC, presisi-ms, akhiran 'Z')."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def make_mission(dag: DagRepo) -> str:
    """Misi minimal sebagai wadah node DAG (spec disinkronkan oleh repo)."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji scheduler",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=1_000, wall_clock_s=600, disk_mb=100),
    )
    return dag.create_mission("uji scheduler", spec, 1_000, "session_test")


def build_six_node_dag(dag: DagRepo) -> tuple[str, dict[str, str]]:
    """Misi + 6 node tipe beragam + edge dependensi: code<-research, qa<-code."""
    mission = make_mission(dag)
    ids = {
        "research": dag.create_node(mission, NodeType.RESEARCH, "riset", ["cukup"], EstCost()),
        "code": dag.create_node(mission, NodeType.CODE, "kode", ["cukup"], EstCost()),
        "asset_2d": dag.create_node(mission, NodeType.ASSET_2D, "2d", ["cukup"], EstCost()),
        "asset_video": dag.create_node(
            mission, NodeType.ASSET_VIDEO, "video", ["cukup"], EstCost()
        ),
        "qa": dag.create_node(mission, NodeType.QA, "qa", ["cukup"], EstCost()),
        "integration": dag.create_node(mission, NodeType.INTEGRATION, "int", ["cukup"], EstCost()),
    }
    dag.add_edge(mission, ids["research"], ids["code"])
    dag.add_edge(mission, ids["code"], ids["qa"])
    return mission, ids


async def test_enqueue_ready_only_dependency_free(db, settings, events):
    """enqueue_ready: hanya node tanpa dep yang masuk antrean; idempoten saat diulang."""
    dag = DagRepo(db)
    mission, ids = build_six_node_dag(dag)
    sched = Scheduler(settings, db, events)

    newly = sched.enqueue_ready(mission)

    # Akar DAG (tanpa dependensi): research, asset_2d, asset_video, integration.
    assert set(newly) == {
        ids["research"], ids["asset_2d"], ids["asset_video"], ids["integration"],
    }
    # Node dengan dep belum passed tetap pending dan tidak masuk antrean.
    assert dag.get_node(ids["code"])["state"] == "pending"
    assert dag.get_node(ids["qa"])["state"] == "pending"
    assert db.query_one("SELECT * FROM task_queue WHERE node_id=?", (ids["code"],)) is None

    # Lane/runner/priority sesuai peta kontrak dan bobot lane dari settings.
    rows = {r["node_id"]: r for r in db.query_all("SELECT * FROM task_queue")}
    assert rows[ids["research"]]["lane"] == "worker_chat"
    assert rows[ids["asset_2d"]]["lane"] == "worker_media"
    assert rows[ids["asset_video"]]["runner"] == "local_blender"
    assert rows[ids["integration"]]["lane"] == "control"
    lanes = settings.queues.lanes  # bobot lane dari SSOT (anti-brittle w6)
    assert rows[ids["research"]]["priority"] == pytest.approx(lanes["worker_chat"])
    assert rows[ids["integration"]]["priority"] == pytest.approx(lanes["control"])
    assert sched.priority_for("qa") == pytest.approx(lanes["critic"])
    assert sched.depth() == {"control": 1, "worker_chat": 1, "worker_media": 2}

    # Pemanggilan kedua idempoten: tidak ada baris antrean ganda.
    assert sched.enqueue_ready(mission) == []
    assert sched.depth() == {"control": 1, "worker_chat": 1, "worker_media": 2}


async def test_pop_follows_lane_weight_order(db, settings, events):
    """pop: satu node per lane keluar urut bobot control > critic > chat > media."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    ids = {
        "control": dag.create_node(mission, NodeType.INTEGRATION, "int", ["cukup"], EstCost()),
        "critic": dag.create_node(mission, NodeType.QA, "qa", ["cukup"], EstCost()),
        "worker_chat": dag.create_node(mission, NodeType.RESEARCH, "riset", ["cukup"], EstCost()),
        "worker_media": dag.create_node(mission, NodeType.ASSET_2D, "2d", ["cukup"], EstCost()),
    }
    sched = Scheduler(settings, db, events, clock=FakeClock())
    assert set(sched.enqueue_ready(mission)) == set(ids.values())

    popped = []
    for _ in range(4):
        row = await sched.pop()
        assert row is not None
        popped.append(str(row["node_id"]))
    # Pop pertama murni bobot lane; lane lain yang belum kebagian (share 0%)
    # diselamatkan starvation floor dengan tie-break bobot lane tertinggi.
    assert popped == [
        ids["control"], ids["critic"], ids["worker_chat"], ids["worker_media"],
    ]
    # Antrean kosong -> None; tiap pop tercatat sebagai event task_popped.
    assert await sched.pop() is None
    assert len(events.recent(kind="task_popped")) == 4


async def test_starvation_floor_keeps_media_lane_share(db, settings, events):
    """Antrean didominasi worker_media + control terus terisi: media tetap kebagian."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    control = dag.create_node(mission, NodeType.INTEGRATION, "int", ["cukup"], EstCost())
    media = [
        dag.create_node(mission, NodeType.ASSET_2D, f"2d-{i}", ["cukup"], EstCost())
        for i in range(4)
    ]
    clock = FakeClock()
    sched = Scheduler(settings, db, events, clock=clock)
    queue = QueueRepo(db)
    assert sched.enqueue_ready(mission) == [control, *media]

    lanes: list[str] = []
    for _ in range(8):
        # Control selalu tersedia lagi (bobot 5) — tanpa starvation floor semua
        # pop akan tersedot control dan worker_media (bobot 1) kelaparan.
        queue.enqueue(control, "control", 5.0, "local_sandbox")
        row = await sched.pop()
        assert row is not None
        lanes.append(str(row["lane"]))
        clock.advance(70.0)  # clock maju antar pop -> jendela 5 menit bergeser

    assert lanes[0] == "control"
    media_pops = lanes.count("worker_media")
    assert media_pops >= 2
    floor = settings.queues.starvation_floor_pct
    assert 100.0 * media_pops / len(lanes) >= floor
    # Minimal satu pop memakai jalur starvation (payload starved=True).
    starved = [
        e
        for e in events.recent(kind="task_popped", limit=50)
        if json.loads(e["payload"])["starved"]
    ]
    assert starved


async def test_aging_tick_bumps_priority_of_old_rows(db, settings, events):
    """aging_tick: baris menua dapat bonus bertahap; tick ulang tidak menggandakan."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    node = dag.create_node(mission, NodeType.RESEARCH, "riset", ["cukup"], EstCost())
    clock = FakeClock()
    sched = Scheduler(settings, db, events, clock=clock)
    assert sched.enqueue_ready(mission) == [node]
    lane_w = settings.queues.lanes["worker_chat"]
    aging = settings.queues.aging_per_10min
    base = db.query_one("SELECT priority FROM task_queue WHERE node_id=?", (node,))
    assert base["priority"] == pytest.approx(lane_w)

    # Baris "menua": enqueued_at mundur 20 menit (via db.execute) + clock maju 10 menit.
    past = iso_of(parse_iso(now_iso()) - timedelta(minutes=20))
    db.execute("UPDATE task_queue SET enqueued_at=? WHERE node_id=?", (past, node))
    clock.advance(600.0)

    # Umur efektif ~30 menit -> bonus aging * 3 di atas bobot lane (SSOT).
    assert sched.aging_tick() == 1
    row = db.query_one("SELECT priority FROM task_queue WHERE node_id=?", (node,))
    assert row["priority"] == pytest.approx(lane_w + aging * 3, abs=0.05)

    # Tick kedua tanpa waktu bergerak: delta 0 -> tidak ada bump (anti akumulasi ganda).
    assert sched.aging_tick() == 0
    row = db.query_one("SELECT priority FROM task_queue WHERE node_id=?", (node,))
    assert row["priority"] == pytest.approx(lane_w + aging * 3, abs=0.05)

    # Clock maju 10 menit lagi: total bonus ~0.4 -> hanya delta ~0.1 yang dibump.
    clock.advance(600.0)
    assert sched.aging_tick() == 1
    row = db.query_one("SELECT priority FROM task_queue WHERE node_id=?", (node,))
    assert row["priority"] == pytest.approx(lane_w + aging * 4, abs=0.05)
