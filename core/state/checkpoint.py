"""checkpoint — jurnal cekpoin tabel checkpoints (SCHEMAS §6, E-END-04).

Kind yang dipakai sistem:
  - 'node'      : ditulis DagRepo.transition (otomatis, bagian transaksi).
  - 'heartbeat' : ditulis Sentinel tiap settings.endurance.checkpoint.heartbeat_s.
  - 'session'   : ditulis saat boot / wind-down; dibaca crash-recovery langkah 2.
  - 'final'     : akhir misi.
"""

from __future__ import annotations

import json
from typing import Any

from core.ids import new_id, now_iso
from core.state.db import Database


def decode_ckpt_row(row: dict[str, Any]) -> dict[str, Any]:
    """Decode state_json sebuah baris checkpoints menjadi dict."""
    out = dict(row)
    raw = out.get("state_json")
    out["state_json"] = json.loads(raw) if raw else {}
    return out


class CheckpointRepo:
    """Tulis & baca cekpoin; satu-satunya jalur penulisan tabel checkpoints
    di luar jurnal transisi node (yang menulis langsung dalam transaksinya)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def write(
        self,
        kind: str,
        mission_id: str | None = None,
        node_id: str | None = None,
        state: dict[str, Any] | None = None,
    ) -> str:
        """Tulis satu cekpoin; return id-nya. state diserialisasi ke state_json."""
        ckpt_id = new_id("ckpt")
        self.db.execute(
            "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json,"
            " wal_lsn, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                ckpt_id,
                kind,
                mission_id,
                node_id,
                json.dumps(state or {}, ensure_ascii=False, default=str),
                None,
                now_iso(),
            ),
        )
        return ckpt_id

    def latest(self, kind: str) -> dict[str, Any] | None:
        """Cekpoin terakhir untuk kind (created_at desc, tie-break ULID desc)."""
        row = self.db.query_one(
            "SELECT * FROM checkpoints WHERE kind=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (kind,),
        )
        return decode_ckpt_row(row) if row else None

    def since(self, kind: str, since_ts: str) -> list[dict[str, Any]]:
        """Semua cekpoin kind sejak timestamp ISO (inklusif), kronologis."""
        rows = self.db.query_all(
            "SELECT * FROM checkpoints WHERE kind=? AND created_at>=?"
            " ORDER BY created_at ASC, id ASC",
            (kind, since_ts),
        )
        return [decode_ckpt_row(r) for r in rows]
