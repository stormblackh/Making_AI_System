"""ResourceWatch — watchdog RAM/disk/termal laptop (E-LOC-03/04, ARCH §6.7).

Menyampel resource lokal tiap dipanggil scheduler/watchdog dan menentukan level:
  - "critical": RAM < ram_critical_mb ATAU disk bebas < (100 - disk_critical_pct);
  - "high"    : RAM < ram_floor_mb     ATAU disk bebas < (100 - disk_high_pct);
  - "floor"   : termal >= thermal_throttle_c (termal TIDAK menimpa critical/high);
  - "ok"      : sehat.
Event hanya diterbitkan sekali per TRANSISI level (anti-spam), dengan kind
ram_floor / ram_critical / disk_high / disk_critical / thermal_throttle /
resources_ok. Probe injectable supaya test deterministik tanpa hardware nyata.

Hook tambahan E-END-03 (EDGE_CASES §7.3): `check_fds()` memantau jumlah
file-descriptor proses ini (psutil `num_fds()`) terhadap
`settings.local_resources.fd_high_watermark` — transisi melewati ambang
menerbitkan `fd_leak_suspected` (warn), pulih menerbitkan `fd_leak_cleared`
(info). Dipanggil Sentinel berkala (resep 5 menit) terpisah dari `check()`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import psutil
from pydantic import BaseModel

import core.paths as paths
from core.config_loader import Settings
from core.state.events_repo import EventsRepo

# Sensor termal Linux standar (sysfs — telemetry sistem, setara psutil, bukan
# I/O konten agen sehingga tidak melalui PathJail yang memang tak memuat /sys).
_THERMAL_ZONE = Path("/sys/class/thermal/thermal_zone0/temp")

Level = Literal["ok", "floor", "high", "critical"]


class ResourceSnapshot(BaseModel):
    """Satu cuplikan resource lokal + level keseluruhan (kontrak batas modul)."""

    ram_avail_mb: float
    disk_free_pct: float
    thermal_c: float | None = None
    level: Level = "ok"


def _default_probe() -> tuple[float, float, float | None]:
    """Probe produksi: (RAM tersedia MB, disk bebas %, termal °C|None).

    Persen psutil adalah PEMAKAIAN; disimpan sebagai persen KEBEBASAN agar
    ambang (100 - disk_*_pct) langsung bisa dibandingkan.
    """
    ram_mb = psutil.virtual_memory().available / (1024 * 1024)
    usage = psutil.disk_usage(str(paths.project_root()))
    thermal: float | None = None
    with contextlib.suppress(OSError, ValueError):
        thermal = int(_THERMAL_ZONE.read_text().strip()) / 1000.0
    return ram_mb, 100.0 - usage.percent, thermal


def _default_fd_probe() -> int | None:
    """Probe fd produksi (E-END-03): jumlah fd proses ini, None bila tak tersedia.

    `psutil.Process().num_fds()` hanya ada di Unix (Linux/macOS); platform lain
    (mis. Windows) tidak punya counter fd — monitor fd cukup dilewati.
    """
    counter = getattr(psutil.Process(), "num_fds", None)
    if counter is None:
        return None
    with contextlib.suppress(psutil.Error, OSError):
        return int(counter())
    return None


class ResourceWatch:
    """Sampler + alarm transisi RAM/disk/termal — dipanggil periodik oleh watchdog."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        probe: Callable[[], tuple[float, float, float | None]] | None = None,
        fd_probe: Callable[[], int | None] | None = None,
    ) -> None:
        self.settings = settings
        self.events = events
        self._probe = probe or _default_probe
        # Probe fd injectable (E-END-03); None default -> psutil num_fds.
        self._fd_probe = fd_probe or _default_fd_probe
        # Level terakhir untuk deteksi transisi; baseline dianggap "ok" sehingga
        # cuplikan pertama yang sehat tidak memicu event.
        self._level: Level = "ok"
        # E-END-03: baseline fd dicatat pada check_fds() pertama; flag anti-spam
        # untuk transisi naik/turun melewati fd_high_watermark.
        self._fd_baseline: int | None = None
        self._fd_leaking = False

    def sample(self) -> ResourceSnapshot:
        """Ambil satu cuplikan resource dan klasifikasikan levelnya."""
        lr = self.settings.local_resources
        ram_mb, disk_free_pct, thermal = self._probe()
        if ram_mb < lr.ram_critical_mb or disk_free_pct < (100 - lr.disk_critical_pct):
            level: Level = "critical"
        elif ram_mb < lr.ram_floor_mb or disk_free_pct < (100 - lr.disk_high_pct):
            level = "high"
        elif thermal is not None and thermal >= lr.thermal_throttle_c:
            level = "floor"
        else:
            level = "ok"
        return ResourceSnapshot(
            ram_avail_mb=ram_mb,
            disk_free_pct=disk_free_pct,
            thermal_c=thermal,
            level=level,
        )

    def check(self) -> ResourceSnapshot:
        """Sample + terbitkan event HANYA bila level berubah sejak check terakhir."""
        snap = self.sample()
        if snap.level != self._level:
            kind, severity = self._event_for(snap)
            self.events.log(
                kind,
                severity,
                {
                    "level": snap.level,
                    "ram_avail_mb": round(snap.ram_avail_mb, 1),
                    "disk_free_pct": round(snap.disk_free_pct, 1),
                    "thermal_c": snap.thermal_c,
                },
            )
            self._level = snap.level
        return snap

    def _event_for(self, snap: ResourceSnapshot) -> tuple[str, str]:
        """Pilih (kind, severity) untuk transisi menuju level snapshot ini."""
        lr = self.settings.local_resources
        if snap.level == "critical":
            # Penyebab dominan: RAM dulu, lalu disk (termal tidak menimpa critical).
            if snap.ram_avail_mb < lr.ram_critical_mb:
                return "ram_critical", "error"
            return "disk_critical", "error"
        if snap.level == "high":
            if snap.ram_avail_mb < lr.ram_floor_mb:
                return "ram_floor", "warn"
            return "disk_high", "warn"
        if snap.level == "floor":
            return "thermal_throttle", "warn"
        return "resources_ok", "info"

    # --------------------------------------------------------------- E-END-03

    def check_fds(self) -> int:
        """Pantau jumlah fd proses ini (E-END-03, EDGE_CASES §7.3).

        - Pemanggilan PERTAMA menyimpan baseline fd; pemanggilan berikutnya
          membawa ``growth`` = fd sekarang - baseline di payload event.
        - Melewati ``settings.local_resources.fd_high_watermark`` menerbitkan
          ``fd_leak_suspected`` (warn) SEKALI per transisi (anti-spam, pola
          `check()`); menurun kembali di bawah ambang -> ``fd_leak_cleared``
          (info). Kondisi yang bertahan tidak mengulang event.
        - Platform tanpa ``num_fds`` (Windows): return 0, monitor dilewati.

        Return jumlah fd saat ini (untuk di-log Sentinel / diuji chaos).
        """
        current = self._fd_probe()
        if current is None:
            return 0
        if self._fd_baseline is None:
            self._fd_baseline = current
        watermark = int(self.settings.local_resources.fd_high_watermark)
        payload = {
            "fds": current,
            "watermark": watermark,
            "baseline": self._fd_baseline,
            "growth": current - self._fd_baseline,
        }
        if current > watermark:
            if not self._fd_leaking:
                self.events.log("fd_leak_suspected", "warn", payload)
                self._fd_leaking = True
        elif self._fd_leaking:
            self.events.log("fd_leak_cleared", "info", payload)
            self._fd_leaking = False
        return current
