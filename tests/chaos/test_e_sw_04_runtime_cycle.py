"""tests/chaos/test_e_sw_04_runtime_cycle.py — chaos E-SW-04: cycle DAG runtime.

Skenario (EDGE_CASES §4.4): edge menyebabkan cycle disuntik MANUAL ke
``dag_edges`` saat runtime (melewati validator emit-time), ketika n1 sedang
dikerjakan worker.

Yang dikunci regresi:
  - fase sehat: n1 (akar DAG) ready -> ter-antre -> ter-pop sampai antrean
    kosong dalam batas iter (mesin scheduler terbukti hidup);
  - ``DagRepo.is_acyclic`` -> False setelah edge n2->n1 disuntik;
  - ``DagValidator.find_cycle`` menemukan back-edge penyebab (n2, n1);
  - ``DagValidator.validate`` -> error memuat kode "E-SW-04" (satu-satunya
    error — node/edge lain sehat);
  - scheduler di bawah DAG beracun: tidak ada phantom node ready, enqueue+
    pop berulang tetap berakhir (bukti tidak deadlock pada level mesin);
  - ``SelfHealing.handle_failure`` dengan kode "E-SW-04" tidak crash:
    ladder REASSIGN -> node kembali 'ready' + re-queue + baris retries.
"""

from __future__ import annotations

from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
    RetryAction,
)
from core.orchestrator.dag_validate import DagValidator
from core.self_healing import SelfHealing
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.swarm.scheduler import Scheduler

# Batas iterasi pop — penjaga anti-deadlock eksplisit (loop harus berakhir).
_MAX_POP_ITER = 100


def _build_mission(db: Database) -> tuple[str, str, str]:
    """Misi 2 node n1->n2 sehat (est_cost tokens > 0 untuk node network)."""
    dag = DagRepo(db)
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji cycle runtime",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=64),
    )
    mission = dag.create_mission("uji cycle runtime", spec, spec.budget.tokens, "sess_sw04")
    n1 = dag.create_node(mission, NodeType.RESEARCH, "riset", ["cukup"], EstCost(tokens=25))
    n2 = dag.create_node(mission, NodeType.CODE, "kode", ["cukup"], EstCost(tokens=25))
    dag.add_edge(mission, n1, n2)
    return mission, n1, n2


async def _pop_until_empty(scheduler: Scheduler) -> list[str]:
    """Pop berulang sampai antrean kosong; batas iter = jaminan anti-deadlock."""
    popped: list[str] = []
    for _ in range(_MAX_POP_ITER):
        row = await scheduler.pop()
        if row is None:
            return popped
        popped.append(str(row["node_id"]))
    raise AssertionError("pop tidak pernah kosong — scheduler deadlock")  # pragma: no cover


async def test_cycle_runtime_deteksi_scheduler_hidup_selfhealing_reassign(
    db: Database, settings: Settings, events: EventsRepo
) -> None:
    """Cycle n2->n1 disuntik saat runtime: terdeteksi, scheduler tetap maju."""
    dag = DagRepo(db)
    mission, n1, n2 = _build_mission(db)
    scheduler = Scheduler(settings, db, events)

    # ===================== fase sehat: mesin scheduler terbukti hidup
    assert scheduler.enqueue_ready(mission) == [n1]  # n1 akar; n2 tertahan dep
    assert scheduler.enqueue_ready(mission) == []  # idempoten — tidak dobel
    assert await _pop_until_empty(scheduler) == [n1]
    assert sum(scheduler.depth().values()) == 0
    dag.transition(n1, "running")  # worker mengambil n1 dan mulai bekerja

    # ===================== SUNTIK cycle saat runtime: n2 -> n1
    dag.add_edge(mission, n2, n1)
    assert dag.is_acyclic(mission) is False

    nodes = dag.nodes_by_mission(mission)
    edges = [
        (r["src_node"], r["dst_node"])
        for r in db.query_all(
            "SELECT src_node, dst_node FROM dag_edges WHERE mission_id=?"
            " ORDER BY created_at ASC, id ASC",
            (mission,),
        )
    ]
    assert edges == [(n1, n2), (n2, n1)]

    # find_cycle menemukan edge penyebab cycle (DFS back-edge) — edge suntikan.
    validator = DagValidator(settings)
    assert validator.find_cycle(nodes=nodes, edges=edges) == [(n2, n1)]

    # validate: satu-satunya error adalah cycle (kode E-SW-04 + edge penyebab).
    result = validator.validate(nodes=nodes, edges=edges, budget_tokens=10_000)
    assert result.ok is False
    assert len(result.errors) == 1
    assert "E-SW-04" in result.errors[0]
    assert f"('{n2}', '{n1}')" in result.errors[0]

    # ===================== scheduler di bawah DAG beracun: tidak deadlock
    # Tidak ada phantom node ready (n1 running, n2 menunggu dep yang tak pernah
    # passed) — enqueue_ready return kosong dan pop berakhir segera.
    assert scheduler.enqueue_ready(mission) == []
    assert await _pop_until_empty(scheduler) == []
    assert sum(scheduler.depth().values()) == 0
    assert db.query_one("SELECT * FROM task_queue WHERE node_id=?", (n2,)) is None
    # n2 tidak ikut terjebak 'blocked' — dep-nya belum failed/dead_letter.
    assert dag.get_node(n2)["state"] == "pending"

    # ===================== SelfHealing E-SW-04: ladder reassign, tidak crash
    healing = SelfHealing(settings, db, events)
    for state in ("verifying", "failed"):
        dag.transition(n1, state)
    action = await healing.handle_failure(dag.get_node(n1), "E-SW-04", attempt=1)
    assert action == RetryAction.REASSIGN
    node = dag.get_node(n1)
    assert node["state"] == "ready"
    assert node["attempt"] == 1  # bump_attempt pada requeue
    assert db.query_one("SELECT * FROM task_queue WHERE node_id=?", (n1,)) is not None
    assert len(events.recent(kind="requeue_failed")) == 1
    retries = db.query_all("SELECT * FROM retries WHERE task_id=?", (n1,))
    assert len(retries) == 1
    assert retries[0]["reason"] == "E-SW-04"
    assert retries[0]["action"] == "reassign"
