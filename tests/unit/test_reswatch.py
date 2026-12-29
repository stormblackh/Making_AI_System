"""Unit test core/localguard/reswatch.py — watchdog RAM/disk/termal (E-LOC-03/04).

Probe palsu → deterministik; ambang dibaca dari settings (SSOT swarm_config.yaml):
ram_floor_mb=1500, ram_critical_mb=800, disk_high_pct=85, disk_critical_pct=93
(persen pemakaian → bebas <15 high, <7 critical), thermal_throttle_c=85.
"""

from __future__ import annotations

from core.localguard.reswatch import ResourceSnapshot, ResourceWatch


class SeqProbe:
    """Probe palsu: memuntahkan (ram_mb, disk_free_pct, thermal_c) berurutan.

    Nilai terakhir diulang bila sudah habis, sehingga anti-spam bisa diuji.
    """

    def __init__(self, seq: list[tuple[float, float, float | None]]) -> None:
        self.seq = list(seq)

    def __call__(self) -> tuple[float, float, float | None]:
        if len(self.seq) > 1:
            return self.seq.pop(0)
        return self.seq[0]


def test_snapshot_default_dan_level_valid():
    snap = ResourceSnapshot(ram_avail_mb=100.0, disk_free_pct=50.0)
    assert snap.thermal_c is None
    assert snap.level == "ok"
    assert snap.ram_avail_mb == 100.0


def test_klasifikasi_level(settings, events):
    """Semua cabang klasifikasi: ok/high/critical dari RAM & disk, floor termal."""
    ram_floor = float(settings.local_resources.ram_floor_mb)
    ram_crit = float(settings.local_resources.ram_critical_mb)
    disk_high = float(settings.local_resources.disk_high_pct)
    disk_crit = float(settings.local_resources.disk_critical_pct)
    thermal = float(settings.local_resources.thermal_throttle_c)
    cases: list[tuple[tuple[float, float, float | None], str]] = [
        ((8000.0, 50.0, 30.0), "ok"),
        ((ram_floor - 300, 50.0, None), "high"),  # RAM di bawah floor, di atas critical
        ((5000.0, 100.0 - disk_high - 2, None), "high"),  # disk pakai > ambang high
        ((ram_crit - 100, 50.0, None), "critical"),  # RAM < critical
        ((5000.0, 100.0 - disk_crit - 1, None), "critical"),  # disk pakai > ambang critical
        ((5000.0, 50.0, thermal + 10), "floor"),  # termal >= throttle
        ((5000.0, 100.0 - disk_high + 6, 40.0), "ok"),  # tepat di bawah ambang → sehat
        ((ram_crit - 100, 100.0 - disk_crit - 1, thermal + 10), "critical"),  # termal TIDAK menimpa
    ]
    for values, expected in cases:
        watch = ResourceWatch(settings, events, probe=lambda v=values: v)
        snap = watch.sample()
        assert snap.level == expected, f"{values} → {snap.level}, harapan {expected}"
        assert snap.ram_avail_mb == values[0]


def test_event_hanya_saat_transisi(settings, events):
    """Sequence ok → high → critical → ok menghasilkan TEPAT 3 event (anti-spam)."""
    probe = SeqProbe(
        [
            (8000.0, 50.0, None),  # ok (baseline, tanpa event)
            (1200.0, 50.0, None),  # high → ram_floor
            (1200.0, 50.0, None),  # masih high → TANPA event baru
            (700.0, 50.0, None),  # critical → ram_critical
            (8000.0, 50.0, None),  # pulih → resources_ok
        ]
    )
    watch = ResourceWatch(settings, events, probe=probe)
    levels = [watch.check().level for _ in range(5)]
    assert levels == ["ok", "high", "high", "critical", "ok"]

    ram_floor = events.recent(kind="ram_floor")
    ram_critical = events.recent(kind="ram_critical")
    resources_ok = events.recent(kind="resources_ok")
    assert len(ram_floor) == 1
    assert len(ram_critical) == 1
    assert len(resources_ok) == 1
    total = len(ram_floor) + len(ram_critical) + len(resources_ok)
    assert total == 3  # tepat 3: transisi saja
    assert ram_floor[0]["severity"] == "warn"
    assert ram_critical[0]["severity"] == "error"
    assert resources_ok[0]["severity"] == "info"


def test_event_disk_dan_termal(settings, events):
    """Transisi karena disk dan termal memakai kind + severity yang benar."""
    # ambang disk dihitung dari SSOT (anti-brittle w6)
    free_high = 100.0 - settings.local_resources.disk_high_pct - 2
    free_crit = 100.0 - settings.local_resources.disk_critical_pct - 1
    thermal_hot = settings.local_resources.thermal_throttle_c + 10.0
    probe = SeqProbe(
        [
            (8000.0, free_high, None),  # disk pakai > high → disk_high
            (8000.0, free_crit, None),  # disk pakai > critical → disk_critical
            (8000.0, 50.0, None),  # pulih → ok → resources_ok
            (8000.0, 50.0, thermal_hot),  # panas → floor → thermal_throttle
        ]
    )
    watch = ResourceWatch(settings, events, probe=probe)
    assert watch.check().level == "high"
    assert watch.check().level == "critical"
    assert watch.check().level == "ok"
    assert watch.check().level == "floor"
    assert len(events.recent(kind="disk_high")) == 1
    disk_critical = events.recent(kind="disk_critical")
    assert len(disk_critical) == 1
    assert disk_critical[0]["severity"] == "error"
    thermal = events.recent(kind="thermal_throttle")
    assert len(thermal) == 1
    assert thermal[0]["severity"] == "warn"
    # pulih juga terekam (resources_ok), tetap transisi saja
    assert len(events.recent(kind="resources_ok")) == 1


def test_event_pertama_baseline_tanpa_event(settings, events):
    """Konstruksi baru + level ok sejak awal → nol event (baseline dianggap ok)."""
    probe = SeqProbe([(9000.0, 60.0, None)])
    watch = ResourceWatch(settings, events, probe=probe)
    for _ in range(3):
        assert watch.check().level == "ok"
    assert events.recent() == []


def test_probe_default_sanity(settings, events):
    """Probe produksi psutil menghasilkan nilai masuk-akal (hardware nyata)."""
    watch = ResourceWatch(settings, events)
    snap = watch.check()
    assert snap.ram_avail_mb > 0
    assert 0.0 <= snap.disk_free_pct <= 100.0
    assert snap.level in {"ok", "floor", "high", "critical"}
