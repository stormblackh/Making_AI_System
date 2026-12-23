"""tests/chaos/test_e_obs_04_cascading_failure.py — chaos E-OBS-04 (§8.4).

Skenario (EDGE_CASES §8.4): komponen gagal berantai — seluruh slot lane
worker_media (hanya 1 slot) dipegang SATU task yang HANG (menunggu
asyncio.Event yang tidak pernah di-set selama serangan; wait_for timeout
pendek hanya pengaman anti-test-menggantung). Banjir tugas media menyusul
sehingga antrean admission penuh.

Yang dikunci regresi:
  (a) lane lain (worker_chat/control) tetap memproses tugas sampai selesai
      dalam waktu wajar — bulkhead mengisolasi lane yang sekarat tanpa lock
      global (anti cascading failure);
  (b) BulkheadDeferred pada media DITANGANI (ditangkap + dihitung, bukan
      exception tak-tertangani yang meruntuhkan runner);
  (c) event bulkhead_saturated tercatat tepat sekali (debounce);
  (d) setelah task hang dilepas (event di-set), lane media pulih dan
      sisa antrean tersalurkan sampai habis.
"""

from __future__ import annotations

import asyncio
import json
import time

from core.bulkhead import BulkheadDeferred, BulkheadManager


async def run_media(bm: BulkheadManager, work_s: float) -> str:
    """Satu tugas worker_media; BulkheadDeferred ditangani (bukan crash)."""
    try:
        async with await bm.acquire("worker_media"):
            await asyncio.sleep(work_s)
        return "ok"
    except BulkheadDeferred:
        # Ditangani: pemanggil produksi (pool) akan me-requeue tugas ini.
        return "deferred"


async def run_lane(bm: BulkheadManager, lane: str, work_s: float) -> str:
    """Satu tugas lane sehat (tidak boleh gagal apa pun)."""
    async with await bm.acquire(lane):
        await asyncio.sleep(work_s)
    return "ok"


async def test_media_hang_tidak_menyeret_lane_lain(settings, events) -> None:
    """Kegagalan berantai di media terisolasi; lane lain hidup; media pulih."""
    # Backoff/attempt kecil supaya fase defer berlangsung instan.
    bm = BulkheadManager(settings, events, max_defer_attempts=2, defer_backoff_s=0.005)
    release = asyncio.Event()

    async def hang_media() -> None:
        async with await bm.acquire("worker_media"):
            # "Hang": event tidak pernah di-set selama fase serangan;
            # timeout 5 s hanyalah pengaman supaya test tidak menggantung.
            await asyncio.wait_for(release.wait(), timeout=5.0)

    hang_task = asyncio.create_task(hang_media())
    await asyncio.sleep(0.01)  # satu-satunya slot media kini dipegang task hang
    assert bm.stats()["worker_media"]["used"] == 1

    # Banjir 40 tugas media: 32 mengisi antrean admission (queue_cap), 8 defer.
    media_flood = [asyncio.create_task(run_media(bm, 0.001)) for _ in range(40)]
    await asyncio.sleep(0.05)
    assert bm.depth("worker_media") == 32  # antrean admission penuh
    assert bm.stats()["worker_media"]["used"] == 1  # hang masih memegang slot

    # ---- (a) lane lain tetap hidup sampai selesai dalam waktu wajar
    t0 = time.monotonic()
    chat = await asyncio.wait_for(
        asyncio.gather(*(run_lane(bm, "worker_chat", 0.005) for _ in range(24))),
        timeout=3.0,
    )
    ctrl = await asyncio.wait_for(
        asyncio.gather(*(run_lane(bm, "control", 0.005) for _ in range(12))),
        timeout=3.0,
    )
    elapsed = time.monotonic() - t0
    assert all(r == "ok" for r in chat + ctrl)
    assert len(chat) == 24 and len(ctrl) == 12
    assert elapsed < 2.0  # isolasi: tidak ikut terseret media yang sekarat

    # ---- (b) defer terjadi dan ditangani; (c) event jenuh tepat sekali.
    sat = events.recent(kind="bulkhead_saturated")
    assert len(sat) == 1
    assert json.loads(sat[0]["payload"])["lane"] == "worker_media"
    assert json.loads(sat[0]["payload"])["depth"] == 32

    # ---- (d) task hang dilepas → media pulih: antrean tersalurkan habis.
    release.set()
    await asyncio.wait_for(hang_task, timeout=2.0)
    results = await asyncio.wait_for(asyncio.gather(*media_flood), timeout=5.0)
    assert len(results) == 40
    assert set(results) <= {"ok", "deferred"}
    assert results.count("deferred") == 8  # 40 - 32 waiter yang lolos antrean
    assert results.count("ok") == 32

    # Tugas media baru langsung dilayani lagi (lane pulih penuh).
    t1 = time.monotonic()
    assert await asyncio.wait_for(run_media(bm, 0.001), timeout=1.0) == "ok"
    assert time.monotonic() - t1 < 1.0
    assert bm.stats()["worker_media"] == {"used": 0, "slots": 1, "depth": 0}
    assert bm.stats()["worker_chat"] == {"used": 0, "slots": 4, "depth": 0}
    # Tidak ada event jenuh tambahan setelah pulih (debounce tidak bocor).
    assert len(events.recent(kind="bulkhead_saturated")) == 1
