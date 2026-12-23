"""bulkhead — isolasi slot per lane (E-OBS-04, EDGE_CASES_AND_RESILIENCE §8.4).

Pola bulkhead: setiap lane (control/critic/worker_chat/worker_media) memegang
gerbang slot sendiri sehingga SATU lane jenuh tidak menyeret lane lain —
tidak ada lock global sama sekali (anti cascading failure).

Desain gerbang per lane (``_LaneGate``):
  - kapasitas slot dikelola eksplisit agar bisa di-rescale saat runtime via
    ``set_scale`` (``asyncio.Semaphore`` stdlib tidak bisa disusutkan dengan
    aman setelah permit terbagi ke holder);
  - ``asyncio.Semaphore(0)`` per lane dipakai sebagai kanal bangun waiter
    (sinyal "slot mungkin bebas"); waiter selalu memvalidasi ulang
    ``used < capacity`` setiap kali bangun sehingga perubahan kapasitas
    selalu konsisten dan tidak ada sinyal hilang (setiap ``_release``
    selalu memberi tepat satu sinyal);
  - antrean admission (jumlah waiter) dibatasi ``queue_cap``. Saat slot habis
    DAN antrean penuh (jenuh):
      * ``saturated_action="defer"`` → ``asyncio.sleep`` backoff linier lalu
        ulangi, sampai batas ``max_defer_attempts`` → ``BulkheadDeferred``;
      * ``saturated_action="reject"`` → langsung ``BulkheadRejected``.
  - event ``bulkhead_saturated`` (warn) diterbitkan SEKALI per transisi menuju
    antrean penuh (debounce; re-arm saat antrean melonggar).

Koordinasi lintas modul (dipasang oleh integrator pusat; lihat
core/graceful_degradation.py): ladder >= "reduce_parallelism" →
``set_scale(0.5)`` (paralelisme slot dibagi dua), pulih → ``set_scale(1.0)``.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from types import TracebackType

from core.config_loader import Settings
from core.state.events_repo import EventsRepo

# Batas attempt defer dan backoff awal (linier: backoff_s * attempt) —
# konstanta perilaku modul (SSOT config tidak memuat field ini); bisa
# dioverride lewat konstruktor supaya test deterministik dan cepat.
MAX_DEFER_ATTEMPTS = 8
DEFER_BACKOFF_S = 0.05


class BulkheadError(Exception):
    """Kesalahan dasar bulkhead (kontrak spec: subclass Exception)."""


class BulkheadRejected(BulkheadError):
    """Lane jenuh (slot habis + antrean penuh) dan saturated_action="reject"."""

    def __init__(self, lane: str, slots: int, queue_cap: int) -> None:
        self.lane = lane
        self.slots = slots
        self.queue_cap = queue_cap
        super().__init__(
            f"bulkhead lane {lane!r} jenuh (slots={slots}, queue_cap={queue_cap}) — ditolak"
        )


class BulkheadDeferred(BulkheadError):
    """Defer melewati batas attempt — pemanggil harus me-requeue tugas ini."""

    def __init__(self, lane: str, attempts: int) -> None:
        self.lane = lane
        self.attempts = attempts
        super().__init__(f"bulkhead lane {lane!r}: defer gagal setelah {attempts} attempt")


@dataclass
class _LaneGate:
    """State slot satu lane — internal BulkheadManager (bukan API publik)."""

    lane: str
    base_slots: int
    scale: float = 1.0
    used: int = 0  # jumlah holder (lease aktif)
    waiters: int = 0  # kedalaman antrean admission (coroutine yang menunggu)
    saturated: bool = False  # debounce event bulkhead_saturated
    # Kanal bangun waiter: setiap _release memberi tepat satu permit; permit
    # yang tersisa (tanpa waiter) hanya menyebabkan satu loop spurious yang
    # tidak berbahaya — waiter memvalidasi ulang kapasitas setelah bangun.
    signal: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(0))

    @property
    def capacity(self) -> int:
        """Slot efektif = max(1, round(base_slots * scale)) — minimal 1 slot."""
        return max(1, int(round(self.base_slots * self.scale)))


class BulkheadLease:
    """Sewa satu slot bulkhead — async context manager; release idempoten.

    Pola pakai::

        lease = await bm.acquire("worker_chat")
        async with lease:
            ...  # kerja di dalam slot

    atau ringkas: ``async with await bm.acquire(lane) as lease:``.
    """

    __slots__ = ("_manager", "_lane", "_gated", "_released")

    def __init__(self, manager: BulkheadManager, lane: str, *, gated: bool = True) -> None:
        self._manager = manager
        self._lane = lane
        self._gated = gated
        self._released = False

    @property
    def lane(self) -> str:
        """Lane yang disewa."""
        return self._lane

    async def __aenter__(self) -> BulkheadLease:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()

    async def release(self) -> None:
        """Kembalikan slot ke lane (aman dipanggil lebih dari sekali)."""
        if self._released or not self._gated:
            self._released = True
            return
        self._released = True
        await self._manager._release(self._lane)


class BulkheadManager:
    """Pemegang gerbang slot per lane — isolasi E-OBS-04.

    Satu manager = banyak gerbang independen; tidak ada satu pun lock yang
    lintas lane. Parameter dari ``settings.bulkhead`` (SSOT config).
    """

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo | None = None,
        *,
        max_defer_attempts: int = MAX_DEFER_ATTEMPTS,
        defer_backoff_s: float = DEFER_BACKOFF_S,
    ) -> None:
        cfg = settings.bulkhead
        self.settings = settings
        self.events = events
        self._per_lane: dict[str, int] = {str(k): int(v) for k, v in cfg.per_lane_slots.items()}
        self._default_slots = int(cfg.default_slots)
        self._queue_cap = int(cfg.queue_cap)
        self._saturated_action = str(cfg.saturated_action)
        self._enabled = bool(cfg.enabled)
        self._gates: dict[str, _LaneGate] = {}
        self._default_scale = 1.0  # scale awal lane yang belum pernah dipakai
        self._max_defer_attempts = int(max_defer_attempts)
        self._defer_backoff_s = float(defer_backoff_s)

    # ------------------------------------------------------------- API publik

    async def acquire(self, lane: str) -> BulkheadLease:
        """Sewa satu slot lane; menunggu di antrean admission bila slot habis.

        - slot bebas → lease langsung (tanpa menunggu);
        - slot habis, antrean < queue_cap → mengantre (waiter);
        - slot habis, antrean penuh (jenuh) → sesuai saturated_action:
          "defer" → backoff + retry sampai max_defer_attempts lalu
          ``BulkheadDeferred``; "reject" → langsung ``BulkheadRejected``.
        """
        if not self._enabled:
            return BulkheadLease(self, lane, gated=False)
        gate = self._gate_for(lane)
        attempt = 0
        while True:
            if gate.used < gate.capacity:
                gate.used += 1
                return BulkheadLease(self, lane)
            if gate.waiters >= self._queue_cap:
                await self._on_saturated(gate)
                if self._saturated_action == "reject":
                    raise BulkheadRejected(lane, gate.capacity, self._queue_cap)
                attempt += 1
                if attempt > self._max_defer_attempts:
                    raise BulkheadDeferred(lane, attempt - 1)
                await asyncio.sleep(self._defer_backoff_s * attempt)
                continue
            # Antrean masih ada ruang: re-arm debounce bila barusan melonggar.
            gate.saturated = False
            gate.waiters += 1
            try:
                await gate.signal.acquire()  # tunggu sinyal "slot mungkin bebas"
            finally:
                gate.waiters -= 1

    def depth(self, lane: str) -> int:
        """Kedalaman antrean admission lane (jumlah waiter)."""
        gate = self._gates.get(lane)
        return gate.waiters if gate is not None else 0

    def slots(self, lane: str) -> int:
        """Slot efektif lane saat ini (sudah dikalikan set_scale)."""
        gate = self._gates.get(lane)
        if gate is not None:
            return gate.capacity
        base = self._per_lane.get(lane, self._default_slots)
        return max(1, int(round(base * self._default_scale)))

    def stats(self) -> dict[str, dict[str, int]]:
        """Snapshot {lane: {used, slots, depth}} untuk seluruh lane yang diketahui."""
        out: dict[str, dict[str, int]] = {}
        for lane in sorted(set(self._per_lane) | set(self._gates)):
            gate = self._gates.get(lane)
            if gate is None:
                out[lane] = {"used": 0, "slots": self.slots(lane), "depth": 0}
            else:
                out[lane] = {
                    "used": gate.used,
                    "slots": gate.capacity,
                    "depth": gate.waiters,
                }
        return out

    def set_scale(self, factor: float, lane: str | None = None) -> None:
        """Kalikan slot efektif dengan ``factor`` (basis = slot SSOT, bukan kumulatif).

        - ``lane=None`` → seluruh lane terkonfigurasi + lane dinamis yang sudah
          ada; lane baru berikutnya mewarisi faktor ini;
        - ``lane`` eksplisit → hanya lane itu (dipakai DegradationSupervisor
          untuk koordinasi per-lane bila diperlukan);
        - hasil dibulatkan dengan floor 1 slot (lane tidak pernah mati total).
        """
        if factor <= 0:
            raise ValueError(f"faktor scale harus > 0, dapat {factor}")
        if lane is not None:
            self._apply_scale(self._gate_for(lane), factor)
            return
        self._default_scale = factor
        for name in self._per_lane:
            self._apply_scale(self._gate_for(name), factor)
        for name, gate in list(self._gates.items()):
            if name not in self._per_lane:
                self._apply_scale(gate, factor)

    # ---------------------------------------------------------------- internal

    def _gate_for(self, lane: str) -> _LaneGate:
        """Ambil (atau buat) gerbang lane — slot dari per_lane_slots/default."""
        gate = self._gates.get(lane)
        if gate is None:
            base = self._per_lane.get(lane, self._default_slots)
            gate = _LaneGate(lane=lane, base_slots=base, scale=self._default_scale)
            self._gates[lane] = gate
        return gate

    def _apply_scale(self, gate: _LaneGate, factor: float) -> None:
        """Ubah scale satu gerbang + bangunkan waiter untuk validasi ulang."""
        before = gate.capacity
        gate.scale = factor
        if gate.capacity != before:
            # Bangunkan semua waiter (permit berlebih aman — mereka re-check;
            # penyusutan membuat yang kelebihan kembali mengantre).
            for _ in range(gate.waiters):
                gate.signal.release()

    async def _on_saturated(self, gate: _LaneGate) -> None:
        """Jenuh pertama → event bulkhead_saturated (debounce per transisi penuh)."""
        if not gate.saturated:
            gate.saturated = True
            if self.events is not None:
                await self.events.alog(
                    "bulkhead_saturated",
                    "warn",
                    {
                        "lane": gate.lane,
                        "used": gate.used,
                        "slots": gate.capacity,
                        "depth": gate.waiters,
                        "queue_cap": self._queue_cap,
                        "action": self._saturated_action,
                    },
                )

    async def _release(self, lane: str) -> None:
        """Lepas satu slot + bangunkan satu waiter (dipanggil BulkheadLease)."""
        gate = self._gates.get(lane)
        if gate is None:
            return
        if gate.used > 0:
            gate.used -= 1
        gate.signal.release()
        if gate.saturated and gate.waiters < self._queue_cap:
            gate.saturated = False  # antrean melonggar → re-arm debounce
