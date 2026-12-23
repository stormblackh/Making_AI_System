"""ResourceWatch — watchdog RAM/disk/termal laptop (E-LOC-03/04, ARCH §6.7).

Menyampel resource lokal tiap dipanggil scheduler/watchdog dan menentukan level:
  - "critical": RAM < ram_critical_mb ATAU disk bebas < (100 - disk_critical_pct);
  - "high"    : RAM < ram_floor_mb     ATAU disk bebas < (100 - disk_high_pct);
  - "floor"   : termal >= thermal_throttle_c (termal TIDAK menimpa critical/high);
  - "ok"      : sehat.
Event hanya diterbitkan sekali per TRANSISI level (anti-spam), dengan kind
ram_floor / ram_critical / disk_high / disk_critical / thermal_throttle /
resources_ok. Probe injectable supaya test deterministik tanpa hardware nyata.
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


class ResourceWatch:
    """Sampler + alarm transisi RAM/disk/termal — dipanggil periodik oleh watchdog."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        probe: Callable[[], tuple[float, float, float | None]] | None = None,
    ) -> None:
        self.settings = settings
        self.events = events
        self._probe = probe or _default_probe
        # Level terakhir untuk deteksi transisi; baseline dianggap "ok" sehingga
        # cuplikan pertama yang sehat tidak memicu event.
        self._level: Level = "ok"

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
