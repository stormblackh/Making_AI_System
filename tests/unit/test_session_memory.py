"""Test unit core/session_memory — 4 file markdown sesi + steering.

Semua penulisan lewat PathJail ke tmp_root; file steering ditanam seperti
yang dilakukan dashboard (resolve_write + atomic_write_text).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.paths as paths
from core.config_loader import Settings
from core.session_memory import SessionMemory, SteeringCommand

RUN_ID = "run_test_01"


@pytest.fixture()
def mem(settings: Settings) -> SessionMemory:
    """SessionMemory yang sudah di-init untuk satu run di tmp_root."""
    m = SessionMemory(settings, RUN_ID)
    m.init(
        goal="Bangun demo game 2D",
        mission_id="mission_1",
        now="2026-01-15T08:00:00.000Z",
    )
    return m


def _session_dir(tmp_root: Path) -> Path:
    return tmp_root / "memory" / "session" / RUN_ID


def _write_steering(text: str) -> None:
    """Meniru dashboard menulis steering.md (via PathJail, atomik)."""
    rel = f"memory/session/{RUN_ID}/steering.md"
    paths.atomic_write_text(paths.resolve_write(rel), text)


# ------------------------------------------------------------------ init 4 file

def test_init_creates_four_files(mem: SessionMemory, tmp_root: Path) -> None:
    d = _session_dir(tmp_root)
    for name in ("session_state.md", "timeline.md", "files.md", "handoff.md"):
        assert (d / name).exists(), f"file {name} harus dibuat init()"
    state = (d / "session_state.md").read_text(encoding="utf-8")
    assert "| Field | Nilai |" in state
    assert "| status | running |" in state
    assert "| goal | Bangun demo game 2D |" in state
    assert "| mission_id | mission_1 |" in state
    assert "| started | 2026-01-15T08:00:00.000Z |" in state
    handoff = (d / "handoff.md").read_text(encoding="utf-8")
    assert "## Handoff" in handoff


# ------------------------------------------------------- timeline / files / state

def test_append_timeline_record_file_set_state(mem: SessionMemory, tmp_root: Path) -> None:
    d = _session_dir(tmp_root)

    mem.append_timeline("Sesi dimulai", ts="2026-01-15T08:05:00.000Z")
    timeline = (d / "timeline.md").read_text(encoding="utf-8")
    assert "- **2026-01-15T08:05:00.000Z** — Sesi dimulai" in timeline

    mem.append_timeline("Node n_1 selesai", ts="2026-01-15T08:10:00.000Z")
    timeline = (d / "timeline.md").read_text(encoding="utf-8")
    assert timeline.count("- **") == 2

    mem.record_file("workspace/assets/images/hero.png", "hasil render FLUX")
    files = (d / "files.md").read_text(encoding="utf-8")
    assert "| workspace/assets/images/hero.png | hasil render FLUX |" in files

    mem.set_state("status", "paused")
    state = (d / "session_state.md").read_text(encoding="utf-8")
    assert "| status | paused |" in state
    assert "| status | running |" not in state

    # Kunci yang belum ada ditambahkan sebagai baris baru.
    mem.set_state("progress", "3/10 node")
    state = (d / "session_state.md").read_text(encoding="utf-8")
    assert "| progress | 3/10 node |" in state
    assert "| goal | Bangun demo game 2D |" in state  # baris lama tetap utuh


def test_write_handoff_replaces_section(mem: SessionMemory, tmp_root: Path) -> None:
    d = _session_dir(tmp_root)
    mem.write_handoff("Sisa QA node n_3; hasil render di workspace/assets.")
    text = (d / "handoff.md").read_text(encoding="utf-8")
    assert "## Handoff" in text
    assert "Sisa QA node n_3" in text
    assert "Belum ada catatan handoff" not in text

    # Penulisan kedua menimpa isi section lama.
    mem.write_handoff("Handoff kedua: lanjut render video.")
    text = (d / "handoff.md").read_text(encoding="utf-8")
    assert "Handoff kedua: lanjut render video." in text
    assert "Sisa QA node n_3" not in text


# ------------------------------------------------------------------ steering

def test_steering_missing_and_empty(mem: SessionMemory) -> None:
    assert mem.read_steering() is None
    assert mem.consume_steering() is None  # tidak boleh raise saat file absen
    _write_steering("\n\n")  # hanya baris kosong
    assert mem.read_steering() is None


def test_steering_consume_once(mem: SessionMemory, tmp_root: Path) -> None:
    _write_steering("STEER ganti warna\n")
    cmd = mem.read_steering()
    assert cmd is not None and cmd.kind == "steer" and cmd.text == "ganti warna"

    consumed = mem.consume_steering()
    assert consumed is not None and consumed.kind == "steer"
    assert consumed.text == "ganti warna"
    assert not (_session_dir(tmp_root) / "steering.md").exists()

    # Konsumsi kedua → None (file sudah dihapus).
    assert mem.consume_steering() is None


def test_steering_pause_resume_parsing(mem: SessionMemory) -> None:
    _write_steering("  pause  \n")
    assert mem.consume_steering() == SteeringCommand(kind="pause")

    _write_steering("ReSuMe\n")
    cmd = mem.consume_steering()
    assert cmd is not None and cmd.kind == "resume" and cmd.text is None

    _write_steering("STEER\n")  # steer tanpa teks
    cmd = mem.consume_steering()
    assert cmd is not None and cmd.kind == "steer" and cmd.text is None

    _write_steering("Halo\nSTEER abaikan\n")  # baris pertama tidak dikenali
    assert mem.read_steering() is None
