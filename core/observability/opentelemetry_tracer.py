"""opentelemetry_tracer — ekspor span distributed_traces via OTLP/HTTP JSON (Fase 8).

TANPA dependensi SDK opentelemetry: payload OTLP/JSON dibangun manual dari tabel
`distributed_traces` lalu dikirim httpx POST ke endpoint (default collector
Jaeger all-in-one ``http://127.0.0.1:4318/v1/traces``).

Skema export:
  - Span selesai = status != 'running' AND end_time IS NOT NULL (trace_recorder
    memakai status "ok"/"error"/"timeout" — "completed" versi OTLP).
  - Cursor high-water mark (``last_id`` + ``last_start_time`` span terakhir yang
    sukses diekspor) disimpan di ``<state_dir>/otel_cursor.json``, ditulis
    atomik via ``core.paths.atomic_write_text``; ekspor gagal (non-2xx/transport
    error) TIDAK memajukan cursor → span tetap pending.
  - ``traceId``/``spanId``/``parentSpanId`` = sha256 hex dari ULID tabel
    (32-hex / 16-hex — OTLP/JSON menerima hex).
  - ``kind`` = 1 (INTERNAL); status map: ok→1 (OK), error/timeout→2 (ERROR).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import httpx

from core.config_loader import Settings
from core.ids import parse_iso
from core.paths import atomic_write_text
from core.state.db import Database

logger = logging.getLogger("mais.otel")

CURSOR_FILENAME = "otel_cursor.json"

# Map status span MAIS → kode status OTLP (0=UNSET, 1=OK, 2=ERROR).
_STATUS_CODE: dict[str, int] = {"ok": 1, "error": 2, "timeout": 2}


def _hex_id(raw: str, width: int) -> str:
    """Hash stabil ULID → hex (width 32 utk traceId, 16 utk spanId)."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:width]


def _to_nano(ts: str) -> int:
    """Timestamp ISO MAIS (now_iso) → epoch nanodetik."""
    return int(parse_iso(ts).timestamp() * 1_000_000_000)


class OtlpExporter:
    """Ambil span pending dari DB, kirim sebagai OTLP/HTTP JSON, lacak cursor."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._cfg = settings.observability.otel
        self._transport = transport  # None = transport nyata (produksi)
        self._cursor_path = settings.path("state") / CURSOR_FILENAME

    # ------------------------------------------------------------------ cursor

    def _read_cursor(self) -> dict[str, Any]:
        """Baca cursor; file hilang/rusak → dict kosong (export dari awal)."""
        try:
            data = json.loads(self._cursor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write_cursor(self, cursor: dict[str, Any]) -> None:
        atomic_write_text(
            self._cursor_path, json.dumps(cursor, ensure_ascii=False, indent=2) + "\n"
        )

    def _advance_cursor(self, spans: list[dict[str, Any]]) -> None:
        """Majukan cursor ke span TERAKHIR batch (urut start_time,id naik)."""
        last = spans[-1]
        cursor = self._read_cursor()
        cursor.update(
            {
                "last_id": str(last["id"]),
                "last_start_time": str(last["start_time"]),
                "exported_count": int(cursor.get("exported_count", 0)) + len(spans),
                "endpoint": self._cfg.endpoint,
            }
        )
        self._write_cursor(cursor)

    # ------------------------------------------------------------------ baca DB

    def fetch_pending(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Span selesai yang belum melewati cursor, terurut (start_time, id) naik."""
        limit = limit if limit is not None else self._cfg.batch_max_spans
        cursor = self._read_cursor()
        last_start, last_id = cursor.get("last_start_time"), cursor.get("last_id")
        if last_start and last_id:
            return self._db.query_all(
                """SELECT * FROM distributed_traces
                    WHERE status != 'running' AND end_time IS NOT NULL
                      AND (start_time > ? OR (start_time = ? AND id > ?))
                    ORDER BY start_time ASC, id ASC LIMIT ?""",
                (last_start, last_start, last_id, limit),
            )
        return self._db.query_all(
            """SELECT * FROM distributed_traces
                WHERE status != 'running' AND end_time IS NOT NULL
                ORDER BY start_time ASC, id ASC LIMIT ?""",
            (limit,),
        )

    # ------------------------------------------------------------------ payload

    def build_payload(self, spans: list[dict[str, Any]]) -> dict[str, Any]:
        """Konversi baris distributed_traces → struktur OTLP/JSON resourceSpans."""
        service = str(self._settings.meta.name)
        version = str(self._settings.meta.version)
        otel_spans: list[dict[str, Any]] = []
        for row in spans:
            attributes: list[dict[str, Any]] = [
                {"key": "mais.service_name",
                 "value": {"stringValue": str(row["service_name"])}},
            ]
            if row.get("attributes"):
                with contextlib.suppress(ValueError, TypeError):
                    parsed = json.loads(row["attributes"])
                    if isinstance(parsed, dict):
                        attributes.extend(
                            {"key": str(k), "value": {"stringValue": str(v)}}
                            for k, v in parsed.items()
                        )
            if row.get("error_message"):
                attributes.append(
                    {"key": "error.message",
                     "value": {"stringValue": str(row["error_message"])}},
                )
            span: dict[str, Any] = {
                "traceId": _hex_id(str(row["trace_id"]), 32),
                "spanId": _hex_id(str(row["span_id"]), 16),
                "name": str(row["span_name"]),
                "kind": 1,  # SPAN_KIND_INTERNAL
                "startTimeUnixNano": _to_nano(str(row["start_time"])),
                "endTimeUnixNano": _to_nano(str(row["end_time"] or row["start_time"])),
                "status": {"code": _STATUS_CODE.get(str(row["status"]), 0)},
                "attributes": attributes,
            }
            if row.get("parent_span_id"):
                span["parentSpanId"] = _hex_id(str(row["parent_span_id"]), 16)
            otel_spans.append(span)
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {"key": "service.name", "value": {"stringValue": service}},
                            {"key": "service.version", "value": {"stringValue": version}},
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "mais", "version": version},
                            "spans": otel_spans,
                        }
                    ],
                }
            ]
        }

    # ------------------------------------------------------------------ kirim

    async def export(self) -> int:
        """Kirim satu batch (maks batch_max_spans) ke endpoint OTLP.

        Return jumlah span yang sukses diekspor; gagal kirim (non-2xx atau
        transport error) → 0 dan cursor TIDAK maju (span tetap pending).
        """
        spans = await asyncio.to_thread(self.fetch_pending)
        if not spans:
            return 0
        payload = self.build_payload(spans)
        body = json.dumps(payload).encode("utf-8")
        try:
            async with httpx.AsyncClient(
                transport=self._transport, timeout=self._cfg.timeout_s
            ) as client:
                resp = await client.post(
                    self._cfg.endpoint,
                    content=body,
                    headers={"Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            logger.warning("export OTLP gagal (transport): %s — span tetap pending", exc)
            return 0
        if not 200 <= resp.status_code < 300:
            logger.warning(
                "export OTLP ditolak: HTTP %s — span tetap pending", resp.status_code
            )
            return 0
        await asyncio.to_thread(self._advance_cursor, spans)
        logger.info("export OTLP: %d span → %s", len(spans), self._cfg.endpoint)
        return len(spans)

    async def run(self, stop: asyncio.Event | None = None) -> int:
        """Loop ekspor periodik tiap export_interval_s hingga event `stop`.

        Tanpa `stop` → sekali export (dipakai CLI/wind-down).
        """
        exported = 0
        while True:
            exported += await self.export()
            if stop is None or stop.is_set():
                return exported
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._cfg.export_interval_s)

    @property
    def cursor_path(self) -> Path:
        """Path file cursor (utk inspeksi/test)."""
        return self._cursor_path
