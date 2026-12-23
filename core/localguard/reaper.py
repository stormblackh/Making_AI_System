"""ZombieReaper — sweep proses lokal yang menggantung (E-LOC-01, ARCH §6.3/6.7).

Deteksi per sweep (scheduler memanggil tiap ``reaper_interval_s``):
  1. ``cpu_times()`` total tidak bertambah sejak sweep sebelumnya selama
     >= ``zombie_cpu_idle_min`` menit → dianggap zombie CPU-idle;
  2. usia job > 2 x timeout job → safety-net hard timeout;
Proses yang sudah hilang (NoSuchProcess) di-unregister diam-diam.
Eksekusi kill: SIGTERM ke process group → tunggu 3 detik → SIGKILL group.
Jam (clock) & pabrik proses (proc_factory) injectable agar test tidak butuh sleep nyata.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from collections.abc import Callable
from typing import Any

import psutil

from core.config_loader import Settings
from core.ids import new_id
from core.state.events_repo import EventsRepo

# Tenggang (detik) setelah SIGTERM sebelum eskalasi ke SIGKILL.
_TERM_GRACE_S = 3.0


def _cpu_total(cpu_times: Any) -> float:
    """Total waktu CPU proses: user+system+anak, plus iowait sebagai sinyal aktivitas.

    psutil >= 7 tidak menyediakan atribut ``.total`` pada cpu_times proses,
    maka dijumlahkan manual (padanan maksud spesifikasi "cpu_times().total").
    iowait ikut dihitung supaya proses yang sibuk I/O tidak salah dibunuh.
    """
    total = 0.0
    for field in ("user", "system", "children_user", "children_system", "iowait"):
        total += float(getattr(cpu_times, field, 0.0))
    return total


class ZombieReaper:
    """Registry proses lokal berjalan + pemburu zombie (dipakai Sandbox & worker media)."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        clock: Callable[[], float] = time.monotonic,
        proc_factory: Callable[[int], Any] = psutil.Process,
    ) -> None:
        self.settings = settings
        self.events = events
        self._clock = clock
        self._proc_factory = proc_factory
        # job_id -> {pid, kind, timeout_s, started, last_cpu, last_cpu_ts, idle_since}
        self._jobs: dict[str, dict[str, Any]] = {}

    def register(self, pid: int, kind: str, timeout_s: float) -> str:
        """Catat proses baru untuk dipantau; kembalikan job_id."""
        job_id = new_id("job_")
        self._jobs[job_id] = {
            "pid": int(pid),
            "kind": kind,
            "timeout_s": float(timeout_s),
            "started": self._clock(),
            "last_cpu": None,
            "last_cpu_ts": None,
            "idle_since": None,
        }
        return job_id

    def unregister(self, job_id: str) -> None:
        """Hapus job dari pemantauan (idempoten — dipanggil saat job selesai normal)."""
        self._jobs.pop(job_id, None)

    async def sweep(self) -> int:
        """Periksa seluruh job terdaftar; bunuh yang zombie/idle/kelewat umur.

        Return: jumlah proses yang dibunuh pada sweep ini.
        """
        idle_min_s = float(self.settings.local_resources.zombie_cpu_idle_min) * 60.0
        now = self._clock()
        killed = 0
        for job_id in list(self._jobs):
            rec = self._jobs[job_id]
            try:
                proc = self._proc_factory(rec["pid"])
                cpu = _cpu_total(await asyncio.to_thread(proc.cpu_times))
            except psutil.NoSuchProcess:
                # proses sudah mati → unregister diam-diam, bukan zombie lagi.
                self._jobs.pop(job_id, None)
                continue
            except psutil.Error:
                # akses ditolak dsb. — tidak bisa dinilai, biarkan terdaftar.
                continue
            # CPU tidak bertambah sejak sweep sebelumnya → mulai/lanjutkan masa idle.
            if rec["last_cpu"] is not None and cpu <= rec["last_cpu"]:
                if rec["idle_since"] is None:
                    rec["idle_since"] = rec["last_cpu_ts"]
            else:
                rec["idle_since"] = None
            reason: str | None = None
            if rec["idle_since"] is not None and (now - rec["idle_since"]) >= idle_min_s:
                reason = "cpu_idle"
            if reason is None and (now - rec["started"]) > rec["timeout_s"] * 2:
                reason = "hard_timeout"
            if reason is not None:
                await self._kill(job_id, rec, reason)
                killed += 1
                continue
            rec["last_cpu"] = cpu
            rec["last_cpu_ts"] = now
        return killed

    async def _kill(self, job_id: str, rec: dict[str, Any], reason: str) -> None:
        """SIGTERM process group → tunggu _TERM_GRACE_S → SIGKILL; catat event."""
        pid = int(rec["pid"])
        # 1) terminate: idealnya ke seluruh process group (anak dibuat session leader).
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            with contextlib.suppress(Exception):
                self._proc_factory(pid).terminate()
        # 2) beri tenggang 3 detik untuk mati rapi.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self._proc_factory(pid).wait, _TERM_GRACE_S)
        # 3) masih hidup → SIGKILL group.
        if psutil.pid_exists(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except OSError:
                with contextlib.suppress(Exception):
                    self._proc_factory(pid).kill()
        self._jobs.pop(job_id, None)
        await self.events.alog(
            "zombie_killed", "warn", {"pid": pid, "kind": rec["kind"], "reason": reason}
        )
