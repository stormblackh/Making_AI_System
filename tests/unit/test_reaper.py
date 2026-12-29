"""Unit test core/localguard/reaper.py — zombie sweep (E-LOC-01).

Proses nyata (sleep 30 dtk) dipakai agar path SIGTERM/SIGKILL sungguhan teruji,
tetapi durasi idle/umur disimulasikan lewat clock palsu — tanpa sleep nyata.
"""

from __future__ import annotations

import json
import subprocess
import sys

import psutil

from core.localguard.reaper import ZombieReaper


class FakeClock:
    """Jam palsu (monotonic) — dimajukan manual dari test."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


class _FakeCpuTimes:
    """Mengimitasi hasil psutil cpu_times (cukup atribut user/system)."""

    def __init__(self, user: float) -> None:
        self.user = user
        self.system = 0.0


class _FakeBusyProc:
    """Proses palsu yang CPU-nya terus bertambah — pekerja sehat, bukan zombie."""

    def __init__(self) -> None:
        self.cpu = 10.0

    def cpu_times(self) -> _FakeCpuTimes:
        return _FakeCpuTimes(self.cpu)


def _spawn_sleep_process() -> subprocess.Popen:
    """Proses nyata yang tidur 30 detik — target sweep yang realistic."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )


def _payload(events, kind: str) -> dict:
    """Payload event terbaru (disimpan sebagai JSON teks di kolom events.payload)."""
    rows = events.recent(kind=kind)
    assert rows, f"event {kind} tidak ditemukan"
    return json.loads(rows[0]["payload"])


def _cleanup(proc: subprocess.Popen) -> None:
    """Pastikan proses uji mati & ter-reap apa pun hasil assertion."""
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=5)


async def test_register_unregister_idempotent(settings, events):
    clock = FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    job_id = reaper.register(12345, "blender", 600.0)
    reaper.unregister(job_id)
    reaper.unregister(job_id)  # unregister ganda tidak error
    assert await reaper.sweep() == 0
    assert events.recent(kind="zombie_killed") == []


async def test_sweep_bunuh_proses_cpu_idle(settings, events):
    """Proses nyata tidur + clock dimajukan > zombie_cpu_idle_min → dibunuh + event."""
    clock = FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    proc = _spawn_sleep_process()
    try:
        reaper.register(proc.pid, "blender", 600.0)
        assert await reaper.sweep() == 0  # sweep-1: catat cpu awal, belum menilai
        idle_s = settings.local_resources.zombie_cpu_idle_min * 60
        clock.advance(idle_s + 1)
        assert await reaper.sweep() == 1
        assert not psutil.pid_exists(proc.pid)  # benar-benar mati & ter-reap
    finally:
        _cleanup(proc)
    payload = _payload(events, "zombie_killed")
    assert payload == {"pid": proc.pid, "kind": "blender", "reason": "cpu_idle"}
    assert events.recent(kind="zombie_killed")[0]["severity"] == "warn"


async def test_idle_butuh_durasi_minimum(settings, events):
    """CPU diam < zombie_cpu_idle_min belum dibunuh; melewati ambang baru dibunuh."""
    clock = FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    proc = _spawn_sleep_process()
    try:
        reaper.register(proc.pid, "ffmpeg", 600.0)
        assert await reaper.sweep() == 0  # baseline cpu
        idle_thr = settings.local_resources.zombie_cpu_idle_min * 60.0
        clock.advance(idle_thr - 5)  # idle di bawah ambang SSOT
        assert await reaper.sweep() == 0  # masih dipertaruhkan
        clock.advance(6)  # total idle melewati ambang
        assert await reaper.sweep() == 1
        assert not psutil.pid_exists(proc.pid)
    finally:
        _cleanup(proc)
    assert _payload(events, "zombie_killed")["reason"] == "cpu_idle"


async def test_sweep_bunuh_job_kelewat_umur(settings, events):
    """Usia job > 2 x timeout → dibunuh dengan reason hard_timeout (safety net)."""
    clock = FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    proc = _spawn_sleep_process()
    try:
        reaper.register(proc.pid, "ffmpeg", 0.001)  # timeout super kecil
        assert await reaper.sweep() == 0
        clock.advance(1.0)  # 1 dtk > 2*0.001, tetapi < idle minimum
        assert await reaper.sweep() == 1
        assert not psutil.pid_exists(proc.pid)
    finally:
        _cleanup(proc)
    payload = _payload(events, "zombie_killed")
    assert payload["reason"] == "hard_timeout"
    assert payload["kind"] == "ffmpeg"


async def test_sweep_proses_hilang_unregister_diam(settings, events):
    """Proses sudah mati saat sweep → unregister diam-diam, tanpa event."""
    reaper = ZombieReaper(settings, events, clock=FakeClock())
    proc = _spawn_sleep_process()
    proc.kill()
    proc.wait(timeout=5)  # pid sudah mati dan ter-reap
    try:
        reaper.register(proc.pid, "blender", 600.0)
        assert await reaper.sweep() == 0
        # peeks internal diperbolehkan di test modul sendiri: harusnya kosong
        assert reaper._jobs == {}
        assert events.recent(kind="zombie_killed") == []
    finally:
        _cleanup(proc)


async def test_sweep_membiarkan_proses_sibuk(settings, events):
    """CPU terus bertambah (proses sehat) → tidak pernah dibunuh walau tua."""
    clock = FakeClock()
    fake = _FakeBusyProc()
    busy_pid = 4_194_303  # tidak menyentuh OS — proc_factory palsu
    reaper = ZombieReaper(settings, events, clock=clock, proc_factory=lambda pid: fake)
    reaper.register(busy_pid, "blender", 600.0)
    assert await reaper.sweep() == 0
    # 2 ronde: umur total tetap < 2 x timeout 600 s (progres CPU terbukti me-reset
    # masa idle; pembunuhan hard_timeout diuji test terpisah — anti-brittle w6).
    for _ in range(2):
        clock.advance(settings.local_resources.zombie_cpu_idle_min * 60 + 1)
        fake.cpu += 1.5  # ada progres CPU → bukan zombie
        assert await reaper.sweep() == 0
    assert len(reaper._jobs) == 1  # tetap terdaftar, tidak dibunuh
    assert events.recent(kind="zombie_killed") == []
