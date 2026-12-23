"""guardrail_repo — tulis & baca tabel ``guardrail_events`` (Fase 8, E-OBS-01/02).

Mirror gaya ``events_repo``: semua penulisan tabel state lewat repo ini
(single-writer discipline, CONVENTIONS §4.2); versi async via
``asyncio.to_thread``. Teks input/output TIDAK PERNAH disimpan — pemanggil
menyimpan ``input_hash``/``output_hash`` (SHA-256 16 hex char), detail
audit sebagai JSON string di kolom ``details``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from core.ids import now_iso, ulid
from core.state.db import Database

logger = logging.getLogger("mais.guardrails")


class GuardrailRepo:
    """Tulis & baca guardrail_events; seluruh modul memakai repo ini."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def record(
        self,
        guardrail_type: str,
        action_taken: str,
        confidence: float,
        *,
        input_hash: str | None = None,
        output_hash: str | None = None,
        agent_id: str | None = None,
        mission_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> str:
        """Catat satu kejadian guardrail; kembalikan id ULID-nya."""
        event_id = ulid()
        self.db.execute(
            "INSERT INTO guardrail_events(id, guardrail_type, input_hash, output_hash,"
            " action_taken, confidence, agent_id, mission_id, timestamp, details)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                guardrail_type,
                input_hash,
                output_hash,
                action_taken,
                float(confidence),
                agent_id,
                mission_id,
                now_iso(),
                _json(details),
            ),
        )
        logger.info(
            "guardrail %s [%s] confidence=%.3f mission=%s agent=%s",
            guardrail_type,
            action_taken,
            confidence,
            mission_id,
            agent_id,
        )
        return event_id

    async def arecord(
        self,
        guardrail_type: str,
        action_taken: str,
        confidence: float,
        *,
        input_hash: str | None = None,
        output_hash: str | None = None,
        agent_id: str | None = None,
        mission_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> str:
        """Versi async dari record() via to_thread."""
        return await asyncio.to_thread(
            self.record,
            guardrail_type,
            action_taken,
            confidence,
            input_hash=input_hash,
            output_hash=output_hash,
            agent_id=agent_id,
            mission_id=mission_id,
            details=details,
        )

    def recent(
        self, limit: int = 50, guardrail_type: str | None = None
    ) -> list[dict[str, Any]]:
        """Kejadian guardrail terbaru, opsional difilter guardrail_type."""
        sql = "SELECT * FROM guardrail_events"
        params: list[Any] = []
        if guardrail_type:
            sql += " WHERE guardrail_type=?"
            params.append(guardrail_type)
        sql += " ORDER BY timestamp DESC, id DESC LIMIT ?"
        params.append(limit)
        return self.db.query_all(sql, params)

    def count_by_type(self) -> dict[str, int]:
        """Agregat jumlah kejadian per guardrail_type."""
        rows = self.db.query_all(
            "SELECT guardrail_type, COUNT(*) AS n FROM guardrail_events"
            " GROUP BY guardrail_type ORDER BY n DESC"
        )
        return {str(r["guardrail_type"]): int(r["n"]) for r in rows}


def _json(details: dict[str, Any] | None) -> str | None:
    """Serialisasi details ke JSON string (kolom TEXT)."""
    if details is None:
        return None
    return json.dumps(details, ensure_ascii=False, default=str)
