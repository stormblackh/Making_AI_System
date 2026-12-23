"""endurance_monitor — detak per jam untuk sesi 12 jam (Pilar 7, E-END-01/06).

Satu `hour_tick()` (dipanggil Sentinel tiap jam / saat quiet):
  (a) metrik  : MetricsHourly.record — tasks_done (dag_nodes 'passed' 1 jam
      terakhir), tasks_dlq ('dead_letter'), media_generated (artifacts),
      ram/disk bebas dari ResourceWatch bila disuntik;
  (b) jendela : usia sesi > settings.meta.session.window_hours → event
      `window_soft_limit` (warn); > hard_max_hours → event
      `window_hard_limit` (error) — dua kondisi independen, jadi sesi yang
      melewati batas keras menerbitkan keduanya (E-END-06);
  (c) decay   : episodic.archive_low_score() (E-MEM-01) → jumlah episode
      terarsip;
  (d) WAL     : db.wal_checkpoint (mode "quiet" dari
      settings.endurance.wal_checkpoint_truncate → PASSIVE, E-END-01);
  (e) backup  : db.backup_to ke paths.backups_dir/mais-<stempel>.db +
      purge_dir dengan keep_days x 86400 (E-END-04).
Return ringkasan {tasks_done, archived, backup_path, hours_elapsed}.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import core.paths as paths
from core.ids import now_iso, parse_iso
from core.memory import Embedder, EpisodicMemory, VectorStore
from core.observability.metrics_hourly import MetricsHourly
from core.state.checkpoint import CheckpointRepo

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

# Konstanta teknis murni: panjang jam dalam detik + format stempel backup.
HOUR_S = 3600.0
DAY_S = 86400.0
_BACKUP_STAMP_FMT = "%Y%m%dT%H%M%S"


def _iso_from_epoch(epoch_s: float) -> str:
    """Format epoch detik → timestamp ISO ala now_iso (standar kolom DB)."""
    return (
        datetime.fromtimestamp(epoch_s, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    )


class EnduranceMonitor:
    """Rutinitas maintenance jam-an: metrik, jendela sesi, decay, WAL, backup."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        reswatch: Any | None = None,
        metrics: MetricsHourly | None = None,
        episodic: EpisodicMemory | None = None,
        checkpoint: CheckpointRepo | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        # Probe perangkat keras (psutil) — opsional agar test deterministik.
        self.reswatch = reswatch
        self._metrics = metrics
        self._episodic = episodic
        self._checkpoint = checkpoint

    # ------------------------------------------------------------- lazy property

    @property
    def metrics(self) -> MetricsHourly:
        """Agregator metrics_hourly; default dibangun dari db."""
        if self._metrics is None:
            self._metrics = MetricsHourly(self.db)
        return self._metrics

    @property
    def episodic(self) -> EpisodicMemory:
        """Memori episodik untuk decay job; default embedder hashing (offline)."""
        if self._episodic is None:
            embedder = Embedder(self.settings, engine=None)
            self._episodic = EpisodicMemory(self.db, embedder, VectorStore(self.db))
        return self._episodic

    @property
    def checkpoint(self) -> CheckpointRepo:
        """Repo cekpoin untuk membaca sesi terakhir."""
        if self._checkpoint is None:
            self._checkpoint = CheckpointRepo(self.db)
        return self._checkpoint

    # ------------------------------------------------------------- internal

    async def _session_started_iso(self) -> str | None:
        """Waktu mulai sesi: state['started'] cekpoin 'session', else created_at."""
        ckpt = await asyncio.to_thread(self.checkpoint.latest, "session")
        if ckpt is None:
            return None
        state = ckpt.get("state_json")
        started = state.get("started") if isinstance(state, dict) else None
        if started:
            return str(started)
        created = ckpt.get("created_at")
        return str(created) if created else None

    async def _record_metrics(self, cutoff_iso: str) -> dict[str, int]:
        """(a) Hitung aktivitas 1 jam terakhir lalu UPSERT metrics_hourly."""
        done_row = await self.db.aquery_one(
            "SELECT COUNT(*) AS n FROM dag_nodes WHERE state='passed' AND updated_at >= ?",
            (cutoff_iso,),
        )
        dlq_row = await self.db.aquery_one(
            "SELECT COUNT(*) AS n FROM dag_nodes WHERE state='dead_letter'"
            " AND updated_at >= ?",
            (cutoff_iso,),
        )
        media_row = await self.db.aquery_one(
            "SELECT COUNT(*) AS n FROM artifacts WHERE created_at >= ?", (cutoff_iso,)
        )
        ram_free_mb: float | None = None
        disk_free_mb: float | None = None
        if self.reswatch is not None:
            snap = await asyncio.to_thread(self.reswatch.sample)
            ram_free_mb = float(snap.ram_avail_mb)
            # ResourceSnapshot menyimpan persen disk; kolom disk_free_mb hanya
            # diisi bila probe menyediakan nilai MB (getattr toleran untuk fake).
            disk_free_mb = getattr(snap, "disk_free_mb", None)
        await asyncio.to_thread(
            self.metrics.record,
            tasks_done=int(done_row["n"] or 0) if done_row else 0,
            tasks_dlq=int(dlq_row["n"] or 0) if dlq_row else 0,
            media_generated=int(media_row["n"] or 0) if media_row else 0,
            ram_free_mb=ram_free_mb,
            disk_free_mb=disk_free_mb,
        )
        return {
            "tasks_done": int(done_row["n"] or 0) if done_row else 0,
        }

    async def _check_session_window(self, started_iso: str) -> float:
        """(b) Terbitkan event jendela sesi bila usia melewati batas konfigurasi."""
        now = now_iso()
        hours = max(
            0.0, (parse_iso(now) - parse_iso(started_iso)).total_seconds() / HOUR_S
        )
        window_h = float(self.settings.meta.session.window_hours)
        hard_h = float(self.settings.meta.session.hard_max_hours)
        if hours > window_h:
            await self.events.alog(
                "window_soft_limit",
                "warn",
                {"hours_elapsed": round(hours, 2), "window_hours": window_h},
            )
        if hours > hard_h:
            await self.events.alog(
                "window_hard_limit",
                "error",
                {"hours_elapsed": round(hours, 2), "hard_max_hours": hard_h},
            )
        return hours

    # ------------------------------------------------------------- API publik

    async def hour_tick(self, *, session_started_iso: str | None = None) -> dict[str, Any]:
        """Satu detik maintenance jam-an; return ringkasan kampanye ini."""
        # (a) metrik jam berjalan.
        cutoff_iso = _iso_from_epoch(parse_iso(now_iso()).timestamp() - HOUR_S)
        counts = await self._record_metrics(cutoff_iso)

        # (b) jendela sesi 12/14 jam (E-END-06).
        started = session_started_iso or await self._session_started_iso()
        hours_elapsed: float | None = None
        if started is not None:
            hours_elapsed = await self._check_session_window(started)

        # (c) decay memori episodik (E-MEM-01).
        archived = int(await asyncio.to_thread(self.episodic.archive_low_score))

        # (d) cekpoin WAL — "quiet" berarti PASSIVE (E-END-01).
        truncate = self.settings.endurance.wal_checkpoint_truncate.strip().lower() != "quiet"
        await asyncio.to_thread(self.db.wal_checkpoint, truncate=truncate)

        # (e) backup harian + purge cadangan kedaluwarsa (E-END-04).
        backup_dir = self.settings.path(self.settings.paths.backups_dir)
        stamp = datetime.now(UTC).strftime(_BACKUP_STAMP_FMT)
        backup_path = await asyncio.to_thread(
            self.db.backup_to, backup_dir / f"mais-{stamp}.db"
        )
        keep_s = float(self.settings.endurance.backup.keep_days) * DAY_S
        await asyncio.to_thread(paths.purge_dir, backup_dir, keep_s)

        return {
            "tasks_done": counts["tasks_done"],
            "archived": archived,
            "backup_path": str(backup_path),
            "hours_elapsed": hours_elapsed,
        }
