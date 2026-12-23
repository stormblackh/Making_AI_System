"""tests/chaos/test_e_end_04_crash_recovery.py — chaos E-END-04: crash utama.

Skenario (EDGE_CASES §7.4): proses utama mati mendadak saat n1 'running'.
Boot ulang menjalankan ``recover`` 6 langkah:

  (1) misi 3 node n1->n2->n3, n1 transisi ke 'running';
  (2) dua artifact korup tertulis: (a) path file TIDAK ADA, (b) file nyata
      dengan sha256 SALAH;
  (3) recover: n1 -> 'interrupted' -> 'ready' (deps passed) + requeue_fn
      sekali; kedua artifact dibersihkan; event ``session_recovered``;
  (4) recover KEDUA: idempoten — tanpa crash, antrean n1 tidak dobel.

Semua operasi offline pada SQLite tmp (fixture db/settings/events/tmp_root).
"""

from __future__ import annotations

import json

import core.paths as paths
from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeState,
    NodeType,
)
from core.ids import new_id, now_iso
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo
from core.state.recovery import recover

_MISSING_REL = "workspace/code/tidak_ada.py"
_REAL_REL = "workspace/code/laporan_crash.md"
_WRONG_SHA = "f" * 64


def _insert_artifact(db: Database, mission: str, node: str, kind: str, rel_path: str,
                     sha256: str, size: int) -> None:
    """INSERT manual baris artifacts (mensimulasikan tulisan pra-crash)."""
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " created_at) VALUES(?,?,?,?,?,?,?,?)",
        (new_id("art_"), node, mission, kind, rel_path, sha256, size, now_iso()),
    )


def _build_mission(db: Database) -> tuple[str, str, str, str]:
    """Misi 3 node berantai n1->n2->n3; n1 sudah 'running' (crash saat kerja)."""
    dag = DagRepo(db)
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji crash recovery",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=64),
    )
    mission = dag.create_mission("uji crash recovery", spec, spec.budget.tokens, "sess_chaos")
    n1 = dag.create_node(mission, NodeType.RESEARCH, "riset", ["cukup"], EstCost(tokens=10))
    n2 = dag.create_node(mission, NodeType.CODE, "kode", ["cukup"], EstCost(tokens=10))
    n3 = dag.create_node(mission, NodeType.QA, "qa", ["cukup"], EstCost(tokens=10))
    dag.add_edge(mission, n1, n2)
    dag.add_edge(mission, n2, n3)
    dag.transition(n1, NodeState.READY)
    dag.transition(n1, NodeState.RUNNING)
    return mission, n1, n2, n3


def test_crash_recovery_interrupted_purge_requeue_lalu_idempoten(
    db: Database, settings: Settings, events: EventsRepo
) -> None:
    """Kill -9 style: recover memulihkan n1, membersihkan artifact, idempoten."""
    mission, n1, n2, n3 = _build_mission(db)

    # Artifact-1: baris ada, file TIDAK ADA (setengah tulis saat crash).
    _insert_artifact(db, mission, n1, "code_patch", _MISSING_REL, "x", 1)
    # Artifact-2: file NYATA tertulis, tapi sha256 di DB salah (isi berubah).
    real_file = paths.resolve_write(_REAL_REL)
    paths.atomic_write_text(real_file, "isi laporan setengah jadi")
    _insert_artifact(
        db, mission, n1, "md_report", _REAL_REL, _WRONG_SHA, real_file.stat().st_size
    )

    queue = QueueRepo(db)

    def requeue_fn(node_id: str) -> str:
        """Re-enqueue node interrupted (enqueue QueueRepo idempoten per node)."""
        return queue.enqueue(node_id, "worker_chat", 2.0, None)

    backup_dir = settings.path(settings.paths.backups_dir)
    report = recover(db, backup_dir, events, requeue_fn=requeue_fn)

    # Langkah 1-2: DB sehat, tidak ada checkpoint session sebelumnya.
    assert report["integrity_ok"] is True
    assert report["session_checkpoint"] is None
    # Langkah 3+5: n1 interrupted lalu ready (deps passed) + requeue sekali.
    assert report["interrupted"] == [n1]
    assert report["requeued"] == [n1]
    assert DagRepo(db).get_node(n1)["state"] == "ready"
    # n2/n3 tidak tersentuh (pending; dep n1 belum passed).
    dag = DagRepo(db)
    assert dag.get_node(n2)["state"] == "pending"
    assert dag.get_node(n3)["state"] == "pending"
    # Langkah 4: kedua artifact korup hilang — baris maupun file mismatch.
    reasons = {p["reason"] for p in report["purged_artifacts"]}
    assert reasons == {"file_missing", "sha256_mismatch"}
    assert db.query_all("SELECT * FROM artifacts WHERE task_id=?", (n1,)) == []
    assert not real_file.exists()
    # n1 ter-requeue: tepat satu baris antrean (lane worker_chat).
    qrows = db.query_all("SELECT * FROM task_queue WHERE node_id=?", (n1,))
    assert len(qrows) == 1
    assert qrows[0]["lane"] == "worker_chat"
    # Langkah 6: event session_recovered dengan laporan.
    rec_events = events.recent(kind="session_recovered")
    assert len(rec_events) == 1
    payload = json.loads(rec_events[0]["payload"])
    assert payload["requeued"] == [n1]
    assert payload["interrupted"] == [n1]

    # ============================== recover KEDUA: idempoten
    report2 = recover(db, backup_dir, events, requeue_fn=requeue_fn)
    assert report2["interrupted"] == []
    assert report2["requeued"] == []
    assert report2["purged_artifacts"] == []
    # Antrean n1 TIDAK dobel — tetap satu baris.
    assert len(db.query_all("SELECT * FROM task_queue WHERE node_id=?", (n1,))) == 1
    # Event recovery baru tetap dicatat (setiap boot adalah satu recovery).
    assert len(events.recent(kind="session_recovered")) == 2
    # n1 tetap 'ready' — tidak ada transisi liar pada boot kedua.
    assert DagRepo(db).get_node(n1)["state"] == "ready"
