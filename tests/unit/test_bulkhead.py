"""Unit test core/bulkhead.py — slot per lane, defer/reject, debounce, set_scale.

Offline murni: tidak ada I/O selain tabel events di DB tmp (fixture events).
Backoff/attempt defer dioverride lewat konstruktor supaya test instan.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from core.bulkhead import (
    BulkheadDeferred,
    BulkheadManager,
    BulkheadRejected,
)
from core.state.events_repo import EventsRepo


def payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    return [json.loads(r["payload"]) for r in events.recent(kind=kind, limit=10)][::-1]


async def hold(hang: asyncio.Event, bm: BulkheadManager, lane: str) -> None:
    """Pegang satu slot lane sampai `hang` di-set."""
    async with await bm.acquire(lane):
        await hang.wait()


async def penuhkan_antrean(bm: BulkheadManager, lane: str, n: int) -> list[asyncio.Task]:
    """Buat `n` waiter di antrean admission lane (tanpa menunggu selesai)."""
    tasks = [asyncio.create_task(bm.acquire(lane)) for _ in range(n)]
    await asyncio.sleep(0.05)  # beri kesempatan semua masuk antrean
    return tasks


async def selesai(tasks: list[asyncio.Task]) -> None:
    """Batalkan sisa waiter lalu redam CancelledError (bersih-bersih test)."""
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_slot_accounting_dan_stats(settings, events) -> None:
    """slots() dari per_lane_slots (fallback default_slots) + akuntansi used/depth."""
    bm = BulkheadManager(settings, events)
    # w6: nilai slot diambil DARI SSOT (anti-brittle terhadap tuning config)
    assert bm.slots("control") == settings.bulkhead.per_lane_slots["control"]
    assert bm.slots("critic") == settings.bulkhead.per_lane_slots["critic"]
    assert bm.slots("worker_chat") == settings.bulkhead.per_lane_slots["worker_chat"]
    assert bm.slots("worker_media") == settings.bulkhead.per_lane_slots["worker_media"]
    assert bm.slots("lane_tak_terdaftar") == settings.bulkhead.default_slots
    assert bm.depth("control") == 0

    lease = await bm.acquire("control")
    async with lease:
        assert lease.lane == "control"
        assert bm.stats()["control"] == {
            "used": 1,
            "slots": settings.bulkhead.per_lane_slots["control"],
            "depth": 0,
        }
    assert bm.stats()["control"]["used"] == 0
    # release idempoten: __aexit__ lalu release() manual tidak double-decrement.
    await lease.release()
    assert bm.stats()["control"]["used"] == 0


async def test_paralelisme_maks_sama_dengan_slot(settings, events) -> None:
    """20 job serentak di worker_chat: concurrency puncak == slot lane (SSOT)."""
    bm = BulkheadManager(settings, events)
    peak = 0
    current = 0

    async def job() -> None:
        nonlocal peak, current
        async with await bm.acquire("worker_chat"):
            current += 1
            peak = max(peak, current)
            await asyncio.sleep(0.005)
            current -= 1

    await asyncio.gather(*(job() for _ in range(20)))
    assert peak == settings.bulkhead.per_lane_slots["worker_chat"]
    assert bm.stats()["worker_chat"] == {
            "used": 0,
            "slots": settings.bulkhead.per_lane_slots["worker_chat"],
            "depth": 0,
        }


async def test_isolasi_lane_jenuh_tidak_menyeret_lane_lain(settings, events) -> None:
    """worker_media jenuh (slot + antrean penuh) — control/chat tetap lancar."""
    bm = BulkheadManager(settings, events, max_defer_attempts=1, defer_backoff_s=0.001)
    hang = asyncio.Event()
    holders = [
        asyncio.create_task(hold(hang, bm, "worker_media"))
        for _ in range(bm.slots("worker_media"))
    ]
    await asyncio.sleep(0.01)
    assert bm.stats()["worker_media"]["used"] == bm.slots("worker_media")

    cap = settings.bulkhead.queue_cap
    waiters = await penuhkan_antrean(bm, "worker_media", cap)
    assert bm.depth("worker_media") == cap  # antrean admission penuh (queue_cap)

    # Lane lain tidak terseret — tidak ada lock global.
    for _ in range(5):
        async with await bm.acquire("control"):
            pass
        async with await bm.acquire("worker_chat"):
            pass

    # Kedatangan baru di media jenuh → defer → BulkheadDeferred setelah batas.
    with pytest.raises(BulkheadDeferred) as exc:
        await bm.acquire("worker_media")
    assert exc.value.lane == "worker_media"
    assert exc.value.attempts == 1

    # Lepas holder → waiter pertama masuk; sisanya dibatalkan (bersih-bersih).
    hang.set()
    await asyncio.gather(*holders)
    await selesai(waiters)


async def test_saturated_action_reject(settings, events) -> None:
    """saturated_action='reject' → BulkheadRejected langsung saat jenuh."""
    settings.bulkhead.saturated_action = "reject"
    bm = BulkheadManager(settings, events)
    hang = asyncio.Event()
    holders = [
        asyncio.create_task(hold(hang, bm, "worker_media"))
        for _ in range(bm.slots("worker_media"))
    ]
    await asyncio.sleep(0.01)
    cap = settings.bulkhead.queue_cap
    waiters = await penuhkan_antrean(bm, "worker_media", cap)

    with pytest.raises(BulkheadRejected) as exc:
        await bm.acquire("worker_media")
    assert exc.value.lane == "worker_media"
    assert exc.value.slots == settings.bulkhead.per_lane_slots["worker_media"]
    assert exc.value.queue_cap == cap
    # Event jenuh tetap tercatat sebelum penolakan.
    assert len(payloads(events, "bulkhead_saturated")) == 1

    hang.set()
    await asyncio.gather(*holders)
    await selesai(waiters)


async def test_event_saturated_debounce_dan_rearm(settings, events) -> None:
    """Event bulkhead_saturated sekali per transisi penuh (debounce + re-arm)."""
    bm = BulkheadManager(settings, events, max_defer_attempts=3, defer_backoff_s=0.001)
    hang = asyncio.Event()
    holders = [
        asyncio.create_task(hold(hang, bm, "worker_media"))
        for _ in range(bm.slots("worker_media"))
    ]
    await asyncio.sleep(0.01)

    # Jenuh + beberapa attempt defer berturut → event tetap satu.
    cap = settings.bulkhead.queue_cap
    waiters = await penuhkan_antrean(bm, "worker_media", cap)
    for _ in range(3):
        with pytest.raises(BulkheadDeferred):
            await bm.acquire("worker_media")
    rows = payloads(events, "bulkhead_saturated")
    assert len(rows) == 1
    assert rows[0]["lane"] == "worker_media"
    assert rows[0]["slots"] == settings.bulkhead.per_lane_slots["worker_media"]
    assert rows[0]["depth"] == cap
    assert rows[0]["queue_cap"] == cap

    # Antrean melonggar (waiter dibatalkan) lalu jenuh lagi → event kedua.
    await selesai(waiters)
    waiters2 = await penuhkan_antrean(bm, "worker_media", cap)
    with pytest.raises(BulkheadDeferred):
        await bm.acquire("worker_media")
    assert len(payloads(events, "bulkhead_saturated")) == 2

    hang.set()
    await asyncio.gather(*holders)
    await selesai(waiters2)


async def test_defer_sukses_saat_slot_bebas_kembali(settings, events) -> None:
    """Defer tidak selalu gagal: slot bebas saat backoff → tugas tetap masuk."""
    settings.bulkhead.queue_cap = 2
    bm = BulkheadManager(settings, events, max_defer_attempts=10, defer_backoff_s=0.01)
    hang = asyncio.Event()
    holders = [
        asyncio.create_task(hold(hang, bm, "worker_media"))
        for _ in range(bm.slots("worker_media"))
    ]
    await asyncio.sleep(0.01)

    async def guna(work_s: float) -> str:
        async with await bm.acquire("worker_media"):
            await asyncio.sleep(work_s)
        return "ok"

    # Dua waiter mengisi antrean (queue_cap=2) → kedatangan baru masuk defer.
    workers = [asyncio.create_task(guna(0.05)) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert bm.depth("worker_media") == 2
    late = asyncio.create_task(guna(0.0))
    await asyncio.sleep(0.02)  # late kini berputar di siklus defer backoff
    assert not late.done()

    # Holder dilepas → slot mengalir: 2 waiter + late semuanya selesai.
    hang.set()
    hasil = await asyncio.wait_for(
        asyncio.gather(*holders, *workers, late), timeout=2.0
    )
    assert hasil[-1] == "ok"  # late sukses lewat jalur defer
    assert bm.stats()["worker_media"] == {
        "used": 0,
        "slots": settings.bulkhead.per_lane_slots["worker_media"],
        "depth": 0,
    }


async def test_set_scale_mengurangi_paralelisme(settings, events) -> None:
    """set_scale(0.5) memangkas concurrency puncak lane (round, floor 1 slot)."""
    bm = BulkheadManager(settings, events)
    pl = settings.bulkhead.per_lane_slots
    assert bm.slots("worker_chat") == pl["worker_chat"]
    bm.set_scale(0.5)
    assert bm.slots("worker_chat") == max(1, round(pl["worker_chat"] * 0.5))
    assert bm.slots("control") == max(1, round(pl["control"] * 0.5))
    assert bm.slots("critic") == max(1, round(pl["critic"] * 0.5))
    assert bm.slots("worker_media") == max(1, round(pl["worker_media"] * 0.5))  # floor 1

    peak = 0
    current = 0

    async def job() -> None:
        nonlocal peak, current
        async with await bm.acquire("worker_chat"):
            current += 1
            peak = max(peak, current)
            await asyncio.sleep(0.005)
            current -= 1

    await asyncio.gather(*(job() for _ in range(12)))
    assert peak == max(1, round(settings.bulkhead.per_lane_slots["worker_chat"] * 0.5))

    bm.set_scale(1.0)  # pulih ke slot SSOT
    assert bm.slots("worker_chat") == settings.bulkhead.per_lane_slots["worker_chat"]
    assert bm.slots("control") == settings.bulkhead.per_lane_slots["control"]


async def test_set_scale_per_lane_dan_lane_baru(settings, events) -> None:
    """set_scale per lane hanya menyentuh lane itu; lane baru ikut scale global."""
    bm = BulkheadManager(settings, events)
    pl = settings.bulkhead.per_lane_slots
    bm.set_scale(0.5, lane="worker_chat")
    assert bm.slots("worker_chat") == max(1, round(pl["worker_chat"] * 0.5))
    assert bm.slots("control") == pl["control"]  # lane lain tak tersentuh

    bm.set_scale(0.5)  # global
    assert bm.slots("critic") == max(1, round(pl["critic"] * 0.5))
    assert bm.slots("lane_baru") == max(
        1, round(settings.bulkhead.default_slots * 0.5)
    )

    with pytest.raises(ValueError):
        bm.set_scale(0.0)


async def test_set_scale_penyusutan_dengan_holder_dan_waiter(settings, events) -> None:
    """Penyusutan kapasitas saat ada holder+waiter: holder lama sah, baru menunggu."""
    bm = BulkheadManager(settings, events)
    half = max(1, round(settings.bulkhead.per_lane_slots["worker_chat"] * 0.5))
    leases = [await bm.acquire("worker_chat") for _ in range(half)]  # used n/half
    bm.set_scale(0.5)  # kapasitas menyusut — holder lama tetap sah
    waiter = asyncio.create_task(bm.acquire("worker_chat"))
    await asyncio.sleep(0.02)
    assert not waiter.done()  # penuh half/half — antre menunggu
    assert bm.stats()["worker_chat"] == {"used": half, "slots": half, "depth": 1}

    await leases[0].release()  # satu slot kembali → waiter masuk
    lease = await asyncio.wait_for(waiter, timeout=1.0)
    assert bm.stats()["worker_chat"]["used"] == half
    await lease.release()
    for lease_extra in leases[1:]:
        await lease_extra.release()
    assert bm.stats()["worker_chat"]["used"] == 0


async def test_disabled_bulkhead_melewati_gate(settings, events) -> None:
    """enabled=False → lease tanpa gating dan tanpa akuntansi slot."""
    settings.bulkhead.enabled = False
    bm = BulkheadManager(settings, events)
    leases = [await bm.acquire("worker_media") for _ in range(5)]
    assert bm.stats()["worker_media"]["used"] == 0  # tidak ada akuntansi
    for lease in leases:
        await lease.release()  # no-op, tidak boleh error
    assert bm.stats()["worker_media"]["used"] == 0
