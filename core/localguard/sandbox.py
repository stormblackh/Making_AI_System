"""Sandbox — eksekusi kode terisolasi tanpa root (E-LOC-05, ARCH §6.7).

Lapisan pertahanan (berurutan):
  1. Gerbang statis: scan pola berbahaya pada kode SEBELUM apa pun dijalankan;
  2. Network-deny: ``socket.socket`` di-monkeypatch lewat sitecustomize di PYTHONPATH;
  3. ulimit anak via preexec_fn: RLIMIT_CPU/NPROC/AS/FSIZE (stdlib ``resource``, Linux);
  4. Fresh process ``python -I``, session terpisah, env minimal, hard timeout wall-clock;
  5. Proses anak teregistrasi ke ZombieReaper bila disuntik (dibersihkan saat selesai).

Catatan deviasi: ``python -I`` (isolated) MENGABAIKAN PYTHONPATH, sehingga
sitecustomize network-deny tidak termuat otomatis; karena itu eksekusi memakai
bootstrap ``_netdeny/_sbx_run.py`` yang memuat sitecustomize secara eksplisit.
File sitecustomize + PYTHONPATH tetap ditulis sesuai spesifikasi sehingga mekanisme
netdeny tetap berlaku bila flag isolated dilepas.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import resource
import signal
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel

import core.paths as paths
from core.config_loader import Settings
from core.ids import ulid
from core.state.events_repo import EventsRepo

# Plafon teknis anak sandbox (anggota tetap spesifikasi E-LOC-05 — konstanta teknis).
_RLIMIT_AS_BYTES = 512 * 1024 * 1024  # address space maks 512 MB
_RLIMIT_FSIZE_BYTES = 64 * 1024 * 1024  # ukuran file tulis maks 64 MB
_TAIL_CHARS = 4000  # panjang ekor stdout/stderr yang disimpan


class SandboxResult(BaseModel):
    """Hasil satu eksekusi sandbox (kontrak di batas modul — pydantic)."""

    exit_code: int = -1
    stdout_tail: str = ""
    stderr_tail: str = ""
    timed_out: bool = False
    blocked_reason: str | None = None
    duration_s: float = 0.0


# --- Gerbang statis -----------------------------------------------------------

# Pola berbahaya: (nama, regex). Deteksi sederhana & konservatif — false positive
# lebih aman daripada lolosnya percobaan escape (lapis ulimit/netdeny tetap siaga).
_GATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("socket", re.compile(r"\bsocket\b")),
    ("httpx", re.compile(r"\bhttpx\b")),
    ("requests", re.compile(r"\brequests\b")),
    ("urllib.request", re.compile(r"\burllib\.request\b")),
    ("http.client", re.compile(r"\bhttp\.client\b")),
    ("subprocess", re.compile(r"\bsubprocess\b")),
    ("os.system", re.compile(r"\bos\.system\b")),
    ("os.popen", re.compile(r"\bos\.popen\b")),
    ("shutil.rmtree", re.compile(r"\bshutil\.rmtree\b")),
    ("__import__", re.compile(r"__import__")),
    ("ctypes", re.compile(r"\bctypes\b")),
    ("eval()", re.compile(r"\beval\(")),
    ("exec()", re.compile(r"\bexec\(")),
    ("Path.home", re.compile(r"\bPath\.home\b")),
    ("/etc/", re.compile(r"['\"~/]/etc\b|/etc/")),
    ("~/.ssh", re.compile(r"~/?\.ssh")),
)
# open(  dengan path literal absolut di luar workspace/ (E-SW-03).
_OPEN_ABS_RE = re.compile(r"open\(\s*['\"]([^'\"]+)['\"]")


def _is_abs_outside_workspace(path: str) -> bool:
    """True bila path literal absolut (POSIX/Windows/~) dan menunjuk keluar jail."""
    is_abs = path.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", path) is not None
    if not is_abs:
        return False
    norm = path.replace("\\", "/")
    if ".." in norm:  # traversal dari workspace/ ke atas juga ditolak
        return True
    return not (norm.startswith("workspace/") or "/workspace/" in norm)


def scan_code(code: str) -> list[str]:
    """Scan statis kode sebelum dieksekusi; kembalikan daftar nama pola yang cocok."""
    found: list[str] = [name for name, rx in _GATE_PATTERNS if rx.search(code)]
    for match in _OPEN_ABS_RE.finditer(code):
        if _is_abs_outside_workspace(match.group(1)):
            found.append("open(absolute)")
    return found


# --- Network-deny tanpa root --------------------------------------------------

_SITECUSTOMIZE_PY = '''\
"""sitecustomize sandbox — dibuat otomatis core/localguard/sandbox.py, jangan edit.

Network-deny tanpa root: socket.socket diganti kelas yang selalu menolak,
sehingga percakapan jaringan apa pun dari kode sandbox gagal cepat.
"""
import socket


class _BlockedSocket(socket.socket):
    """Pengganti socket.socket — seluruh koneksi jaringan ditolak."""

    def __init__(self, *args, **kwargs):
        raise RuntimeError("network denied")


socket.socket = _BlockedSocket
'''

_BOOTSTRAP_PY = '''\
"""Bootstrap sandbox: -I mengabaikan PYTHONPATH, sitecustomize dimuat eksplisit."""
import os
import runpy
import sys

_here = os.path.dirname(os.path.abspath(__file__))
if _here not in sys.path:
    sys.path.insert(0, _here)
import sitecustomize  # noqa: F401 — memasang network-deny

# python -I mengabaikan user site-packages; tambahkan secara eksplisit dari
# env MAIS_USER_SITE (diset parent process) agar paket via pip --user (mis.
# pytest) tetap importabel di dalam sandbox subprocess.
_usp = os.environ.get("MAIS_USER_SITE")
if _usp and _usp not in sys.path:
    sys.path.append(_usp)

_target = sys.argv[1]
sys.argv = sys.argv[1:]
runpy.run_path(_target, run_name="__main__")
'''


def write_netdeny(workdir_rel: str) -> Path:
    """Tulis/segarkan paket network-deny ``_netdeny/`` di bawah ``workdir_rel``.

    Berisi ``sitecustomize.py`` (monkeypatch socket) + ``_sbx_run.py`` (bootstrap).
    Idempoten dan atomik — aman dipanggil tiap eksekusi. Return: direktori _netdeny.
    """
    netdeny = paths.resolve_write(f"{workdir_rel}/_netdeny")
    paths.atomic_write_text(netdeny / "sitecustomize.py", _SITECUSTOMIZE_PY)
    paths.atomic_write_text(netdeny / "_sbx_run.py", _BOOTSTRAP_PY)
    return netdeny


def _make_preexec(cpu_s: int, max_procs: int) -> Callable[[], None]:
    """Bangun preexec_fn pemasang ulimit di anak (dipanggil sebelum exec)."""

    def _apply() -> None:
        # Hanya syscall ringan — tanpa import/lock Python di dalam preexec.
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        with contextlib.suppress(OSError):
            resource.setrlimit(resource.RLIMIT_NPROC, (max_procs, max_procs))
        with contextlib.suppress(OSError):
            resource.setrlimit(resource.RLIMIT_AS, (_RLIMIT_AS_BYTES, _RLIMIT_AS_BYTES))
        with contextlib.suppress(OSError):
            resource.setrlimit(resource.RLIMIT_FSIZE, (_RLIMIT_FSIZE_BYTES, _RLIMIT_FSIZE_BYTES))

    return _apply


def _tail(text: str) -> str:
    """Simpan hanya ekor output (agar hasil panjang tidak membengkak blackboard)."""
    return text[-_TAIL_CHARS:]


class Sandbox:
    """Eksekusi kode hasil agen dalam subprocess python terisolasi (runner local_sandbox)."""

    def __init__(
        self, settings: Settings, events: EventsRepo, *, reaper: Any | None = None
    ) -> None:
        self.settings = settings
        self.events = events
        self.reaper = reaper

    async def run_code(
        self,
        code: str,
        *,
        workdir_rel: str = "workspace/temp",
        timeout_s: float | None = None,
        cpu_s: int | None = None,
    ) -> SandboxResult:
        """Jalankan ``code`` terisolasi; gerbang statis dapat menolak TANPA eksekusi.

        - timeout_s default ``local_resources.hard_timeouts.sandbox_s``;
        - cpu_s (RLIMIT_CPU) default ``verification.sandbox.max_cpu_s``.
        """
        # 1) Gerbang statis — sebelum ada penulisan/eksekusi apa pun.
        patterns = scan_code(code)
        if patterns:
            await self.events.alog("sandbox_blocked", "security", {"patterns": patterns})
            return SandboxResult(
                blocked_reason="pola terlarang terdeteksi: " + ", ".join(patterns)
            )

        sbx_cfg = self.settings.verification.sandbox
        lr = self.settings.local_resources
        eff_timeout = float(timeout_s if timeout_s is not None else lr.hard_timeouts.sandbox_s)
        eff_cpu = int(cpu_s if cpu_s is not None else sbx_cfg.max_cpu_s)

        # 2) Tulis skrip + dir kerja via PathJail (E-SW-03) dan siapkan netdeny.
        uid = ulid()
        script = paths.resolve_write(f"{workdir_rel}/sandbox_{uid}.py")
        workdir = paths.resolve_write(f"{workdir_rel}/sbx_{uid}")
        paths.atomic_write_text(script, code)
        workdir.mkdir(parents=True, exist_ok=True)
        netdeny_dir = write_netdeny(workdir_rel) if sbx_cfg.network == "deny" else None

        if netdeny_dir is not None:
            argv = [sys.executable, "-I", str(netdeny_dir / "_sbx_run.py"), str(script)]
        else:
            argv = [sys.executable, "-I", str(script)]
        env = self._build_env(netdeny_dir, workdir)

        # 3) Fresh subprocess terisolasi: session sendiri + ulimit.
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            preexec_fn=_make_preexec(eff_cpu, sbx_cfg.max_procs),
        )
        reaper_job: str | None = None
        if self.reaper is not None:
            reaper_job = self.reaper.register(proc.pid, "sandbox_exec", eff_timeout)
        try:
            timed_out = False
            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=eff_timeout)
            except TimeoutError:
                # 4) Hard timeout: bunuh seluruh process group, lalu kumpulkan sisa output.
                timed_out = True
                self._kill_group(proc)
                out_b, err_b = await proc.communicate()
            duration = time.monotonic() - started
        finally:
            if reaper_job is not None and self.reaper is not None:
                self.reaper.unregister(reaper_job)
        return SandboxResult(
            exit_code=proc.returncode if proc.returncode is not None else -1,
            stdout_tail=_tail(out_b.decode("utf-8", "replace")),
            stderr_tail=_tail(err_b.decode("utf-8", "replace")),
            timed_out=timed_out,
            duration_s=duration,
        )

    def _build_env(self, netdeny_dir: Path | None, workdir: Path) -> dict[str, str]:
        """Env anak: minimal bila dikonfigurasi, selalu + PYTHONPATH netdeny."""
        import site as _site_mod
        sbx_cfg = self.settings.verification.sandbox
        if sbx_cfg.env_minimal:
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "PYTHONHASHSEED": "0",
                "HOME": str(workdir),
            }
        else:
            env = dict(os.environ)
        # User site-packages (pip --user) tidak terlihat oleh python -I di anak;
        # sampaikan lewat env agar _BOOTSTRAP_PY bisa menambahkannya ke sys.path.
        env["MAIS_USER_SITE"] = _site_mod.getusersitepackages() or ""
        if netdeny_dir is not None:
            env["PYTHONPATH"] = str(netdeny_dir)
        return env

    @staticmethod
    def _kill_group(proc: asyncio.subprocess.Process) -> None:
        """SIGKILL seluruh process group anak (start_new_session → pgid == pid)."""
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
