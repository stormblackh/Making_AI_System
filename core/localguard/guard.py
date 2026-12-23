"""ResourceGuard — semaphore worker berat + tabel job lokal (ARCH §6.7, E-LOC-04).

Membatasi jumlah job lokal berat (blender/sandbox/ffmpeg/embed/tts) yang berjalan
paralel via asyncio.Semaphore agar RAM/CPU laptop tidak membeku selama sesi 12 jam.
Seluruh parameter dari ``settings.local_resources`` (SSOT config/swarm_config.yaml).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from core.config_loader import Settings
from core.ids import new_id


class ResourceGuard:
    """Penjaga slot worker berat: semaphore global + registry job berjalan.

    Dipakai scheduler/worker media sebelum men-spawn proses lokal berat.
    Satu job lokal = satu slot semaphore (E-LOC-01: anti leak akumulasi).
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        lr = settings.local_resources
        self._semaphore = asyncio.Semaphore(lr.heavy_semaphore)
        # Tabel internal job yang SEDANG berjalan: job_id -> record.
        self._jobs: dict[str, dict[str, Any]] = {}

    @asynccontextmanager
    async def job(
        self, kind: str, *, meta: dict[str, Any] | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Konteks akuisisi satu slot untuk job lokal berat.

        - ``kind`` wajib terdaftar di ``settings.local_resources.jobs``,
          selain itu ValueError (sebelum menyentuh semaphore);
        - akuisisi ``asyncio.Semaphore(heavy_semaphore)`` (antrian FIFO otomatis);
        - job tercatat di tabel internal selama konteks aktif; keluar konteks →
          unregister + release (meskipun body raise).

        Yield: record job {job_id, kind, meta, started_monotonic} — jangan dimutasi.
        """
        jobs = self.settings.local_resources.jobs
        if kind not in jobs:
            raise ValueError(f"jenis job lokal tidak dikenal: {kind!r} (valid: {jobs})")
        async with self._semaphore:
            job_id = new_id("job_")
            record: dict[str, Any] = {
                "job_id": job_id,
                "kind": kind,
                "meta": dict(meta) if meta else None,
                "started_monotonic": time.monotonic(),
            }
            self._jobs[job_id] = record
            try:
                yield record
            finally:
                # unregister; release semaphore terjadi otomatis via async with.
                self._jobs.pop(job_id, None)

    def running(self) -> list[dict[str, Any]]:
        """Snapshot (salinan) seluruh job yang sedang memegang slot."""
        return [dict(rec) for rec in self._jobs.values()]

    def depth(self, kind: str | None = None) -> int:
        """Jumlah job berjalan; bila ``kind`` diberikan, hanya job dengan kind itu."""
        if kind is None:
            return len(self._jobs)
        return sum(1 for rec in self._jobs.values() if rec["kind"] == kind)
