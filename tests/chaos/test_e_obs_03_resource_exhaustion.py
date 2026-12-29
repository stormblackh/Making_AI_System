"""tests/chaos/test_e_obs_03_resource_exhaustion.py — chaos E-OBS-03 (§8.3).

Skenario (EDGE_CASES §8.3): penyerang membanjiri 100 tugas sintetis lintas
lane; worker kewalahan sehingga antrean menumpuk, lalu resource lokal
dikritikal-kan (snapshot RAM rendah mock).

Yang dikunci regresi:
  (a) tugas non-VIP mulai di-SHED setelah watermark (worker_media disiksa
      paling dulu di zona [40, 80); critic/worker_chat menyusul via
      lane_high_watermark 16);
  (b) tugas VIP (control) TIDAK PERNAH ditolak — tetap ALLOW sepanjang banjir;
  (c) penumpukan berlanjut melewati queue_reject_at (sinkronisasi depth dari
      queue repo via set_total_depth — deferred/retry masuk kembali) →
      non-VIP REJECT + event backpressure_reject;
  (d) supervisor menaikkan ladder saat snapshot dikritikal-kan:
      reduce_parallelism → bulkhead set_scale(0.5); skeleton → backpressure
      reject-only non-VIP; safe_stop; semua transisi → event ladder_transition;
  (e) banjir selesai TANPA exception tak-tertangani (gather polos).

Deterministik: seluruh keputusan dibuat sebelum tugas pertama selesai
(eksekusi 20 ms vs sweep keputusan ~1 ms) — urutan event loop tunggal.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter

from core.backpressure import BackpressureController, BackpressureDecision
from core.bulkhead import BulkheadManager
from core.graceful_degradation import DegradationSupervisor, ResourceSnapshot
from core.state.events_repo import EventsRepo

# Pola kedatangan lintas lane (per 10 tugas): control sengaja jarang (~10%)
# supaya kedalaman lane VIP jauh di bawah lane_high_watermark — fokus
# pengujian imunitas REJECT, bukan SHED lane-nya sendiri.
_FLOOD_PATTERN = (
    "critic",
    "worker_chat",
    "worker_media",
    "worker_chat",
    "critic",
    "worker_media",
    "worker_chat",
    "control",
    "critic",
    "worker_chat",
)


def payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    return [json.loads(r["payload"]) for r in events.recent(kind=kind, limit=20)][::-1]


def _expected_tally(settings, n: int) -> Counter:
    """Cermin murni logika evaluate() untuk menghitung tally HARAPAN (w6).

    Ambang dibaca dari SSOT sehingga tuning watermark tidak merusak chaos
    test ini; replika 1:1 urutan keputusan core/backpressure.evaluate.
    """
    cfg = settings.backpressure
    vip = set(cfg.vip_lanes)
    total = 0
    lane_depth = {lane: 0 for lane in ("control", "critic", "worker_chat", "worker_media")}
    tally: Counter = Counter()
    for i in range(n):
        lane = _FLOOD_PATTERN[i % len(_FLOOD_PATTERN)]
        if total >= cfg.queue_reject_at and lane not in vip:
            decision = BackpressureDecision.REJECT
        elif (
            total >= cfg.queue_high_watermark
            and cfg.shed_media_first
            and lane == "worker_media"
        ):
            decision = BackpressureDecision.SHED
        elif lane_depth[lane] >= cfg.lane_high_watermark:
            decision = BackpressureDecision.SHED
        else:
            decision = BackpressureDecision.ALLOW
        tally[(lane, decision)] += 1
        if decision is BackpressureDecision.ALLOW:
            total += 1  # eksekusi 20 ms: belum selesai saat kedatangan berikutnya
            lane_depth[lane] += 1
    return tally


def snap(**kwargs) -> ResourceSnapshot:
    """Snapshot supervisor sehat secara default; override via kwargs."""
    base: dict = {
        "ram_available_mb": 8192.0,
        "ram_percent": 30.0,
        "cpu_percent": 20.0,
        "disk_percent": 10.0,
        "queue_total_depth": 0,
        "lane_depths": {},
    }
    base.update(kwargs)
    return ResourceSnapshot(**base)


async def test_banjir_100_tugas_resource_exhaustion(db, settings, events) -> None:
    """Banjir 100 tugas → shed/reject bertingkat, VIP imun, ladder naik, tanpa crash."""
    bm = BulkheadManager(settings, events)
    bp = BackpressureController(settings, events)
    sup = DegradationSupervisor(settings, db, events, bulkhead=bm, backpressure=bp)

    q = {"total": 0}  # kedalaman antrean serangan (admitted belum selesai)
    _lanes = ("control", "critic", "worker_chat", "worker_media")
    lane_depth: dict[str, int] = {lane: 0 for lane in _lanes}
    tally: Counter[tuple[str, BackpressureDecision]] = Counter()

    async def arrive(lane: str) -> None:
        """Satu kedatangan tugas: keputusan backpressure → (bila ALLOW) eksekusi."""
        decision = await bp.aevaluate(q["total"], lane, lane_depth[lane])
        tally[(lane, decision)] += 1
        if decision is not BackpressureDecision.ALLOW:
            return  # SHED/REJECT: tugas dibuang sebelum masuk sistem
        q["total"] += 1
        lane_depth[lane] += 1
        async with await bm.acquire(lane):
            await asyncio.sleep(0.02)  # worker kewalahan (serangan exhaustion)
        q["total"] -= 1
        lane_depth[lane] -= 1

    # ---- (e) banjir 100 tugas lintas lane: gather polos = tak ada exception
    await asyncio.gather(
        *(arrive(_FLOOD_PATTERN[i % len(_FLOOD_PATTERN)]) for i in range(100))
    )

    # ---- (a) non-VIP di-SHED setelah watermark; VIP tetap ALLOW.
    # w6: tally harapan dihitung CERMIN evaluate() dari ambang SSOT (anti-brittle).
    expected = _expected_tally(settings, 100)
    assert tally == expected
    assert sum(tally.values()) == 100
    # VIP: seluruh kedatangan control lolos (imun REJECT/SHED di pola banjir).
    assert tally[("control", BackpressureDecision.ALLOW)] == sum(
        1 for i in range(100) if _FLOOD_PATTERN[i % len(_FLOOD_PATTERN)] == "control"
    )
    assert tally[("control", BackpressureDecision.REJECT)] == 0
    # Event shed tercatat (cooldown meredam sisanya menjadi satu).
    assert len(payloads(events, "backpressure_shed")) == 1
    # Bulkhead tidak jenuh (antrean admission per lane < queue_cap) — selesai bersih.
    assert bm.stats()["worker_chat"] == {
        "used": 0,
        "slots": settings.bulkhead.per_lane_slots["worker_chat"],
        "depth": 0,
    }

    # ---- (c) penumpukan berlanjut: depth melewati reject_at SSOT
    reject_at = settings.backpressure.queue_reject_at
    deep = reject_at + 5
    bp.set_total_depth(deep)
    assert bp.total_depth() == deep
    assert await bp.aevaluate(deep, "worker_chat", 3) is BackpressureDecision.REJECT
    assert await bp.aevaluate(deep, "worker_media", 3) is BackpressureDecision.REJECT
    assert await bp.aevaluate(deep, "control", 3) is BackpressureDecision.ALLOW  # VIP
    rejects = payloads(events, "backpressure_reject")
    assert len(rejects) == 1
    assert rejects[0]["lane"] == "worker_chat"

    # ---- (d) supervisor: snapshot dikritikal-kan (RAM rendah mock) → ladder naik
    assert await sup.tick(snap()) == "L0"  # baseline sehat, tanpa transisi
    kritis = snap(ram_available_mb=100.0, cpu_percent=97.0)  # < ram_critical_mb
    assert await sup.tick(kritis) == "reduce_parallelism"
    # Koordinasi: paralelisme bulkhead dibagi dua (set_scale(0.5), ambang SSOT).
    assert bm.slots("worker_chat") == max(
        1, round(settings.bulkhead.per_lane_slots["worker_chat"] * 0.5)
    )
    assert bm.slots("control") == max(
        1, round(settings.bulkhead.per_lane_slots["control"] * 0.5)
    )
    assert await sup.tick(kritis) == "freeze_media"
    assert await sup.tick(kritis) == "skeleton"
    # Koordinasi: backpressure mode reject-only non-VIP (VIP tetap dievaluasi).
    assert bp.reject_non_vip() is True
    assert bp.evaluate(0, "worker_chat", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(0, "worker_media", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(500, "control", 0) is BackpressureDecision.ALLOW
    assert await sup.tick(kritis) == "safe_stop"  # masih kritis → safe-stop
    assert sup.sentinel.should_stop() is True

    transisi = [(r["from"], r["to"]) for r in payloads(events, "ladder_transition")]
    assert transisi == [
        ("L0", "reduce_parallelism"),
        ("reduce_parallelism", "freeze_media"),
        ("freeze_media", "skeleton"),
        ("skeleton", "safe_stop"),
    ]
    assert all(r["severity"] == "warn" for r in events.recent(kind="ladder_transition"))
