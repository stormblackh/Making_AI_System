"""Unit test core/localguard/guard.py — semaphore worker berat (E-LOC-04)."""

from __future__ import annotations

import asyncio

import pytest

from core.localguard.guard import ResourceGuard


async def test_job_kind_tidak_dikenal_ditolak(settings):
    """Kind di luar settings.local_resources.jobs → ValueError, tanpa slot diambil."""
    guard = ResourceGuard(settings)
    with pytest.raises(ValueError, match="job_ngarang"):
        async with guard.job("job_ngarang"):
            pass
    assert guard.running() == []
    assert guard.depth() == 0


async def test_semua_kind_terdaftar_diterima(settings):
    """Seluruh kind pada SSOT config bisa masuk/keluar konteks dengan bersih."""
    guard = ResourceGuard(settings)
    for kind in settings.local_resources.jobs:
        async with guard.job(kind):
            assert guard.depth(kind) == 1
        assert guard.depth(kind) == 0


async def test_semaphore_membatasi_konkurensi(settings):
    """4 job paralel → puncak konkurensi persis heavy_semaphore (2), bukan 4."""
    guard = ResourceGuard(settings)
    state = {"concurrent": 0, "peak": 0}

    async def worker(i: int) -> None:
        async with guard.job("blender", meta={"i": i}):
            state["concurrent"] += 1
            state["peak"] = max(state["peak"], state["concurrent"])
            await asyncio.sleep(0.05)
            state["concurrent"] -= 1

    await asyncio.gather(*(worker(i) for i in range(4)))
    assert state["peak"] == settings.local_resources.heavy_semaphore
    assert guard.running() == []
    assert guard.depth() == 0
    assert guard.depth("blender") == 0


async def test_job_mengantri_bila_slot_penuh(settings):
    """Job (slot+1) menunggu; baru jalan setelah ada pemegang slot yang selesai.

    w6: jumlah pemegang = heavy_semaphore SSOT (anti-brittle terhadap tuning).
    """
    guard = ResourceGuard(settings)
    order: list[str] = []
    released = asyncio.Event()
    n_slots = settings.local_resources.heavy_semaphore

    async def holder(tag: str) -> None:
        async with guard.job("ffmpeg"):
            order.append(f"{tag}-mulai")
            await released.wait()
            order.append(f"{tag}-selesai")

    async def queued(tag: str) -> None:
        async with guard.job("ffmpeg"):
            order.append(f"{tag}-jalan")

    holders = [
        asyncio.create_task(holder(chr(ord("a") + i))) for i in range(n_slots)
    ]
    await asyncio.sleep(0.02)  # semua holder memegang seluruh slot
    t3 = asyncio.create_task(queued("z"))
    await asyncio.sleep(0.02)  # z masih antri (semaphore penuh)
    assert guard.depth() == n_slots
    assert order == [f"{chr(ord('a') + i)}-mulai" for i in range(n_slots)]
    released.set()
    await asyncio.gather(*holders, t3)
    assert order[-1] == "z-jalan"  # queued hanya jalan setelah slot bebas


async def test_running_dan_meta_tercatat(settings):
    """Tabel internal memuat job_id/kind/meta/started_monotonic selama konteks aktif."""
    guard = ResourceGuard(settings)
    async with guard.job("sandbox_exec", meta={"node": "node_x"}):
        running = guard.running()
        assert len(running) == 1
        rec = running[0]
        assert rec["job_id"].startswith("job_")
        assert rec["kind"] == "sandbox_exec"
        assert rec["meta"] == {"node": "node_x"}
        assert rec["started_monotonic"] > 0
        assert guard.depth() == 1
        assert guard.depth("local_tts") == 0
    assert guard.running() == []


async def test_unregister_saat_body_raise(settings):
    """Body raise → job tetap dilepas & semaphore kembali (anti slot bocor)."""
    guard = ResourceGuard(settings)
    with pytest.raises(RuntimeError, match="boom"):
        async with guard.job("local_embed"):
            raise RuntimeError("boom")
    assert guard.running() == []
    assert guard.depth() == 0
    # slot harusnya bisa dipakai lagi
    async with guard.job("local_embed"):
        assert guard.depth() == 1
