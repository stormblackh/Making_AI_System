"""queue_repo — antrean eksekusi lane task_queue (SCHEMAS §4, ROADMAP Fase 2).

Kebijakan:
  - enqueue IDEMPOTEN per node_id: satu node hanya punya satu baris aktif di
    task_queue (recovery / requeue ganda tidak menduplikasi antrean).
  - pop_next mengambil prioritas TERTINGGI yang ready_at <= sekarang;
    tie-break: ready_at paling awal, lalu enqueued_at, lalu ULID (monotonic).
  - Semua akses lewat repo ini (disiplin single-writer, CONVENTIONS §4.2).
"""

from __future__ import annotations

from typing import Any

from core.contracts import Lane, Runner
from core.ids import new_id, now_iso
from core.state.db import Database


def _norm(value: Lane | Runner | str | None) -> str | None:
    """Normalisasi enum kontrak (StrEnum) atau string menjadi nilai kolom."""
    if value is None:
        return None
    return value.value if isinstance(value, Lane | Runner) else str(value)


class QueueRepo:
    """CRUD task_queue: enqueue idempoten, pop prioritas, aging, depth per lane."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def enqueue(
        self,
        node_id: str,
        lane: Lane | str,
        priority: float,
        runner: Runner | str | None,
        ready_at: str | None = None,
    ) -> str:
        """Masukkan node ke antrean; IDEMPOTEN: node yang masih terantre
        tidak diduplikasi — return task_id baris yang sudah ada."""
        lane_val = _norm(lane) or ""
        runner_val = _norm(runner)
        ts = now_iso()
        ready = ready_at if ready_at is not None else ts
        # INSERT kondisional: hanya bila node belum ada di antrean (satu statement
        # atomik — aman terhadap race walau lock writer dilepas antar statement).
        self.db.execute(
            "INSERT INTO task_queue(id, node_id, lane, priority, ready_at, enqueued_at, runner)"
            " SELECT ?,?,?,?,?,?,?"
            " WHERE NOT EXISTS (SELECT 1 FROM task_queue WHERE node_id=?)",
            (new_id("task"), node_id, lane_val, priority, ready, ts, runner_val, node_id),
        )
        row = self.db.query_one("SELECT id FROM task_queue WHERE node_id=?", (node_id,))
        if row is None:  # pragma: no cover — INSERT di atas menjamin baris ada
            raise RuntimeError(f"enqueue gagal untuk node {node_id}")
        return row["id"]

    def pop_next(self, lane: Lane | str | None = None) -> dict[str, Any] | None:
        """Ambil + hapus baris prioritas tertinggi dengan ready_at <= sekarang.

        lane=None berarti semua lane. Return None bila antrean kosong / belum siap.
        """
        sql = "SELECT * FROM task_queue WHERE ready_at<=?"
        params: list[Any] = [now_iso()]
        lane_val = _norm(lane)
        if lane_val is not None:
            sql += " AND lane=?"
            params.append(lane_val)
        sql += " ORDER BY priority DESC, ready_at ASC, enqueued_at ASC, id ASC LIMIT 1"
        row = self.db.query_one(sql, params)
        if row is None:
            return None
        self.db.execute("DELETE FROM task_queue WHERE id=?", (row["id"],))
        return row

    def remove(self, node_id: str) -> None:
        """Hapus baris antrean milik node (mis. saat node dead_letter)."""
        self.db.execute("DELETE FROM task_queue WHERE node_id=?", (node_id,))

    def depth_by_lane(self) -> dict[str, int]:
        """Kedalaman antrean per lane (hanya lane yang terisi)."""
        rows = self.db.query_all(
            "SELECT lane, COUNT(*) AS n FROM task_queue GROUP BY lane ORDER BY lane ASC"
        )
        return {r["lane"]: int(r["n"]) for r in rows}

    def bump_priority(self, node_id: str, delta: float) -> None:
        """Aging: naikkan prioritas baris node sebesar delta (mencegah starvation)."""
        self.db.execute(
            "UPDATE task_queue SET priority=priority+? WHERE node_id=?", (delta, node_id)
        )
