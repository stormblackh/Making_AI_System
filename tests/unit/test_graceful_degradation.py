"""Unit test core/graceful_degradation.py — eskalasi/pulih ladder + koordinasi.

Snapshot resource palsu (mock) menggerakkan supervisor; Sentinel di-reuse
sebagai otoritas ladder sehingga heartbeat checkpoint juga ikut tertulis.
"""

from __future__ import annotations

import json

from core.backpressure import BackpressureController, BackpressureDecision
from core.bulkhead import BulkheadManager
from core.graceful_degradation import DegradationSupervisor, ResourceSnapshot
from core.state.events_repo import EventsRepo
from core.swarm.sentinel import Sentinel


def snap(**kwargs) -> ResourceSnapshot:
    """Snapshot sehat secara default; field dioverride via kwargs."""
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


def payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    return [json.loads(r["payload"]) for r in events.recent(kind=kind, limit=20)][::-1]


def transitions(events: EventsRepo) -> list[tuple[str, str]]:
    """Rangkaian (from, to) event ladder_transition secara kronologis."""
    return [(r["from"], r["to"]) for r in payloads(events, "ladder_transition")]


async def test_tick_sehat_tanpa_transisi(db, settings, events) -> None:
    """Snapshot sehat berulang → tetap L0, tanpa event ladder_transition."""
    sup = DegradationSupervisor(settings, db, events)
    assert await sup.tick(snap()) == "L0"
    assert await sup.tick(snap()) == "L0"
    assert not payloads(events, "ladder_transition")
    assert sup.at_or_above("reduce_parallelism") is False


async def test_eskalasi_satu_anak_tangga_per_tick_kritis(db, settings, events) -> None:
    """RAM dikritikal-kan (mock) → naik satu anak tangga per tick sampai safe_stop."""
    sup = DegradationSupervisor(settings, db, events)
    await sup.tick(snap())
    kritis = snap(ram_available_mb=100.0)  # < ram_critical_mb (800)

    assert await sup.tick(kritis) == "reduce_parallelism"
    assert await sup.tick(kritis) == "freeze_media"
    assert await sup.tick(kritis) == "skeleton"
    assert await sup.tick(kritis) == "safe_stop"

    assert transitions(events) == [
        ("L0", "reduce_parallelism"),
        ("reduce_parallelism", "freeze_media"),
        ("freeze_media", "skeleton"),
        ("skeleton", "safe_stop"),
    ]
    assert sup.at_or_above("skeleton") is True
    assert sup.at_or_above("safe_stop") is True
    # Semua event ber-severity warn sesuai kontrak.
    assert all(r["severity"] == "warn" for r in events.recent(kind="ladder_transition"))


async def test_pemicu_disk_dan_antrean(db, settings, events) -> None:
    """Disk kritis dan antrean >= reject_at juga memicu eskalasi."""
    sup_disk = DegradationSupervisor(settings, db, events)
    assert (
        await sup_disk.tick(
            snap(disk_percent=settings.local_resources.disk_critical_pct + 1.0)
        )
        == "reduce_parallelism"
    )  # > critical SSOT

    sup_queue = DegradationSupervisor(settings, db, events)
    assert (
        await sup_queue.tick(
            snap(queue_total_depth=settings.backpressure.queue_reject_at)
        )
        == "reduce_parallelism"
    )
    # Zona netral antrean (watermark <= depth < reject): tidak kritis, belum
    # pulih — level bertahan (ambang dari SSOT; anti-brittle w6).
    assert (
        await sup_queue.tick(
            snap(queue_total_depth=settings.backpressure.queue_high_watermark + 5)
        )
        == "reduce_parallelism"
    )
    assert await sup_queue.tick(snap(queue_total_depth=5)) == "reduce_parallelism"
    assert await sup_queue.tick(snap(queue_total_depth=5)) == "L0"  # 2 tick sehat


async def test_pulih_setelah_dua_tick_sehat_berturut(db, settings, events) -> None:
    """De-eskalasi hanya setelah 2 tick sehat BERTURUT-TURUT (N=2)."""
    sup = DegradationSupervisor(settings, db, events)
    await sup.tick(snap(ram_available_mb=100.0))  # → reduce_parallelism
    assert await sup.tick(snap()) == "reduce_parallelism"  # sehat #1: belum turun
    assert len(payloads(events, "ladder_transition")) == 1  # belum ada transisi turun
    assert await sup.tick(snap()) == "L0"  # sehat #2: turun satu anak tangga
    last = payloads(events, "ladder_transition")[-1]
    assert (last["from"], last["to"]) == ("reduce_parallelism", "L0")


async def test_netral_mereset_streak_pemulihan(db, settings, events) -> None:
    """Snapshot netral (antara ambang kritis dan pemulihan) mereset streak."""
    sup = DegradationSupervisor(settings, db, events)
    # zona netral: antara critical dan floor (ambang diambil dari SSOT, w6)
    netral = snap(
        ram_available_mb=(
            settings.local_resources.ram_critical_mb
            + settings.local_resources.ram_floor_mb
        )
        / 2.0
    )
    await sup.tick(snap(ram_available_mb=100.0))  # → reduce_parallelism

    await sup.tick(snap())  # sehat #1
    await sup.tick(netral)  # netral: streak reset
    assert await sup.tick(snap()) == "reduce_parallelism"  # sehat #1 (ulang)
    assert await sup.tick(snap()) == "L0"  # sehat #2 berturut → turun


async def test_koordinasi_bulkhead_dan_backpressure(db, settings, events) -> None:
    """reduce_parallelism → set_scale(0.5); skeleton → reject-only non-VIP; pulih."""
    bm = BulkheadManager(settings, events)
    bp = BackpressureController(settings, events)
    sup = DegradationSupervisor(settings, db, events, bulkhead=bm, backpressure=bp)
    kritis = snap(ram_available_mb=100.0)

    await sup.tick(kritis)  # reduce_parallelism
    pl = settings.bulkhead.per_lane_slots
    assert bm.slots("worker_chat") == max(1, round(pl["worker_chat"] * 0.5))
    assert bm.slots("control") == max(1, round(pl["control"] * 0.5))
    assert bm.slots("critic") == max(1, round(pl["critic"] * 0.5))
    assert bm.slots("worker_media") == max(1, round(pl["worker_media"] * 0.5))  # floor 1
    assert bp.reject_non_vip() is False

    await sup.tick(kritis)  # freeze_media
    await sup.tick(kritis)  # skeleton → backpressure reject-only
    assert bp.reject_non_vip() is True
    assert bp.evaluate(0, "worker_chat", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(999, "control", 0) is BackpressureDecision.ALLOW  # VIP kebal

    # Pulih bertahap: 2 tick sehat per anak tangga.
    for _ in range(2):
        await sup.tick(snap())  # skeleton → freeze_media
    assert bp.reject_non_vip() is False
    for _ in range(2):
        await sup.tick(snap())  # freeze_media → reduce_parallelism
    assert bm.slots("worker_chat") == max(
        1, round(settings.bulkhead.per_lane_slots["worker_chat"] * 0.5)
    )  # masih paralelisme setengah
    for _ in range(2):
        await sup.tick(snap())  # reduce_parallelism → L0
    assert bm.slots("worker_chat") == settings.bulkhead.per_lane_slots["worker_chat"]
    assert bm.slots("control") == settings.bulkhead.per_lane_slots["control"]


async def test_standalone_tanpa_bulkhead_backpressure(db, settings, events) -> None:
    """Supervisor tanpa wiring tetap berfungsi (modul berdiri sendiri)."""
    sup = DegradationSupervisor(settings, db, events)
    assert await sup.tick(snap(ram_available_mb=100.0)) == "reduce_parallelism"
    assert await sup.tick(snap()) == "reduce_parallelism"
    assert await sup.tick(snap()) == "L0"
    # Sentinel di-reuse: heartbeat checkpoint per siklus ikut tertulis.
    row = db.query_one(
        "SELECT * FROM checkpoints WHERE kind='heartbeat'"
        " ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    assert row is not None
    assert json.loads(row["state_json"])["level"] == "L0"


async def test_sentinel_injected_dipakai_bersama(db, settings, events) -> None:
    """Sentinel injeksi (polos) diikat adapter supervisor — satu otoritas."""
    sent = Sentinel(settings, db, events)  # reswatch=None → diikat adapter
    sup = DegradationSupervisor(settings, db, events, sentinel=sent)
    await sup.tick(snap(ram_available_mb=100.0))
    assert sent.level() == sup.level() == "reduce_parallelism"
    # Instance Sentinel berbagi state: level() langsung terlihat dari luar.
    assert sent.parallelism() == 1  # efek reduce_parallelism via API Sentinel


async def test_level_aman_untuk_rung_tak_dikenal(db, settings, events) -> None:
    """at_or_above terhadap nama yang tidak ada di ladder → False (defensif)."""
    sup = DegradationSupervisor(settings, db, events)
    await sup.tick(snap(ram_available_mb=100.0))
    assert sup.at_or_above("reduce_parallelism") is True
    assert sup.at_or_above("rung_khayalan") is False
