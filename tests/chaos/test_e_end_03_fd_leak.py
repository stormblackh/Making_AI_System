"""tests/chaos/test_e_end_03_fd_leak.py — chaos E-END-03: fd/connection leak nyata.

Skenario (EDGE_CASES §7.3): komponen membocorkan file-descriptor per iterasi
(HTTP client / koneksi DB tidak ditutup); Sentinel memantau
``psutil.Process().num_fds()`` tiap tick — growth melewati
``settings.local_resources.fd_high_watermark`` harus memicu alarm, dan leak
yang ditutup harus pulih (endurance 12 jam: jumlah fd kembali ke baseline).

Yang dikunci regresi:
  (a) hook produksi ``ResourceWatch.check_fds()`` menghitung fd via psutil,
      menyimpan baseline pada tick pertama, dan membawa ``growth`` di payload;
  (b) bocorkan 20 fd NYATA (``os.open`` berulang pada satu tmpfile) dengan
      ambang diturunkan lewat ``settings.model_copy(update=...)`` menjadi
      ``baseline + 10`` -> event ``fd_leak_suspected`` (severity warn)
      tercatat TEPAT SEKALI (anti-spam: tick kedua saat masih bocor tidak
      menambah event);
  (c) endurance: setelah seluruh fd ditutup + ``gc.collect()``, tick berikutnya
      TIDAK alert lagi, event pulih ``fd_leak_cleared`` (info) terbit, dan
      jumlah fd kembali <= baseline + 5 (tidak ada residu leak).

Offline & deterministik: fd dibuka/ditutup langsung oleh test di proses yang
sama yang dipantau reswatch — tanpa jeda nyata, tanpa subprocess timing race.
"""

from __future__ import annotations

import asyncio
import gc
import json
import os
from pathlib import Path

import psutil
import pytest

from core.config_loader import Settings
from core.localguard.reswatch import ResourceWatch
from core.state.events_repo import EventsRepo

# Skala test (bukan parameter produksi — konstanta teknis seperti _SETTLE_S di
# test_e_loc_01): ambang tetap mengalir dari settings, hanya digeser ke
# baseline + margin agar leak 20 fd deterministik melewatinya.
_LEAK_MARGIN = 10  # watermark = baseline + 10 (resep task E-END-03)
_LEAK_N = 20  # jumlah fd yang dibocorkan test
_RECOVER_TOL = 5  # toleransi drift fd pasca-pulih (endurance: <= baseline+5)

# psutil num_fds hanya ada di Unix; skip rapih di platform tanpa counter fd.
pytestmark = pytest.mark.skipif(
    not hasattr(psutil.Process(), "num_fds"),
    reason="psutil.Process().num_fds tidak tersedia di platform ini",
)


def _settings_watermark_rendah(settings: Settings, baseline: int) -> Settings:
    """Turunkan fd_high_watermark ke baseline+margin via copy(update=...).

    Baseline diukur runtime (tiap proses punya jumlah fd istirahat berbeda),
    lalu ambang ditanam kembali ke kontrak settings supaya hook produksi
    membaca nilai yang sama — tidak ada hardcode di kode produksi.
    """
    local = settings.local_resources.model_copy(
        update={"fd_high_watermark": baseline + _LEAK_MARGIN}
    )
    return settings.model_copy(update={"local_resources": local})


async def test_fd_leak_alert_anti_spam_lalu_pulih(
    settings: Settings, events: EventsRepo, tmp_path: Path
) -> None:
    """Leak 20 fd nyata -> 1x fd_leak_suspected (warn); ditutup -> pulih."""
    proc = psutil.Process()
    baseline = proc.num_fds()
    low = _settings_watermark_rendah(settings, baseline)
    watch = ResourceWatch(low, events)

    # --- tick sehat: baseline fd dicatat, jauh di bawah ambang, tanpa event.
    rest = await asyncio.to_thread(watch.check_fds)
    assert rest == pytest.approx(baseline, abs=_RECOVER_TOL)
    assert events.recent(kind="fd_leak_suspected") == []
    assert events.recent(kind="fd_leak_cleared") == []

    # --- bocorkan _LEAK_N fd nyata pada satu tmpfile (loop os.open).
    leak_path = tmp_path / "e_end_03_leak.bin"
    leaked_fds = [
        os.open(leak_path, os.O_RDONLY | os.O_CREAT, 0o600) for _ in range(_LEAK_N)
    ]
    try:
        # OS benar-benar melihat leak: jumlah fd proses naik ~_LEAK_N.
        assert proc.num_fds() >= baseline + _LEAK_N

        # --- tick saat bocor: melewati watermark -> event warn tercatat.
        spiking = await asyncio.to_thread(watch.check_fds)
        assert spiking > baseline + _LEAK_MARGIN
        rows = events.recent(kind="fd_leak_suspected")
        assert len(rows) == 1
        assert rows[0]["severity"] == "warn"
        payload = json.loads(rows[0]["payload"])
        assert payload["fds"] == spiking
        assert payload["watermark"] == baseline + _LEAK_MARGIN
        assert payload["baseline"] == pytest.approx(baseline, abs=_RECOVER_TOL)
        # growth di atas baseline ~ jumlah fd yang dibocorkan (toleransi drift).
        assert payload["growth"] >= _LEAK_N - _RECOVER_TOL

        # --- tick kedua SAAT MASIH bocor: anti-spam — tidak ada event baru.
        still = await asyncio.to_thread(watch.check_fds)
        assert still > baseline + _LEAK_MARGIN
        assert len(events.recent(kind="fd_leak_suspected")) == 1
        assert events.recent(kind="fd_leak_cleared") == []
    finally:
        # --- pulih: seluruh fd bocor ditutup + GC (komponen resettable).
        for fd in leaked_fds:
            os.close(fd)
    gc.collect()

    # --- endurance: fd kembali <= baseline+5, tidak alert lagi, event pulih.
    healed = await asyncio.to_thread(watch.check_fds)
    assert healed <= baseline + _RECOVER_TOL
    assert len(events.recent(kind="fd_leak_suspected")) == 1  # tidak alert lagi
    cleared = events.recent(kind="fd_leak_cleared")
    assert len(cleared) == 1
    assert cleared[0]["severity"] == "info"
    payload_cleared = json.loads(cleared[0]["payload"])
    assert payload_cleared["fds"] == healed
    assert payload_cleared["growth"] <= _RECOVER_TOL
    # Tick sehat setelah pulih tetap hening (tidak ada event bloat fd dobel).
    assert await asyncio.to_thread(watch.check_fds) <= baseline + _RECOVER_TOL
    assert len(events.recent(kind="fd_leak_suspected")) == 1
    assert len(events.recent(kind="fd_leak_cleared")) == 1
