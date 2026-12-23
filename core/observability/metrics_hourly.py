"""metrics_hourly — agregasi metrik per jam ke tabel `metrics_hourly` (SCHEMAS §13).

Statistik LLM (rpm/calls/429/tokens) dihitung ulang (recompute) dari tabel
`llm_calls` pada rentang jam bersangkutan; tasks/media/disk/ram di-UPSERT
oleh caller (Sentinel) secara akumulatif. Kunci jam memakai format ISO jam,
mis. `2026-12-21T14:00:00`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from core.ids import now_iso, parse_iso
from core.state.db import Database


def hour_key(ts: str) -> str:
    """Kunci jam (ISO, tanpa zona) dari timestamp ISO apa pun dalam jam itu.

    Catatan penyimpangan kecil: spesifikasi menulis `ts[:13]+"00:00"` — itu
    menghasilkan string tanpa titik dua (bukan ISO). Interpretasi yang benar
    sesuai maksud "format ISO jam" (SCHEMAS §4) adalah `ts[:13] + ":00:00"`,
    dan itulah yang dihasilkan fungsi ini.
    """
    return parse_iso(ts).replace(minute=0, second=0, microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def _hour_bounds(ts: str) -> tuple[str, str]:
    """Batasi bawah & atas rentang jam: [jam ini, jam berikutnya)."""
    start = parse_iso(ts).replace(minute=0, second=0, microsecond=0)
    end: datetime = start + timedelta(hours=1)
    return (
        start.strftime("%Y-%m-%dT%H:%M:%S"),
        end.strftime("%Y-%m-%dT%H:%M:%S"),
    )


class MetricsHourly:
    """Agregasi llm_calls per jam + UPSERT baris metrics_hourly."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def aggregate(self, *, ts: str | None = None) -> dict[str, Any]:
        """Hitung statistik llm_calls pada jam milik `ts` (default sekarang).

        Return: {hour, total_calls, calls_429, rpm_avg, tokens_in, tokens_out}.
        rpm_avg = total_calls / 60.0 (rata-rata per menit dalam satu jam).
        """
        ts = ts if ts is not None else now_iso()
        hour, hour_end = _hour_bounds(ts)
        row = (
            self.db.query_one(
                """SELECT COUNT(*) AS total_calls,
                          COALESCE(SUM(CASE WHEN http_status=429 THEN 1 ELSE 0 END), 0)
                              AS calls_429,
                          COALESCE(SUM(COALESCE(prompt_tokens, 0)), 0) AS tokens_in,
                          COALESCE(SUM(COALESCE(output_tokens, 0)), 0) AS tokens_out
                     FROM llm_calls
                    WHERE started_at >= ? AND started_at < ?""",
                (hour, hour_end),
            )
            or {}
        )
        total = int(row.get("total_calls") or 0)
        return {
            "hour": hour,
            "total_calls": total,
            "calls_429": int(row.get("calls_429") or 0),
            "rpm_avg": total / 60.0,
            "tokens_in": int(row.get("tokens_in") or 0),
            "tokens_out": int(row.get("tokens_out") or 0),
        }

    def record(
        self,
        *,
        ts: str | None = None,
        tasks_done: int = 0,
        tasks_dlq: int = 0,
        media_generated: int = 0,
        ram_free_mb: float | None = None,
        disk_free_mb: float | None = None,
    ) -> dict[str, Any]:
        """UPSERT baris metrics_hourly untuk jam milik `ts`; return baris akhir.

        Kebijakan kolom saat konflik `hour`:
          - rpm_avg/total_calls/calls_429/tokens_* : RECOMPUTE (menimpa);
          - tasks_done/tasks_dlq/media_generated  : AKUMULASI (ditambah);
          - ram_free_mb/disk_free_mb              : menimpa hanya bila tidak None.
        """
        agg = self.aggregate(ts=ts)
        self.db.execute(
            """INSERT INTO metrics_hourly
                   (hour, rpm_avg, total_calls, calls_429, tokens_in, tokens_out,
                    tasks_done, tasks_dlq, media_generated, disk_free_mb, ram_free_mb)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(hour) DO UPDATE SET
                   rpm_avg         = excluded.rpm_avg,
                   total_calls     = excluded.total_calls,
                   calls_429       = excluded.calls_429,
                   tokens_in       = excluded.tokens_in,
                   tokens_out      = excluded.tokens_out,
                   tasks_done      = COALESCE(metrics_hourly.tasks_done, 0)
                                     + excluded.tasks_done,
                   tasks_dlq       = COALESCE(metrics_hourly.tasks_dlq, 0)
                                     + excluded.tasks_dlq,
                   media_generated = COALESCE(metrics_hourly.media_generated, 0)
                                     + excluded.media_generated,
                   disk_free_mb    = COALESCE(excluded.disk_free_mb,
                                     metrics_hourly.disk_free_mb),
                   ram_free_mb     = COALESCE(excluded.ram_free_mb,
                                     metrics_hourly.ram_free_mb)""",
            (
                agg["hour"],
                agg["rpm_avg"],
                agg["total_calls"],
                agg["calls_429"],
                agg["tokens_in"],
                agg["tokens_out"],
                tasks_done,
                tasks_dlq,
                media_generated,
                disk_free_mb,
                ram_free_mb,
            ),
        )
        row = self.db.query_one("SELECT * FROM metrics_hourly WHERE hour=?", (agg["hour"],))
        assert row is not None, "baris metrics_hourly baru saja di-UPSERT"
        return row

    def snapshot(self, hours: int = 24) -> list[dict[str, Any]]:
        """N baris terbaru (jam terbaru duluan), untuk dashboard/Sentinel."""
        return self.db.query_all(
            "SELECT * FROM metrics_hourly ORDER BY hour DESC LIMIT ?", (hours,)
        )
