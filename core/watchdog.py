"""watchdog — detak pemantauan swarm internal: heartbeat, node stalled, zombie,
resource level (ARCHITECTURE §6.7/§13a, EDGE_CASES E-LOC-01/03/04).

Satu `tick()` mengumpulkan laporan sekali pandang:
  (a) heartbeat : checkpoint kind 'heartbeat' terakhir lebih tua dari
      2 x settings.endurance.checkpoint.heartbeat_s → event `heartbeat_stale`
      (warn) — indikasi loop utama macet (E-END-04);
  (b) stalled   : dag_nodes 'running' yang updated_at-nya lebih tua dari
      (hard_timeouts.sandbox_s + margin 60 s) → event `node_stalled` (warn,
      payload node_ids) — kandidat reaper/intervensi self-healing;
  (c) reaper    : reaper.sweep() (bila disuntik) → zombies_killed (E-LOC-01);
  (d) reswatch  : reswatch.check() (bila disuntik) → level resource terkini.

`loop_once()` adalah pembungkus tipis tick() tanpa loop tak berujung —
pemanggil (Sentinel/scheduler) menentukan ritme pemanggilan sendiri.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from core.ids import parse_iso
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

# Margin teknis (detik) di atas hard timeout sandbox sebelum node 'running'
# dianggap stalled — memberi rumah bagi transisi normal yang lambat.
STALL_GRACE_S = 60.0
# Heartbeat dianggap basi bila lebih tua dari faktor ini x interval konfigurasi.
HEARTBEAT_STALE_FACTOR = 2.0


class Watchdog:
    """Pemantau berkala kesehatan loop swarm — satu tick = satu laporan."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        reaper: Any | None = None,
        reswatch: Any | None = None,
        checkpoint: CheckpointRepo | None = None,
        dag: DagRepo | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        # Komponen opsional — None berarti fitur terkait dilewati tick ini.
        self.reaper = reaper
        self.reswatch = reswatch
        self.checkpoint = checkpoint if checkpoint is not None else CheckpointRepo(db)
        # Repo DAG disuntikkan agar pemanggil lanjutan (intervensi node stalled)
        # bisa berbagi instance dengan scheduler/self-healing.
        self.dag = dag if dag is not None else DagRepo(db)
        self._clock = clock
        # Offset teknis: domain clock (bisa monotonic palsu di test) diselaraskan
        # ke epoch agar komparabel dengan kolom ISO (updated_at/created_at).
        self._clock_epoch_offset = time.time() - clock()

    # ------------------------------------------------------------- internal

    def _now_epoch(self) -> float:
        """Waktu kini (detik epoch) pada domain clock yang disuntik."""
        return self._clock() + self._clock_epoch_offset

    async def _check_heartbeat(self) -> bool:
        """(a) True bila heartbeat masih segar (atau memang belum ada)."""
        stale_after_s = HEARTBEAT_STALE_FACTOR * float(
            self.settings.endurance.checkpoint.heartbeat_s
        )
        ckpt = await asyncio.to_thread(self.checkpoint.latest, "heartbeat")
        if ckpt is None:
            return True  # belum pernah berdetak — bukan bukti macet
        age_s = self._now_epoch() - parse_iso(str(ckpt["created_at"])).timestamp()
        if age_s > stale_after_s:
            await self.events.alog(
                "heartbeat_stale",
                "warn",
                {"age_s": round(age_s, 1), "stale_after_s": stale_after_s},
            )
            return False
        return True

    async def _find_stalled(self) -> list[str]:
        """(b) Node 'running' yang updated_at-nya lebih tua dari batas stall."""
        stall_after_s = (
            float(self.settings.local_resources.hard_timeouts.sandbox_s) + STALL_GRACE_S
        )
        cutoff = self._now_epoch() - stall_after_s
        rows = await self.db.aquery_all(
            "SELECT id, updated_at FROM dag_nodes WHERE state='running'"
            " ORDER BY created_at ASC, id ASC"
        )
        stalled = [
            str(row["id"])
            for row in rows
            if parse_iso(str(row["updated_at"])).timestamp() < cutoff
        ]
        if stalled:
            await self.events.alog(
                "node_stalled",
                "warn",
                {"node_ids": stalled, "stall_after_s": stall_after_s},
            )
        return stalled

    # ------------------------------------------------------------- API publik

    async def tick(self) -> dict[str, Any]:
        """Kumpulkan satu laporan watchdog {heartbeat_ok, stalled_nodes,
        zombies_killed, resource_level} + event bila ada anomali."""
        report: dict[str, Any] = {
            "heartbeat_ok": await self._check_heartbeat(),
            "stalled_nodes": await self._find_stalled(),
            "zombies_killed": 0,
            "resource_level": None,
        }
        # (c) sweep zombie proses lokal (E-LOC-01) — hanya bila reaper disuntik.
        if self.reaper is not None:
            report["zombies_killed"] = int(await self.reaper.sweep())
        # (d) cuplikan resource + alarm transisi (E-LOC-03/04/06).
        if self.reswatch is not None:
            snap = await asyncio.to_thread(self.reswatch.check)
            report["resource_level"] = str(snap.level)
        return report

    async def loop_once(self) -> dict[str, Any]:
        """Pembungkus tipis tick() — satu iterasi, tanpa loop tak berujung."""
        return await self.tick()
