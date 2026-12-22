"""events_repo — log event sistem ke tabel events (+ mirror ke std logging).

Konvensi `kind` (lihat EDGE_CASES & SCHEMAS): model_deprecated, zombie_killed,
rate_storm, bb_conflict, path_violation, session_recovered, security, dsb.
Event severity=security TIDAK PERNAH di-purge otomatis (SCHEMAS §13).
"""

from __future__ import annotations

import logging
from typing import Any

from core.contracts import Severity
from core.ids import now_iso, ulid
from core.state.db import Database

logger = logging.getLogger("mais.events")


class EventsRepo:
    """Tulis & baca event; seluruh modul memakai repo ini (bukan SQL manual)."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def log(
        self, kind: str, severity: Severity | str = "info", payload: dict[str, Any] | None = None
    ) -> str:
        """Catat satu event; kembalikan id-nya. Mirror ke std logging."""
        sev = Severity(str(severity)).value
        event_id = ulid()
        self.db.execute(
            "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
            (event_id, now_iso(), kind, sev, _json(payload)),
        )
        getattr(logger, "warning" if sev in ("warn", "error", "security") else "info")(
            "event %s [%s]: %s", kind, sev, payload or ""
        )
        return event_id

    async def alog(
        self, kind: str, severity: Severity | str = "info", payload: dict[str, Any] | None = None
    ) -> str:
        """Versi async dari log() via to_thread."""
        import asyncio

        return await asyncio.to_thread(self.log, kind, severity, payload)

    def recent(
        self,
        limit: int = 50,
        kind: str | None = None,
        severity: str | None = None,
    ) -> list[dict[str, Any]]:
        """Event terbaru, opsional difilter kind/severity."""
        sql = "SELECT * FROM events"
        where: list[str] = []
        params: list[Any] = []
        if kind:
            where.append("kind=?")
            params.append(kind)
        if severity:
            where.append("severity=?")
            params.append(severity)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(limit)
        return self.db.query_all(sql, params)


def _json(payload: dict[str, Any] | None) -> str | None:
    if payload is None:
        return None
    import json

    return json.dumps(payload, ensure_ascii=False, default=str)
