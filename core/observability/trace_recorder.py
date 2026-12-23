"""trace_recorder — distributed tracing ringan ke tabel `distributed_traces` (Pilar 15).

Konsep mengikuti OpenTelemetry yang disederhanakan (ARCHITECTURE §6.15):
  - `trace_id` mengidentifikasi satu alur kerja end-to-end;
  - `span_id` satu unit kerja; `parent_span_id` menghubungkan span nested;
  - status span: "running" saat dibuka, lalu "ok" / "error" (atau "timeout"
    bila caller menentukan sendiri).

Semua akses DB lewat `Database` (core/state/db.py); kolom `attributes`
disimpan sebagai JSON string dan digabung (merge) saat span ditutup.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from core.ids import new_id, now_iso, parse_iso
from core.state.db import Database

logger = logging.getLogger("mais.trace")


def _dump(attributes: dict[str, Any] | None) -> str | None:
    """Serialisasi atribut ke JSON; None tetap None (kolom NULL)."""
    if attributes is None:
        return None
    return json.dumps(attributes, ensure_ascii=False, default=str)


def _load(raw: str | None) -> dict[str, Any] | None:
    """Decode JSON atribut; NULL → None, JSON rusak/non-dict → dict kosong."""
    if raw is None:
        return None
    try:
        val = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("attributes span bukan JSON valid: %r", raw[:64])
        return {}
    return val if isinstance(val, dict) else {}


class TraceRecorder:
    """Rekam span terdistribusi (start/end/trace) pada tabel distributed_traces."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ span
    def start_span(
        self,
        span_name: str,
        service_name: str,
        *,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> str:
        """Buka span baru berstatus "running"; kembalikan span_id.

        trace_id default `trace_<ULID>` baru; span_id juga dipakai sebagai
        PRIMARY KEY `id` baris (relasi 1:1, ULID unik per span).
        """
        trace = trace_id if trace_id is not None else new_id("trace_")
        span_id = new_id("span_")
        self.db.execute(
            """INSERT INTO distributed_traces
                   (id, trace_id, span_id, parent_span_id, span_name, service_name,
                    start_time, end_time, duration_ms, status, error_message, attributes)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                span_id,
                trace,
                span_id,
                parent_span_id,
                span_name,
                service_name,
                now_iso(),
                None,
                None,
                "running",
                None,
                _dump(attributes),
            ),
        )
        return span_id

    def end_span(
        self,
        span_id: str,
        *,
        status: str = "ok",
        error_message: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> float | None:
        """Tutup span: isi end_time, duration_ms (dari start_time), status, error.

        `attributes` digabung dengan atribut awal (last-writer-wins per key).
        Return durasi dalam milidetik; None bila span tidak ditemukan.
        """
        row = self.db.query_one(
            "SELECT start_time, attributes FROM distributed_traces WHERE span_id=?",
            (span_id,),
        )
        if row is None:
            logger.warning("end_span: span tidak ditemukan: %s", span_id)
            return None
        end = now_iso()
        duration_ms = max(
            0.0, (parse_iso(end) - parse_iso(row["start_time"])).total_seconds() * 1000.0
        )
        merged: dict[str, Any] = _load(row["attributes"]) or {}
        if attributes:
            merged.update(attributes)
        self.db.execute(
            """UPDATE distributed_traces
                  SET end_time=?, duration_ms=?, status=?, error_message=?, attributes=?
                WHERE span_id=?""",
            (
                end,
                int(round(duration_ms)),  # kolom duration_ms bertipe INTEGER (SCHEMAS §4)
                status,
                error_message,
                _dump(merged) if merged else row["attributes"],
                span_id,
            ),
        )
        return duration_ms

    @asynccontextmanager
    async def span(
        self, span_name: str, service_name: str, **kw: Any
    ) -> AsyncIterator[str]:
        """Async context manager: start_span → yield span_id → end_span.

        kwargs diteruskan ke start_span (trace_id, parent_span_id, attributes).
        Exception di blok → span ditutup status "error" + error_message lalu
        di-re-raise supaya jejak kegagalan tetap terekam.
        """
        span_id = await asyncio.to_thread(self.start_span, span_name, service_name, **kw)
        try:
            yield span_id
        except Exception as exc:
            await asyncio.to_thread(
                self.end_span, span_id, status="error", error_message=str(exc)
            )
            raise
        await asyncio.to_thread(self.end_span, span_id, status="ok")

    # ------------------------------------------------------------------ baca
    def trace_tree(self, trace_id: str) -> list[dict[str, Any]]:
        """Semua span satu trace terurut start_time (lalu id sebagai tie-breaker).

        Kolom `attributes` di-decode menjadi dict agar siap dipakai caller;
        relasi parent-child terbaca lewat `parent_span_id`.
        """
        rows = self.db.query_all(
            """SELECT * FROM distributed_traces WHERE trace_id=?
                ORDER BY start_time ASC, id ASC""",
            (trace_id,),
        )
        for row in rows:
            row["attributes"] = _load(row["attributes"])
        return rows
