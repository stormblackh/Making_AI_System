"""scheduler — antrean eksekusi lane: lane priority + aging + starvation floor.

Kebijakan (ARCHITECTURE §6.2 Role-Based Priority Queue, EDGE_CASES E-SW-05,
ROADMAP Fase 2):
  - Prioritas baris antrean = bobot lane dari settings.queues.lanes (SSOT config):
    control 5 > critic 3 > worker_chat 2 > worker_media 1.
  - Starvation floor: riwayat pop per lane disimpan dalam jendela 5 menit;
    lane dengan share pop < settings.queues.starvation_floor_pct% padahal
    antreannya tidak kosong dipaksa kebagian lewat pop per-lane.
  - Aging (E-SW-05): prioritas baris menua naik sebesar
    settings.queues.aging_per_10min per 10 menit menunggu. Bump dilakukan
    BERTAHAP (hanya delta terhadap bonus terakhir per node, dicatat di memori)
    sehingga tick berulang tidak mengakumulasi ganda tanpa mengubah skema
    task_queue.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from core.config_loader import Settings
from core.contracts import NODE_TYPE_TO_LANE, NODE_TYPE_TO_RUNNER, Lane, NodeType
from core.ids import parse_iso
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo

# Jendela riwayat pop untuk starvation floor (config: "tiap lane >= N% per 5 menit").
STARVATION_WINDOW_S = 300.0
# Satuan umur antrean untuk aging: bonus dihitung per 10 menit menunggu (E-SW-05).
AGING_PERIOD_S = 600.0


class Scheduler:
    """Penjadwal antrean lane: enqueue node ready, pop anti-starvation, aging.

    Repo DagRepo/QueueRepo dibuat internal dari `db` (disiplin single-writer);
    pemanggil cukup menyuntikkan settings + db + events (+ clock palsu di test).
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self._clock = clock
        # Repo internal — semua tulis state tetap lewat repo (CONVENTIONS §4.2).
        self.dag = DagRepo(db)
        self.queue = QueueRepo(db)
        # Riwayat waktu pop per lane (domain clock) untuk jendela starvation.
        self._pop_history: dict[str, deque[float]] = {}
        # Bonus aging terakhir per node_id — anti akumulasi ganda antar tick.
        self._last_bonus: dict[str, float] = {}
        # Offset teknis (bukan parameter bisnis): domain clock (bisa monotonic)
        # dikonversi ke epoch agar komparabel dengan kolom enqueued_at (ISO).
        self._clock_epoch_offset = time.time() - clock()

    # ------------------------------------------------------------- enqueue

    def enqueue_ready(self, mission_id: str) -> list[str]:
        """Recalc ready/blocked lalu enqueue semua node 'ready' yang belum terantre.

        Priority = bobot lane node; runner dari peta NODE_TYPE_TO_RUNNER.
        Return daftar node_id yang BARU masuk antrean (enqueue idempoten per
        node_id, jadi pemanggilan ulang tidak menduplikasi baris).
        """
        self.dag.recalc_ready(mission_id)
        self.dag.mark_blocked(mission_id)
        in_queue = {
            str(r["node_id"]) for r in self.db.query_all("SELECT node_id FROM task_queue")
        }
        newly: list[str] = []
        for node in self.dag.nodes_by_mission(mission_id):
            if str(node["state"]) != "ready" or node["id"] in in_queue:
                continue
            node_type = NodeType(str(node["node_type"]))
            self.queue.enqueue(
                node["id"],
                NODE_TYPE_TO_LANE[node_type],
                self.priority_for(node["node_type"]),
                NODE_TYPE_TO_RUNNER[node_type],
            )
            newly.append(str(node["id"]))
        return newly

    def priority_for(self, node_type: str) -> float:
        """Bobot lane sebuah tipe node (helper publik) — mis. 'integration' -> 5.0."""
        lane = NODE_TYPE_TO_LANE[NodeType(node_type)]
        return float(self.settings.lane_weights()[lane.value])

    # ------------------------------------------------------------- pop

    async def pop(self) -> dict[str, Any] | None:
        """Ambil baris antrean prioritas tertinggi; starvation floor didahulukan.

        Bila ada lane kelaparan (share pop jendela < starvation_floor_pct%
        padahal depth > 0), pop diarahkan ke lane itu; selain itu pop global
        murni urutan bobot lane. Setiap pop sukses dicatat ke riwayat lane +
        event 'task_popped'. Return None bila antrean kosong.
        """
        starved_lane = await asyncio.to_thread(self._starved_lane)
        starved = starved_lane is not None
        row: dict[str, Any] | None = None
        if starved_lane is not None:
            row = await asyncio.to_thread(self.queue.pop_next, starved_lane)
            if row is None:
                # Lane starved ternyata kosong / ready_at masih masa depan.
                starved = False
                row = await asyncio.to_thread(self.queue.pop_next)
        else:
            row = await asyncio.to_thread(self.queue.pop_next)
        if row is None:
            return None
        lane_val = str(row["lane"])
        self._record_pop(lane_val)
        # Baris terpop: reset jejak aging node — re-enqueue berikutnya mulai 0.
        self._last_bonus.pop(str(row["node_id"]), None)
        await self.events.alog(
            "task_popped",
            "info",
            {"node_id": row["node_id"], "lane": lane_val, "starved": starved},
        )
        return row

    def _starved_lane(self) -> Lane | None:
        """Lane paling kelaparan, atau None bila tidak ada yang di bawah floor.

        Kandidat = lane dengan share pop jendela < starvation_floor_pct% dan
        kedalaman antrean > 0. Urutan pilihan: share terkecil, lalu antrean
        terdalam, lalu bobot lane tertinggi (agar lane bernilai tinggi tetap
        didahulukan saat sama-sama kelaparan), lalu nama lane (deterministik).
        """
        now = self._clock()
        counts: dict[str, int] = {}
        total = 0
        for lane, times in self._pop_history.items():
            while times and now - times[0] > STARVATION_WINDOW_S:
                times.popleft()
            counts[lane] = len(times)
            total += len(times)
        if total == 0:
            return None  # belum ada riwayat pop -> murni urutan bobot lane
        floor = float(self.settings.queues.starvation_floor_pct)
        weights = self.settings.lane_weights()
        best: tuple[float, float, float, str] | None = None
        for lane, depth in self.queue.depth_by_lane().items():
            if depth <= 0:
                continue
            share = 100.0 * counts.get(lane, 0) / total
            if share >= floor:
                continue
            key = (share, -float(depth), -float(weights.get(lane, 0)), lane)
            if best is None or key < best:
                best = key
        return None if best is None else Lane(best[3])

    def _record_pop(self, lane: str) -> None:
        """Catat satu pop lane ke riwayat jendela starvation (domain clock)."""
        self._pop_history.setdefault(lane, deque()).append(self._clock())

    # ------------------------------------------------------------- aging & depth

    def aging_tick(self) -> int:
        """Bump prioritas baris antrean yang menua; return jumlah node yang dibump.

        bonus_total = aging_per_10min * umur_detik / 600. Yang ditambahkan ke
        baris hanyalah delta terhadap bonus terakhir node (dict internal), jadi
        tick berulang tidak mengakumulasi ganda dan skema DB tidak berubah.
        """
        rows = self.db.query_all("SELECT node_id, enqueued_at FROM task_queue")
        now = self._now_epoch()
        per_period = float(self.settings.queues.aging_per_10min)
        bumped = 0
        for row in rows:
            node_id = str(row["node_id"])
            age_s = now - parse_iso(str(row["enqueued_at"])).timestamp()
            if age_s <= 0:
                continue
            bonus_total = per_period * age_s / AGING_PERIOD_S
            last = self._last_bonus.get(node_id, 0.0)
            if bonus_total < last:
                # Baris pengganti (node re-enqueue, enqueued_at baru): reset jejak.
                last = 0.0
            delta = bonus_total - last
            if delta > 0:
                self.queue.bump_priority(node_id, delta)
                bumped += 1
            self._last_bonus[node_id] = bonus_total
        return bumped

    def _now_epoch(self) -> float:
        """Waktu kini (detik epoch) — domain clock diselaraskan ke domain enqueued_at."""
        return self._clock() + self._clock_epoch_offset

    def depth(self) -> dict[str, int]:
        """Kedalaman antrean per lane (delegasi QueueRepo.depth_by_lane)."""
        return self.queue.depth_by_lane()
