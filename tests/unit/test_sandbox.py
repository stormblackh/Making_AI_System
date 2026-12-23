"""Unit test core/localguard/sandbox.py — eksekusi terisolasi (E-LOC-05).

Subprocess python nyata (cepat: <2 dtk per kasus) — sesuai kebijakan test
subprocess lokal HOUSE_RULES; tidak ada akses file/network di luar tmp jail.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

import core.paths as paths
from core.localguard.reaper import ZombieReaper
from core.localguard.sandbox import Sandbox, write_netdeny


async def test_kode_baik_berhasil(settings, events):
    """(a) print(1+1) → exit 0, stdout '2'."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code("print(1+1)\n")
    assert result.exit_code == 0
    assert result.stdout_tail.strip() == "2"
    assert result.stderr_tail == ""
    assert result.timed_out is False
    assert result.blocked_reason is None
    assert result.duration_s >= 0
    assert events.recent(kind="sandbox_blocked") == []


async def test_gate_blokir_socket_tanpa_eksekusi(settings, events, tmp_root):
    """(b) import socket → gerbang statis memblokir, tidak ada file/eksekusi."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code("import socket\ns = socket.socket()\n")
    assert result.blocked_reason is not None
    assert "socket" in result.blocked_reason
    assert result.exit_code == -1
    assert result.timed_out is False
    assert result.duration_s == 0.0
    # TIDAK menjalankan apa pun: tidak ada skrip sandbox yang ditulis.
    assert not list((tmp_root / "workspace" / "temp").glob("sandbox_*.py"))
    rows = events.recent(kind="sandbox_blocked")
    assert len(rows) == 1
    assert rows[0]["severity"] == "security"
    assert "socket" in json.loads(rows[0]["payload"])["patterns"]


async def test_gate_blokir_open_etc_passwd(settings, events):
    """(e) open('/etc/passwd') → diblokir gerbang (path absolut luar workspace)."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code('with open("/etc/passwd") as f:\n    print(f.read())\n')
    assert result.blocked_reason is not None
    patterns = json.loads(events.recent(kind="sandbox_blocked")[0]["payload"])["patterns"]
    assert "open(absolute)" in patterns


@pytest.mark.parametrize(
    "code",
    [
        "eval('1+1')",
        "exec('x=1')",
        "import subprocess",
        "import ctypes",
        "import httpx",
        "import requests",
        "import urllib.request\nurllib.request.urlopen('http://localhost/')",
        "import http.client\nhttp.client.HTTPConnection('localhost')",
        "import os\nos.system('ls')",
        "import os\nos.popen('ls')",
        "__import__('os')",
        "from pathlib import Path\nPath.home()",
        "import shutil\nshutil.rmtree('/tmp/x')",
        "p = '/etc/hosts'\nprint(p)",
        "p = '~/.ssh/id_rsa'\nprint(p)",
    ],
)
async def test_gate_blokir_pola_lain(settings, events, code):
    """Sampel pola terlarang lain → blocked_reason + event security, tanpa eksekusi."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code(code)
    assert result.blocked_reason is not None
    assert result.exit_code == -1
    assert events.recent(kind="sandbox_blocked")


async def test_gate_menerima_open_relatif_workspace(settings, events):
    """open() path relatif di dalam workspace/ tidak dipersalahkan gerbang."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code(
        "with open('out.txt', 'w') as f:\n    f.write('ok')\nprint('done')\n"
    )
    assert result.blocked_reason is None
    assert result.exit_code == 0
    assert result.stdout_tail.strip() == "done"


async def test_infinite_loop_dibunuh_cpu_limit(settings, events):
    """(d) while True: pass dengan cpu_s=1 → terbunuh sinyal CPU, exit != 0."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code("while True:\n    pass\n", cpu_s=1, timeout_s=60)
    assert result.exit_code != 0  # SIGXCPU/SIGKILL dari RLIMIT_CPU
    assert result.timed_out is False  # bukan wall-time timeout
    assert result.duration_s < 30


async def test_wall_timeout(settings, events):
    """(f) time.sleep(30) dengan timeout_s=1 → timed_out True, proses dibunuh."""
    reaper = ZombieReaper(settings, events)
    sandbox = Sandbox(settings, events, reaper=reaper)
    result = await sandbox.run_code("import time\ntime.sleep(30)\n", timeout_s=1)
    assert result.timed_out is True
    assert result.exit_code != 0
    assert result.duration_s < 10
    # job sudah di-unregister dari reaper → sweep tak menemukan apa pun
    assert await reaper.sweep() == 0


async def test_stdout_tail_dipotong(settings, events):
    """Output > 4000 karakter hanya disimpan ekornya (anti blackboard bengkak)."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code("print('x' * 5000)\n", timeout_s=30)
    assert result.exit_code == 0
    assert len(result.stdout_tail) <= 4000
    assert result.stdout_tail.endswith("\n")
    assert set(result.stdout_tail.strip()) == {"x"}


async def test_traceback_masuk_stderr_tail(settings, events):
    """Kode error → exit != 0 dan traceback terekam di stderr_tail."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code("raise ValueError('kaboom')\n", timeout_s=30)
    assert result.exit_code != 0
    assert "kaboom" in result.stderr_tail


async def test_netdeny_memblokir_socket_runtime(settings, events, tmp_root):
    """Mekanisme netdeny bekerja di runtime: socket.socket() raise 'network denied'.

    (Gerbang statis menutup teks 'socket' pada run_code; ini menguji sitecustomize
    secara langsung — jalur (c) yang opsional di spesifikasi.)
    """
    netdeny = write_netdeny("workspace/temp")
    script = paths.resolve_write("workspace/temp/_probe_netdeny.py")
    paths.atomic_write_text(script, "import socket\nsocket.socket()\nprint('LEAK')\n")
    proc = subprocess.run(
        [sys.executable, "-I", str(netdeny / "_sbx_run.py"), str(script)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "network denied" in proc.stderr
    assert "LEAK" not in proc.stdout


async def test_netdeny_env_dan_workdir(settings, events, tmp_root):
    """Env anak minimal: HOME menunjuk dir kerja sbx_<ulid>, skrip tertulis di jail."""
    sandbox = Sandbox(settings, events)
    result = await sandbox.run_code(
        "import os\nprint(os.environ.get('HOME', '-'))\nprint(os.environ.get('PYTHONHASHSEED'))\n",
        timeout_s=30,
    )
    assert result.exit_code == 0
    lines = result.stdout_tail.strip().splitlines()
    assert "workspace/temp/sbx_" in lines[0].replace("\\", "/")
    assert lines[1] == "0"
    # file infrastruktur netdeny tertulis di jail
    assert (tmp_root / "workspace" / "temp" / "_netdeny" / "sitecustomize.py").exists()
