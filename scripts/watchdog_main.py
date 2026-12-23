"""watchdog_main — watchdog eksternal proses utama MAIS (README "External watchdog").

Proses terpisah yang memantau file heartbeat dan me-restart command utama
(mis. ``mais run latest``) bila detak berhenti — lapisan terakhir bila loop
utama macet total (E-END-04) dan watchdog internal tidak bisa menolong.

Pemakaian (README):
    python scripts/watchdog_main.py --heartbeat memory/session/<run>/main_heartbeat.json \\
        --command "mais run latest" --interval 30

`is_stale()` dan `check_once()` murni/terpisah dari loop supaya bisa diuji
unit tanpa menjalankan loop tak berujung.
"""

from __future__ import annotations

import argparse
import signal
import subprocess
import sys
import time
from argparse import Namespace
from pathlib import Path

# CLI langsung (python scripts/watchdog_main.py): pastikan repo root di sys.path.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.ids import now_iso  # noqa: E402

# Default CLI (nilai spesifikasi README); bisa ditimpa via argumen.
DEFAULT_INTERVAL_S = 30.0
DEFAULT_MAX_STALE_S = 90.0


def is_stale(heartbeat_path: Path, *, max_age_s: float, now: float | None = None) -> bool:
    """True bila file heartbeat basi: mtime lebih tua dari max_age_s.

    File heartbeat yang belum ada dianggap basi — proses utama belum pernah
    berdetak sama sekali, jadi restart justru perilaku yang diinginkan.
    """
    try:
        mtime = heartbeat_path.stat().st_mtime
    except FileNotFoundError:
        return True
    now = time.time() if now is None else now
    return (now - mtime) > float(max_age_s)


def _append_restart_log(heartbeat_path: Path, line: str) -> None:
    """Tulis satu baris log restart di samping file heartbeat (best-effort)."""
    log_path = heartbeat_path.with_name(heartbeat_path.stem + "_restarts.log")
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        # kegagalan menulis log tidak boleh menghentikan watchdog
        pass


def check_once(args: Namespace) -> bool:
    """Satu iterasi pemeriksaan; return True bila restart dijalankan.

    Bila heartbeat stale: jalankan `args.command` via subprocess (shell=True),
    print log ke stdout, dan tulis baris log restart di samping heartbeat.
    """
    heartbeat = Path(args.heartbeat)
    if not is_stale(heartbeat, max_age_s=float(args.max_stale)):
        return False
    ts = now_iso()
    # Command berasal dari operator watchdog (CLI), memang sengaja shell=True.
    proc = subprocess.run(
        args.command, shell=True, capture_output=True, text=True, check=False
    )
    print(
        f"[watchdog] {ts} heartbeat stale ({heartbeat}) -> restart: "
        f"{args.command} (exit={proc.returncode})",
        flush=True,
    )
    _append_restart_log(
        heartbeat,
        f"{ts}\tcommand={args.command}\texit={proc.returncode}",
    )
    return True


def _build_parser() -> argparse.ArgumentParser:
    """Argumen CLI watchdog (nilai default sesuai spesifikasi README)."""
    parser = argparse.ArgumentParser(
        prog="watchdog_main",
        description="Pantau file heartbeat; jalankan command bila stale.",
    )
    parser.add_argument(
        "--heartbeat",
        required=True,
        help="Path file heartbeat proses utama (mis. memory/session/<run>/main_heartbeat.json)",
    )
    parser.add_argument(
        "--command",
        required=True,
        help="Command restart (dijalankan via shell), mis. 'mais run latest'",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        help=f"Jeda antar pemeriksaan, detik (default {DEFAULT_INTERVAL_S:g})",
    )
    parser.add_argument(
        "--max-stale",
        type=float,
        default=DEFAULT_MAX_STALE_S,
        help=f"Batas usia heartbeat sebelum dianggap stale (default {DEFAULT_MAX_STALE_S:g})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Loop watchdog sampai SIGINT/SIGTERM; return 0 saat keluar elegan."""
    args = _build_parser().parse_args(argv)
    stop = {"flag": False}

    def _request_stop(signum: int, _frame: object) -> None:
        stop["flag"] = True

    # Pasang handler supaya sinyal keluar terlihat elegan (return 0), bukan traceback.
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _request_stop)
        except ValueError:
            pass  # bukan main thread (mis. dipanggil dari test) — loop tak dipakai
    print(
        f"[watchdog] mulai: heartbeat={args.heartbeat} interval={args.interval:g}s "
        f"max_stale={args.max_stale:g}s (Ctrl-C untuk berhenti)",
        flush=True,
    )
    while not stop["flag"]:
        check_once(args)
        # Tidur dalam irian 1 detik supaya SIGTERM/SIGINT cepat terdeteksi.
        remaining = float(args.interval)
        while remaining > 0 and not stop["flag"]:
            time.sleep(min(1.0, remaining))
            remaining -= 1.0
    print("[watchdog] sinyal berhenti diterima — keluar elegan", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
