"""blackboard — single-writer + optimistic-lock untuk delta field node (E-SW-06).

Satu-satunya jalur penulisan delta field dag_nodes (di luar kolom state yang
dikelola DagRepo.transition). Keeper menolak field di luar whitelist, menjalankan
apply secara serial (asyncio.Lock), dan menyelesaikan konflik versi dengan
rebase last-writer-wins-per-field + event `bb_conflict` (severity warn).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from core.contracts import BlackboardDelta
from core.ids import now_iso
from core.state.dag_repo import decode_node_row
from core.state.db import Database
from core.state.events_repo import EventsRepo

# Field yang boleh diubah lewat delta (kolom dag_nodes non-state).
MUTABLE_FIELDS: frozenset[str] = frozenset(
    {
        "title",
        "skill_refs",
        "est_cost",
        "result_summary",
        "assigned_worker",
        "model_used",
        "debate_depth",
        "stall_since",
        "acceptance_criteria",
    }
)
# Subset yang boleh di-NULL-kan via tombstones (kolom nullable di skema).
NULLABLE_FIELDS: frozenset[str] = frozenset(
    {"skill_refs", "result_summary", "assigned_worker", "model_used", "stall_since"}
)
# Field berformat JSON list/dict di kolom DB.
_JSON_FIELDS: frozenset[str] = frozenset({"skill_refs", "acceptance_criteria", "est_cost"})
_INT_FIELDS: frozenset[str] = frozenset({"debate_depth"})


def _validate_fields(fields: dict[str, Any]) -> None:
    """Tolak field di luar whitelist / tipe yang jelas salah (Keeper -> NACK)."""
    unknown = set(fields) - MUTABLE_FIELDS
    if unknown:
        raise ValueError(f"field delta tidak diizinkan: {sorted(unknown)}")
    for name, value in fields.items():
        if name in _JSON_FIELDS and not isinstance(value, list | dict):
            raise ValueError(f"field {name} harus list/dict")
        elif name in _INT_FIELDS and not isinstance(value, int):
            raise ValueError(f"field {name} harus int")
        elif (
            name not in _JSON_FIELDS and name not in _INT_FIELDS and not isinstance(value, str)
        ):
            raise ValueError(f"field {name} harus str")


def _encode(name: str, value: Any) -> Any:
    """Ubah nilai Python menjadi nilai kolom (JSON untuk field list/dict)."""
    return json.dumps(value, ensure_ascii=False) if name in _JSON_FIELDS else value


class BlackboardKeeper:
    """Penjaga tunggal state node: apply delta terversi, serial per event loop."""

    def __init__(self, db: Database, events: EventsRepo) -> None:
        self.db = db
        self.events = events
        self._lock = asyncio.Lock()

    async def apply(self, delta: BlackboardDelta) -> dict[str, Any]:
        """Apply satu delta; return {'status','version'}.

        - version cocok -> fields diterapkan, version+1, status 'applied'.
        - version basi  -> REBASE last-writer-wins-per-field (nilai delta tetap
          menang per field), version=current+1, status 'rebased',
          event bb_conflict (severity warn).
        Field di luar whitelist / tombstone ilegal -> ValueError (pemanggil
        membalik NACK ke pengirim, SCHEMAS §7).
        """
        _validate_fields(delta.fields)
        tombstones = delta.tombstones or []
        bad = [t for t in tombstones if t not in NULLABLE_FIELDS]
        if bad:
            raise ValueError(f"tombstone tidak diizinkan: {bad}")

        async with self._lock:
            row = await self.db.aquery_one(
                "SELECT * FROM dag_nodes WHERE id=?", (delta.node_id,)
            )
            if row is None:
                raise ValueError(f"node {delta.node_id} tidak ditemukan")
            current_version = int(row["version"])

            # last-writer-wins-per-field: fields delta dulu, tombstone menimpa NULL.
            applied: dict[str, Any] = {
                name: _encode(name, value) for name, value in delta.fields.items()
            }
            for name in tombstones:
                applied[name] = None
            new_version = current_version + 1
            sets = [f"{name}=?" for name in applied]
            sets.extend(["version=?", "updated_at=?"])
            params: list[Any] = [*applied.values(), new_version, now_iso()]
            await self.db.atransaction(
                [
                    (
                        f"UPDATE dag_nodes SET {', '.join(sets)} WHERE id=?",
                        (*params, delta.node_id),
                    )
                ]
            )

            if delta.version == current_version:
                return {"status": "applied", "version": new_version}
            # REBASE: versi delta basi — catat konflik, fields tetap diterapkan.
            await self.events.alog(
                "bb_conflict",
                "warn",
                {
                    "node_id": delta.node_id,
                    "delta_version": delta.version,
                    "current_version": current_version,
                    "fields": sorted(delta.fields),
                    "tombstones": sorted(tombstones),
                },
            )
            return {"status": "rebased", "version": new_version}

    def get(self, node_id: str) -> dict[str, Any] | None:
        """Baca node segar (kolom JSON ter-decode); None bila tidak ada."""
        row = self.db.query_one("SELECT * FROM dag_nodes WHERE id=?", (node_id,))
        return decode_node_row(row) if row else None
