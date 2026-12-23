"""Unit test scripts/watchdog_main.py — is_stale + check_once (tanpa loop).

main() loop tak berujung sengaja tidak diuji; bagian yang dipakai loop
(is_stale, check_once) dipisah supaya bisa diuji deterministik.
"""

from __future__ import annotations

import os
import time
from argparse import Namespace
from pathlib import Path

from scripts.watchdog_main import check_once, is_stale


def test_is_stale_mtime_tua(tmp_path: Path):
    hb = tmp_path / "hb.json"
    hb.write_text("{}", encoding="utf-8")
    old = time.time() - 3600
    os.utime(hb, (old, old))
    assert is_stale(hb, max_age_s=90) is True


def test_is_stale_mtime_baru(tmp_path: Path):
    hb = tmp_path / "hb.json"
    hb.write_text("{}", encoding="utf-8")
    os.utime(hb, None)  # segar
    assert is_stale(hb, max_age_s=90) is False


def test_is_stale_now_eksplisit(tmp_path: Path):
    hb = tmp_path / "hb.json"
    hb.write_text("{}", encoding="utf-8")
    os.utime(hb, None)
    # clock dimajukan manual: heartbeat yang segar pun jadi basi
    assert is_stale(hb, max_age_s=90, now=time.time() + 1000) is True


def test_is_stale_file_hilang_dianggap_stale(tmp_path: Path):
    assert is_stale(tmp_path / "tidak_ada.json", max_age_s=90) is True


def _args(hb: Path, command: str) -> Namespace:
    """Namespace CLI watchdog untuk check_once (tanpa argparse)."""
    return Namespace(heartbeat=str(hb), command=command, interval=1, max_stale=90)


def test_check_once_stale_menjalankan_command(tmp_path: Path):
    hb = tmp_path / "hb.json"
    hb.write_text("{}", encoding="utf-8")
    old = time.time() - 600
    os.utime(hb, (old, old))
    marker = tmp_path / "restarted.flag"
    assert check_once(_args(hb, f"touch '{marker}'")) is True
    assert marker.exists()  # command benar-benar dijalankan
    # log restart tertulis di samping file heartbeat
    assert (tmp_path / "hb_restarts.log").exists()


def test_check_once_fresh_tidak_restart(tmp_path: Path):
    hb = tmp_path / "hb.json"
    hb.write_text("{}", encoding="utf-8")
    os.utime(hb, None)  # detak segar
    marker = tmp_path / "restarted.flag"
    assert check_once(_args(hb, f"touch '{marker}'")) is False
    assert not marker.exists()
    assert not (tmp_path / "hb_restarts.log").exists()
