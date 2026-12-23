"""graceful_degradation — jembatan metrik resource → aksi ladder (E-OBS-03).

Catatan pemetaan modul (penting untuk pembaca berikutnya): spesifikasi Fase 8
menyebut "SelfHealingLadder L0-L4 di core/self_healing.py". Di repo nyata,
otoritas ladder L0-L4 (reduce_parallelism → freeze_media → skeleton →
safe_stop) adalah kelas ``Sentinel`` (core/swarm/sentinel.py); file
core/self_healing.py memuat ACTION_LADDER per kode error E-XXX (pemulihan
node, ``RetryAction``) yang berbeda domain. Modul ini ME-REUSE ``Sentinel``
(bukan menduplikasi ladder): supervisor menghidupinya lewat siklus publik
``Sentinel.evaluate()`` dengan adapter reswatch, sehingga logika anak tangga,
streak pemulihan (N=2), penamaan level, dan event degrade/recover tetap
satu implementasi.

Alur satu ``tick(metrics)``:
  ResourceSnapshot (ram/disk/antrean) → klasifikasi level reswatch
  ("critical" / "ok" / "floor") → ``Sentinel.evaluate()`` (eskalasi satu anak
  tangga per tick kritis; de-eskalasi setelah 2 tick sehat berturut-turut;
  heartbeat checkpoint per siklus) → event ``ladder_transition`` (warn) untuk
  setiap transisi → koordinasi efek samping:
    - level >= "reduce_parallelism" → ``BulkheadManager.set_scale(0.5)``
      (slot efektif seluruh lane dibagi dua; pulih → ``set_scale(1.0)``);
    - level >= "skeleton" → ``BackpressureController.set_reject_non_vip(True)``
      (tugas baru non-VIP ditolak, VIP tetap dievaluasi; pulih → False).

Ambang eskalasi (settings.local_resources + settings.backpressure):
  ram_available_mb < ram_critical_mb ATAU disk_percent > disk_critical_pct
  ATAU queue_total_depth >= queue_reject_at → kritis.
Ambang pemulihan (semua harus dipenuhi selama 2 tick berturut-turut):
  ram_available_mb >= ram_floor_mb, disk_percent <= disk_high_pct,
  queue_total_depth < queue_high_watermark. ``cpu_percent``/``ram_percent``
  hanya informasional (tidak ada ambangnya di SSOT config).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypeAlias

from pydantic import BaseModel, Field

from core.localguard.reswatch import ResourceSnapshot as ReswatchSnapshot
from core.swarm.sentinel import LEVEL_NORMAL, Sentinel

if TYPE_CHECKING:
    from core.backpressure import BackpressureController
    from core.bulkhead import BulkheadManager
    from core.config_loader import Settings
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

#: Nilai level ladder: "L0" (LEVEL_NORMAL) atau nama anak tangga SSOT
#: (settings.endurance.degrade_ladder) — persis keluaran ``Sentinel.level()``.
LadderAction: TypeAlias = str

# Faktor pengali slot bulkhead saat ladder >= "reduce_parallelism".
REDUCE_FACTOR = 0.5


class ResourceSnapshot(BaseModel):
    """Metrik gabungan satu tick supervisor: resource lokal + kedalaman antrean."""

    ram_available_mb: float = 8192.0
    ram_percent: float = 0.0  # informasional — tanpa ambang di SSOT
    cpu_percent: float = 0.0  # informasional (deteksi E-OBS-03) — tanpa ambang
    disk_percent: float = 10.0  # pemakaian disk % (bukan persen bebas)
    queue_total_depth: int = 0
    lane_depths: dict[str, int] = Field(default_factory=dict)


class _QueueAwareWatch:
    """Adapter ResourceWatch: ``check()`` mengembalikan snapshot reswatch hasil
    klasifikasi metrik terakhir supervisor — sehingga transisi ladder HANYA
    lewat siklus publik ``Sentinel.evaluate()`` (tanpa menyentuh API privat
    Sentinel). Duck-type kompatibel dengan ResourceWatch (metode ``check``).
    """

    def __init__(self) -> None:
        self.latest: ReswatchSnapshot | None = None

    def check(self) -> ReswatchSnapshot:
        if self.latest is not None:
            return self.latest
        # Belum ada tick: baseline sehat (ala ResourceWatch yang mulai dari "ok").
        return ReswatchSnapshot(ram_avail_mb=1_000_000.0, disk_free_pct=100.0)


class DegradationSupervisor:
    """Bridge metrik resource/antrean → ladder + koordinasi bulkhead/backpressure.

    Berdiri sendiri (bulkhead/backpressure opsional), tetapi koordinasi penuh
    terjadi bila keduanya disuntikkan — integrator pusat (pool/orchestrator)
    yang memasangnya saat wiring produksi.
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        sentinel: Sentinel | None = None,
        bulkhead: BulkheadManager | None = None,
        backpressure: BackpressureController | None = None,
    ) -> None:
        self.settings = settings
        self.events = events
        self.bulkhead = bulkhead
        self.backpressure = backpressure
        self._watch = _QueueAwareWatch()
        # Sentinel di-reuse sebagai otoritas ladder. Instance injeksi yang
        # masih polos (reswatch=None) diikat ke adapter supervisor; instance
        # yang sudah punya reswatch/steering tetap sebagaimana adanya (siklus
        # evaluate()-nya yang dipakai — steering/jendela sesi ikut berjalan).
        if sentinel is not None:
            self.sentinel = sentinel
            if self.sentinel.reswatch is None:
                self.sentinel.reswatch = self._watch
        else:
            self.sentinel = Sentinel(
                settings, db, events, reswatch=self._watch, session_memory=None
            )
        self._ladder = [str(r) for r in settings.endurance.degrade_ladder]
        self._scaled = False  # bulkhead sedang di-set_scale(REDUCE_FACTOR)?
        self._reject_only = False  # backpressure sedang reject-only non-VIP?

    # ------------------------------------------------------------- API publik

    def level(self) -> LadderAction:
        """Level ladder saat ini (delegasi Sentinel)."""
        return self.sentinel.level()

    def at_or_above(self, rung: str) -> bool:
        """True bila level saat ini mencapai/melewati anak tangga ``rung``."""
        pos = self._rung_pos(rung)
        return pos >= 0 and self._level_index(self.level()) >= pos + 1

    async def tick(self, metrics: ResourceSnapshot) -> LadderAction:
        """Satu siklus supervisor: klasifikasi → Sentinel.evaluate → transisi.

        Return level ladder setelah siklus (string "L0" atau nama anak tangga).
        """
        self._watch.latest = ReswatchSnapshot(
            ram_avail_mb=metrics.ram_available_mb,
            disk_free_pct=100.0 - metrics.disk_percent,
            thermal_c=None,
            level=self._classify(metrics),
        )
        before = self.sentinel.level()
        after = await self.sentinel.evaluate()
        if after != before:
            await self.events.alog(
                "ladder_transition",
                "warn",
                {
                    "from": before,
                    "to": after,
                    "reason": self._watch.latest.level,
                    "ram_available_mb": metrics.ram_available_mb,
                    "disk_percent": metrics.disk_percent,
                    "queue_total_depth": metrics.queue_total_depth,
                },
            )
            await self._coordinate(after)
        return after

    # ---------------------------------------------------------------- internal

    def _classify(self, metrics: ResourceSnapshot) -> Literal["critical", "ok", "floor"]:
        """Klasifikasi level reswatch: kritis / sehat (pemulihan) / netral."""
        lr = self.settings.local_resources
        bp = self.settings.backpressure
        critical = (
            metrics.ram_available_mb < float(lr.ram_critical_mb)
            or metrics.disk_percent > float(lr.disk_critical_pct)
            or metrics.queue_total_depth >= int(bp.queue_reject_at)
        )
        if critical:
            return "critical"
        recovered = (
            metrics.ram_available_mb >= float(lr.ram_floor_mb)
            and metrics.disk_percent <= float(lr.disk_high_pct)
            and metrics.queue_total_depth < int(bp.queue_high_watermark)
        )
        return "ok" if recovered else "floor"

    def _rung_pos(self, rung: str) -> int:
        """Posisi anak tangga (0-based); -1 bila tidak ada di ladder SSOT."""
        try:
            return self._ladder.index(rung)
        except ValueError:
            return -1

    def _level_index(self, level: str) -> int:
        """Indeks level: 0 = L0 normal; i > 0 = ladder[i-1] (ala Sentinel)."""
        if level == LEVEL_NORMAL:
            return 0
        return self._ladder.index(level) + 1 if level in self._ladder else 0

    async def _coordinate(self, level: str) -> None:
        """Terapkan efek samping level baru ke bulkhead & backpressure.

        Idempoten: flag _scaled/_reject_only menjaga set_scale dan
        set_reject_non_vip hanya dipanggil saat batas anak tangga dilintasi.
        """
        idx = self._level_index(level)
        pos_reduce = self._rung_pos("reduce_parallelism")
        pos_skeleton = self._rung_pos("skeleton")
        if self.bulkhead is not None and pos_reduce >= 0:
            if idx >= pos_reduce + 1:
                if not self._scaled:
                    self.bulkhead.set_scale(REDUCE_FACTOR)
                    self._scaled = True
            elif self._scaled:
                self.bulkhead.set_scale(1.0)
                self._scaled = False
        if self.backpressure is not None and pos_skeleton >= 0:
            if idx >= pos_skeleton + 1:
                if not self._reject_only:
                    self.backpressure.set_reject_non_vip(True)
                    self._reject_only = True
            elif self._reject_only:
                self.backpressure.set_reject_non_vip(False)
                self._reject_only = False
