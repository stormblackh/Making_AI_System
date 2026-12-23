"""tests/chaos/test_e_loc_01_zombie.py — chaos E-LOC-01: zombie process nyata.

Skenario (EDGE_CASES §5.1): proses lokal (worker "blender") menggantung —
hidup tapi CPU-nya diam. ZombieReaper harus mendeteksi + membunuh.

Yang dikunci regresi:
  - sweep#1 (clock t0): baseline CPU dicatat, killed == 0 (belum menilai idle);
  - tunggu 0.3 dtk + clock maju > zombie_cpu_idle_min menit:
    sweep#2 -> killed == 1, proses BENAR-BENAR mati (poll() != None);
  - event ``zombie_killed`` payload {pid, kind="blender", reason="cpu_idle"}
    (prioritas deteksi: cpu_idle didahulukan daripada hard-timeout);
  - sweep#3: job sudah unregister -> idempoten, tanpa event dobel.

Proses nyata di-spawn via subprocess (session leader sendiri supaya SIGTERM
process-group reaper tidak menyentuh proses test); durasi idle disimulasikan
lewat clock palsu — tidak ada sleep menit-nyata.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys

from core.config_loader import Settings
from core.localguard.reaper import ZombieReaper
from core.state.events_repo import EventsRepo

_SETTLE_S = 0.3  # jeda nyata supaya start-up interpreter selesai (CPU stabil)


class FakeClock:
    """Jam monotonic palsu — dimajukan manual dari test."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def _spawn_sleeper() -> subprocess.Popen:
    """Proses nyata yang tidur 120 detik — zombie yang realistis.

    start_new_session=True: anak jadi session leader sendiri sehingga
    killpg reaper hanya menyerang group proses ini, bukan proses pytest.
    """
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        start_new_session=True,
    )


async def test_zombie_cpu_idle_dibunuh_dengan_event(
    settings: Settings, events: EventsRepo
) -> None:
    """Sweep dua fase: baseline -> idle >= ambang -> kill + event."""
    proc = _spawn_sleeper()
    clock = FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    try:
        # beri waktu start-up selesai supaya pembacaan CPU stabil di asleep
        await asyncio.sleep(_SETTLE_S)
        reaper.register(proc.pid, "blender", timeout_s=1.0)

        # sweep#1 (clock t0): catat cpu awal — belum ada yang dibunuh.
        assert await reaper.sweep() == 0
        assert events.recent(kind="zombie_killed") == []

        # proses tidur nyata 0.3 dtk (cpu diam), clock maju melewati ambang.
        await asyncio.sleep(_SETTLE_S)
        clock.advance(settings.local_resources.zombie_cpu_idle_min * 60 + 1)

        # sweep#2: cpu_idle >= zombie_cpu_idle_min -> dibunuh.
        assert await reaper.sweep() == 1
        assert proc.poll() is not None  # proses benar-benar mati

        # sweep#3: job sudah unregister — idempoten, tidak ada kill dobel.
        assert await reaper.sweep() == 0
    finally:
        if proc.poll() is None:  # pragma: no cover — hanya bila assert gagal
            proc.kill()
        proc.wait(timeout=5)

    rows = events.recent(kind="zombie_killed")
    assert len(rows) == 1
    assert rows[0]["severity"] == "warn"
    payload = json.loads(rows[0]["payload"])
    # reason "cpu_idle" menunjukkan deteksi idle menang atas hard-timeout
    # (umur job 301 dtk juga > 2*timeout_s=2, tapi cpu_idle dicek lebih dulu).
    assert payload == {"pid": proc.pid, "kind": "blender", "reason": "cpu_idle"}
