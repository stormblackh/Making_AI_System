"""backpressure — tekan balik antrean (E-OBS-03, EDGE_CASES_AND_RESILIENCE §8.3).

Zona keputusan (``BackpressureDecision``) per kedatangan tugas, urut:
  1. mode darurat ``set_reject_non_vip(True)`` (dinyalakan DegradationSupervisor
     saat ladder >= "skeleton") → non-VIP langsung REJECT;
  2. total antrean >= queue_reject_at → REJECT (kecuali lane VIP — VIP tidak
     pernah REJECT, prioritas Supreme Brain per EDGE_CASES §8.3 #3);
  3. total antrean >= queue_high_watermark → SHED untuk worker_media lebih
     dulu bila shed_media_first (lane lain masih ALLOW di zona ini);
  4. kedalaman lane >= lane_high_watermark → SHED (semua lane, termasuk VIP —
     imunitas VIP hanya berlaku untuk REJECT);
  5. selain itu → ALLOW.

Event: ``aevaluate()`` menulis ``backpressure_shed`` / ``backpressure_reject``
(severity warn) dengan anti-banjir: maksimal satu event per kind per jendela
``cooldown_s`` (in-memory last_event_ts; spec mensyaratkan dedupe REJECT —
mekanisme sama diterapkan ke SHED supaya overload justru membanjiri tabel
events). ``evaluate()`` murni sinkron tanpa efek samping (aman dipakai pool
di hot path); ``set_total_depth(n)`` dipanggil pool/integrator untuk
menyinkronkan kedalaman terbaru dari queue repo.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import StrEnum

from core.config_loader import Settings
from core.contracts import Lane
from core.state.events_repo import EventsRepo


class BackpressureDecision(StrEnum):
    """Keputusan admission untuk satu kedatangan tugas."""

    ALLOW = "allow"
    SHED = "shed"
    REJECT = "reject"


class BackpressureController:
    """Evaluator tekan-balik antrean — murni + varian async pencatat event."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        cfg = settings.backpressure
        self.settings = settings
        self.events = events
        self._high_watermark = int(cfg.queue_high_watermark)
        self._reject_at = int(cfg.queue_reject_at)
        self._lane_watermark = int(cfg.lane_high_watermark)
        self._vip_lanes = frozenset(str(v) for v in cfg.vip_lanes)
        self._shed_media_first = bool(cfg.shed_media_first)
        self._cooldown_s = float(cfg.cooldown_s)
        self._enabled = bool(cfg.enabled)
        self._clock = clock
        self._total_depth = 0
        self._reject_non_vip = False
        self._last_event_ts: dict[str, float] = {}  # kind -> ts event terakhir

    # ------------------------------------------------------------- API publik

    def evaluate(self, total_depth: int, lane: str, lane_depth: int) -> BackpressureDecision:
        """Putuskan nasib satu kedatangan (murni sinkron, tanpa efek samping)."""
        if not self._enabled:
            return BackpressureDecision.ALLOW
        vip = lane in self._vip_lanes
        if self._reject_non_vip and not vip:
            return BackpressureDecision.REJECT
        if total_depth >= self._reject_at and not vip:
            return BackpressureDecision.REJECT
        if (
            total_depth >= self._high_watermark
            and self._shed_media_first
            and lane == Lane.WORKER_MEDIA.value
        ):
            return BackpressureDecision.SHED
        if lane_depth >= self._lane_watermark:
            return BackpressureDecision.SHED
        return BackpressureDecision.ALLOW

    async def aevaluate(
        self, total_depth: int, lane: str, lane_depth: int
    ) -> BackpressureDecision:
        """evaluate() + penulisan event shed/reject (dengan cooldown)."""
        decision = self.evaluate(total_depth, lane, lane_depth)
        if decision is BackpressureDecision.ALLOW or self.events is None:
            return decision
        kind = (
            "backpressure_reject"
            if decision is BackpressureDecision.REJECT
            else "backpressure_shed"
        )
        await self._emit(kind, lane, total_depth, lane_depth)
        return decision

    def set_total_depth(self, n: int) -> None:
        """Sinkronkan kedalaman total antrean dari queue repo (dipanggil pool)."""
        self._total_depth = max(0, int(n))

    def total_depth(self) -> int:
        """Kedalaman total terakhir yang disinkronkan."""
        return self._total_depth

    def set_reject_non_vip(self, enabled: bool) -> None:
        """Mode darurat skeleton: non-VIP selalu REJECT (VIP tetap kebal)."""
        self._reject_non_vip = bool(enabled)

    def reject_non_vip(self) -> bool:
        """Status mode reject-only non-VIP (untuk test/integrator)."""
        return self._reject_non_vip

    # ---------------------------------------------------------------- internal

    async def _emit(self, kind: str, lane: str, total_depth: int, lane_depth: int) -> None:
        """Tulis event bila di luar jendela cooldown (ts di-set SEBELUM await)."""
        if self.events is None:
            return  # tanpa repo observability -> no-op (aevaluate sudah menyaring)
        now = self._clock()
        last = self._last_event_ts.get(kind)
        if last is not None and (now - last) < self._cooldown_s:
            return
        self._last_event_ts[kind] = now
        await self.events.alog(
            kind,
            "warn",
            {
                "lane": lane,
                "total_depth": total_depth,
                "lane_depth": lane_depth,
                "queue_high_watermark": self._high_watermark,
                "queue_reject_at": self._reject_at,
            },
        )
