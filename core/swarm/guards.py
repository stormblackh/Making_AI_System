"""guards — komposisi proteksi lane untuk SwarmPool (Fase 8 wiring).

Menggabungkan tiga modul W5 di belakang SATU fasad supaya pool cukup
memanggil hook satu-baris (pool.py tetap < 400 baris, CONVENTIONS §1):

- ``BackpressureController`` (E-OBS-03): admission node per lane —
  REJECT/SHED menunda node kembali ke antrean (tugas misi tidak boleh
  dibuang; VIP lane kebal);
- ``BulkheadManager`` (E-OBS-04): slot paralel per lane di sekeliling
  eksekusi worker — satu lane jenuh tidak menyeret lane lain;
- ``GuardPipeline.check_output`` (E-OBS-02): pindai output worker sebelum
  verdict — output terblokir dikonversi jadi TaskResult gagal sehingga
  jalur healing/retry/DLQ yang sudah ada yang menangani ulang;

``apply_level()`` menerjemahkan level degradation ladder Sentinel menjadi
koordinasi lintas modul (reduce_parallelism → slot dibagi dua; skeleton →
mode reject-only non-VIP) — E-OBS-03 protokol langkah 1-3.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from core.backpressure import BackpressureController, BackpressureDecision
from core.bulkhead import BulkheadManager
from core.contracts import NodeType, TaskResult
from core.guardrails import GuardPipeline

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.contracts import Lane
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

logger = logging.getLogger("mais.guards")

# Faktor skala slot saat ladder reduce_parallelism aktif (dari 1.0 normal).
REDUCE_PARALLELISM_SCALE = 0.5
# Ambang skor output guard untuk dianggap teks (bukan kode) — tidak dipakai
# di sini; kind ditentukan pemanggil dari NodeType.


class LaneGuards:
    """Fasad proteksi pool: admission + bulkhead + output guard + level."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        pipeline: GuardPipeline | None = None,
        controller: BackpressureController | None = None,
        bulkhead: BulkheadManager | None = None,
        enqueue: Callable[[str, NodeType], Awaitable[None]] | None = None,
    ) -> None:
        self.settings = settings
        self.pipeline = pipeline if pipeline is not None else GuardPipeline(settings, db)
        self.controller = (
            controller if controller is not None else BackpressureController(settings, events)
        )
        self.bulkhead = (
            bulkhead if bulkhead is not None else BulkheadManager(settings, events)
        )
        # Callback defer node (pool._enqueue_node) — dipakai admit() untuk
        # mengembalikan node ke antrean saat ditolak/dished.
        self._enqueue = enqueue

    # ------------------------------------------------------------- admission

    def set_enqueue(self, enqueue: Callable[[str, NodeType], Awaitable[None]]) -> None:
        """Sambungkan callback defer node (dipanggil pool saat init debate)."""
        self._enqueue = enqueue

    async def admit(
        self, node_id: str, node_type: NodeType, depth: dict[str, int]
    ) -> bool:
        """Admission satu node: True = boleh dieksekusi, False = ditunda.

        False berarti node sudah dikembalikan ke antrean (bila callback
        ``enqueue`` terpasang) + event backpressure_* tertulis. Tugas misi
        TIDAK pernah dibuang — hanya ditunda sampai tekanan antrean turun
        (semantik E-OBS-03 "reject tugas baru" pada level eksekusi).
        """
        if not self.settings.backpressure.enabled:
            return True
        lane = str(self._lane_of(node_type).value)
        # Node ini SUDAH di-pop dari antrean saat admission — hitung sebagai
        # satu kedatangan baru di atas kedalaman tersisa (semantik watermark).
        total = sum(depth.values()) + 1
        lane_depth = int(depth.get(lane, 0)) + 1
        self.controller.set_total_depth(total)
        decision = await self.controller.aevaluate(total, lane, lane_depth)
        if decision is BackpressureDecision.ALLOW:
            return True
        if self._enqueue is not None:
            await self._enqueue(node_id, node_type)
        return False

    # ------------------------------------------------------------- bulkhead

    async def slot(self, lane: Lane):
        """Sewa slot lane; return lease siap ``async with`` (bulkhead off → null).

        ``BulkheadManager.acquire`` adalah factory asinkron yang menunggu
        slot bebas — lease dikembalikan sudah terpasang.
        """
        if not self.settings.bulkhead.enabled:
            return _NullLease()
        return await self.bulkhead.acquire(str(lane.value))

    # ------------------------------------------------------------- output guard

    async def guard_output(
        self,
        result: TaskResult,
        *,
        node_type: NodeType,
        agent_id: str,
        mission_id: str,
    ) -> TaskResult:
        """Pindai output worker (E-OBS-02); blokir → TaskResult gagal.

        Hanya memindai hasil sukses ber-kind terdaftar di scan_kinds;
        hasil blokir diteruskan ke jalur healing pool (retry/DLQ) dan
        worker hasil-bersih me-reset counter ban model.
        """
        cfg = self.settings.guardrails
        if not cfg.enabled or not cfg.output_guard.enabled or not result.ok:
            return result
        kind = "code" if node_type is NodeType.CODE else "text"
        if kind not in cfg.output_guard.scan_kinds:
            return result
        model_key = f"{node_type.value}:{agent_id}"
        guard = await self.pipeline.check_output(
            result.output or "", kind, model_id=model_key, mission_id=mission_id,
            agent_id=agent_id,
        )
        if guard.allowed:
            return result
        return TaskResult(
            node_id=result.node_id,
            attempt=result.attempt,
            ok=False,
            output=(
                f"[guardrail_block:{guard.verdict.category if guard.verdict else 'unknown'}] "
                f"{result.output or ''}"[:500]
            ),
        )

    # ------------------------------------------------------------- koordinasi ladder

    def apply_level(self, level: str) -> None:
        """Terapkan level ladder Sentinel → skala bulkhead + mode reject.

        - ``L0`` (normal) → pulih penuh: scale 1.0, reject_non_vip off;
        - >= ``reduce_parallelism`` → slot efektif dibagi dua;
        - >= ``skeleton`` → backpressure reject-only untuk non-VIP.
        """
        if not self.settings.bulkhead.enabled:
            return
        rungs = [str(r) for r in self.settings.endurance.degrade_ladder]
        # level "L0" = normal; level lain = nama anak tangga aktif.
        is_normal = level == "L0"
        reduce_on = (not is_normal) and _at_or_above(rungs, level, "reduce_parallelism")
        skeleton_on = (not is_normal) and _at_or_above(rungs, level, "skeleton")
        self.bulkhead.set_scale(
            REDUCE_PARALLELISM_SCALE if reduce_on else 1.0
        )
        if self.settings.backpressure.enabled:
            self.controller.set_reject_non_vip(skeleton_on)

    # ------------------------------------------------------------- internal

    @staticmethod
    def _lane_of(node_type: NodeType) -> Lane:
        from core.contracts import NODE_TYPE_TO_LANE

        return NODE_TYPE_TO_LANE[node_type]


def _at_or_above(rungs: list[str], level: str, rung: str) -> bool:
    """True bila `level` berada di anak tangga `rung` atau lebih tinggi."""
    try:
        return rungs.index(level) >= rungs.index(rung)
    except ValueError:
        return False


class _NullLease:
    """Lease no-op bila bulkhead dimatikan (pass-through konteks manager)."""

    async def __aenter__(self) -> _NullLease:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


__all__ = ["LaneGuards"]
