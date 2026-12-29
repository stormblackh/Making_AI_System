"""Unit test core/self_healing.py — action ladder, re-queue, dead letter, guard transisi.

Semua test OFFLINE: hanya DB SQLite tmp, tanpa jaringan.
"""
from __future__ import annotations

import pytest

from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    IllegalTransition,
    MissionSpec,
    NodeType,
    RetryAction,
)
from core.self_healing import ACTION_LADDER, DEFAULT_LADDER, SelfHealing
from core.state.dag_repo import DagRepo
from core.state.queue_repo import QueueRepo


def make_mission(dag: DagRepo) -> str:
    """Misi minimal sebagai wadah node DAG (spec disinkronkan oleh repo)."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji self healing",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=1_000, wall_clock_s=600, disk_mb=100),
    )
    return dag.create_mission("uji self healing", spec, 1_000, "session_test")


def make_failed_node(dag: DagRepo, node_type: NodeType = NodeType.RESEARCH) -> str:
    """Node baru yang menempuh siklus ready -> running -> verifying -> failed."""
    mission = make_mission(dag)
    node_id = dag.create_node(mission, node_type, "uji", ["cukup"], EstCost())
    for state in ("ready", "running", "verifying", "failed"):
        dag.transition(node_id, state)
    return node_id


def test_action_ladder_mapping():
    """Konstanta ladder: urutan aksi per kelas error sesuai protokol pemulihan."""
    assert ACTION_LADDER["E-API-01"] == [
        RetryAction.ROTATE_KEY,
        RetryAction.BACKOFF,
        RetryAction.FALLBACK_MODEL,
    ]
    assert ACTION_LADDER["E-API-02"] == [RetryAction.BACKOFF, RetryAction.FALLBACK_MODEL]
    assert ACTION_LADDER["E-API-03"] == [
        RetryAction.REPAIR_PASS,
        RetryAction.FALLBACK_MODEL,
        RetryAction.REASSIGN,
    ]
    assert ACTION_LADDER["E-API-06"] == [RetryAction.FALLBACK_MODEL]
    assert ACTION_LADDER["E-API-08"] == [RetryAction.PROMPT_MUTATION]
    for code in ("E-LOC-01", "E-LOC-02", "E-LOC-03", "E-LOC-04", "E-MED-02"):
        assert ACTION_LADDER[code] == [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN]
    assert ACTION_LADDER["E-SW-04"] == [RetryAction.REASSIGN]
    assert DEFAULT_LADDER == [RetryAction.BACKOFF, RetryAction.REASSIGN]
    # Alias kelas menunjuk konstanta modul yang sama.
    assert SelfHealing.ACTION_LADDER is ACTION_LADDER


async def test_handle_failure_requeue_repair_pass(db, settings, events):
    """attempt=1 E-API-03 -> repair_pass: node ready (attempt+1), ter-antre, tercatat."""
    dag = DagRepo(db)
    queue = QueueRepo(db)
    healing = SelfHealing(settings, db, events, dag=dag, queue=queue)
    node_id = make_failed_node(dag)
    before = dag.get_node(node_id)

    action = await healing.handle_failure(before, "E-API-03", attempt=1)

    assert action == RetryAction.REPAIR_PASS
    after = dag.get_node(node_id)
    assert after["state"] == "ready"
    assert after["attempt"] == before["attempt"] + 1
    # Baris antrean baru: lane & prioritas bobot lane sesuai node_type.
    qrow = db.query_one("SELECT * FROM task_queue WHERE node_id=?", (node_id,))
    assert qrow is not None
    assert qrow["lane"] == "worker_chat"
    assert qrow["priority"] == pytest.approx(settings.queues.lanes["worker_chat"])
    # Baris retries tercatat dengan reason kode E- dan action terpilih.
    retries = db.query_all("SELECT * FROM retries WHERE task_id=?", (node_id,))
    assert len(retries) == 1
    assert retries[0]["attempt"] == 1
    assert retries[0]["reason"] == "E-API-03"
    assert retries[0]["action"] == "repair_pass"
    assert retries[0]["detail"] == "requeue"
    # Event requeue_failed (warn) sekali.
    evs = events.recent(kind="requeue_failed")
    assert len(evs) == 1
    assert evs[0]["severity"] == "warn"


async def test_handle_failure_dead_letter_on_budget(db, settings, events):
    """attempt >= consecutive_failures -> dlq: node dead_letter + event error."""
    dag = DagRepo(db)
    healing = SelfHealing(settings, db, events)
    node_id = make_failed_node(dag)
    assert settings.swarm.escalation.consecutive_failures == 3

    action = await healing.handle_failure(dag.get_node(node_id), "E-API-03", attempt=3)

    assert action == RetryAction.DLQ
    node = dag.get_node(node_id)
    assert node["state"] == "dead_letter"
    assert node["result_summary"] == "exhausted: E-API-03"
    # Tidak ada baris antrean menggantung untuk node terminal.
    assert db.query_one("SELECT * FROM task_queue WHERE node_id=?", (node_id,)) is None
    retries = db.query_all("SELECT * FROM retries WHERE task_id=?", (node_id,))
    assert [r["action"] for r in retries] == ["dlq"]
    assert retries[0]["reason"] == "E-API-03"
    evs = events.recent(kind="node_dead_letter")
    assert len(evs) == 1
    assert evs[0]["severity"] == "error"


async def test_handle_failure_out_of_ladder_goes_dlq(db, settings, events):
    """Ladder pendek (E-API-06 satu aksi): attempt melewati ladder -> dlq."""
    dag = DagRepo(db)
    healing = SelfHealing(settings, db, events)
    node_id = make_failed_node(dag)

    action = await healing.handle_failure(dag.get_node(node_id), "E-API-06", attempt=2)

    assert action == RetryAction.DLQ
    assert dag.get_node(node_id)["state"] == "dead_letter"


async def test_handle_failure_unknown_code_default_ladder(db, settings, events):
    """Kode tak dikenal -> ladder default: backoff lalu reassign."""
    dag = DagRepo(db)
    healing = SelfHealing(settings, db, events)
    node_id = make_failed_node(dag)

    first = await healing.handle_failure(dag.get_node(node_id), "E-GPL-01", attempt=1)
    assert first == RetryAction.BACKOFF
    assert dag.get_node(node_id)["attempt"] == 1

    # Gagal lagi: sikluskan node ke 'failed' sebelum pemulihan berikutnya.
    for state in ("running", "verifying", "failed"):
        dag.transition(node_id, state)
    second = await healing.handle_failure(dag.get_node(node_id), "E-GPL-01", attempt=2)
    assert second == RetryAction.REASSIGN
    assert dag.get_node(node_id)["attempt"] == 2


async def test_handle_failure_prefix_variant_inherits_class_ladder(db, settings, events):
    """Kode varian ber-prefix kelas sama ('E-SW-04:cycle') mewarisi ladder kelasnya."""
    dag = DagRepo(db)
    healing = SelfHealing(settings, db, events)
    node_id = make_failed_node(dag)

    action = await healing.handle_failure(dag.get_node(node_id), "E-SW-04:cycle", attempt=1)

    assert action == RetryAction.REASSIGN
    assert dag.get_node(node_id)["state"] == "ready"


async def test_handle_failure_on_passed_node_raises(db, settings, events):
    """Node 'passed' terminal: handle_failure meneruskan IllegalTransition dari repo."""
    dag = DagRepo(db)
    healing = SelfHealing(settings, db, events)
    node_id = make_failed_node(dag)
    for state in ("ready", "running", "verifying", "passed"):
        dag.transition(node_id, state)

    with pytest.raises(IllegalTransition):
        await healing.handle_failure(dag.get_node(node_id), "E-API-03", attempt=1)


async def test_handle_failure_rejects_non_positive_attempt(db, settings, events):
    """attempt < 1 tidak masuk akal untuk ladder 1-based -> ValueError."""
    healing = SelfHealing(settings, db, events)
    with pytest.raises(ValueError):
        await healing.handle_failure(
            {"id": "node_x", "node_type": "research"}, "E-API-03", attempt=0
        )


async def test_handle_success_logs_recovery(db, settings, events):
    """handle_success: event ringkas node_recovered (info)."""
    healing = SelfHealing(settings, db, events)
    await healing.handle_success("node_x")
    evs = events.recent(kind="node_recovered")
    assert len(evs) == 1
    assert evs[0]["severity"] == "info"


def test_record_retry_writes_row(db, settings, events):
    """record_retry: satu baris retries ber-id 'retry_<ULID>' dan created_at terisi."""
    healing = SelfHealing(settings, db, events)
    healing.record_retry("node_x", 2, "E-API-01", "rotate_key", detail="uji")
    row = db.query_one("SELECT * FROM retries WHERE task_id=?", ("node_x",))
    assert row is not None
    assert row["id"].startswith("retry_")
    assert row["attempt"] == 2
    assert row["reason"] == "E-API-01"
    assert row["action"] == "rotate_key"
    assert row["detail"] == "uji"
    assert row["created_at"]
