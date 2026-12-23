"""Test unit core/edge_tts_client — edge-tts asli TIDAK terpasang, jadi semua
lewat stub executable (tempfile + os.chmod 0o755) yang meniru CLI edge-tts.

Kasus: binary hilang -> TtsUnavailable; sukses (file WAV dummy ~1 KB tersalin
ke jail + argv benar); exit != 0 -> TtsFailed; file media kosong -> TtsFailed.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from core.config_loader import Settings
from core.edge_tts_client import EdgeTts, TtsFailed, TtsUnavailable


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable via tempfile + os.chmod 0o755."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


def _ok_stub_body(log_path: Path) -> str:
    """Stub sukses: catat argv, tulis header WAV dummy ~1 KB setelah --write-media."""
    return f'''#!/bin/sh
# Stub edge-tts untuk test MAIS.
echo "$@" > "{log_path}"
out=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--write-media" ]; then
    out="$a"
    break
  fi
  prev="$a"
done
if [ -n "$out" ]; then
  {{ printf 'RIFF'; dd if=/dev/zero bs=1 count=1020 2>/dev/null; }} > "$out"
fi
exit 0
'''


async def test_tts_unavailable(settings: Settings) -> None:
    """Binary tidak ada -> available()==False + TtsUnavailable (bukan crash)."""
    tts = EdgeTts(settings, binary="/tidak/ada/edge-tts")
    assert tts.available() is False
    with pytest.raises(TtsUnavailable):
        await tts.synthesize("halo", rel_path="workspace/assets/audio/halo.mp3")


async def test_tts_success_id_voice(settings: Settings, tmp_root: Path, tmp_path: Path) -> None:
    """Sukses: WAV dummy tersalin ke jail, argv sesuai settings (voice id-ID)."""
    log = tmp_path / "argv.log"
    stub = _write_stub(_ok_stub_body(log))
    tts = EdgeTts(settings, binary=str(stub))
    assert tts.available() is True

    out = await tts.synthesize(
        "halo dunia", rel_path="workspace/assets/audio/halo.mp3", lang="id"
    )

    # File tersalin ke jail, header RIFF, ukuran ~1 KB.
    assert out.is_absolute()
    assert str(out).startswith(str(tmp_root))
    assert out.exists() and out.read_bytes()[:4] == b"RIFF"
    assert out.stat().st_size >= 1024
    # File kerja di workspace/temp dibersihkan.
    assert not list((tmp_root / "workspace" / "temp").glob("tts_*"))

    # argv: voice id-ID default + rate/volume dari settings.models.edge_tts.
    argv = log.read_text(encoding="utf-8")
    cfg = settings.models.edge_tts
    assert cfg.voice_id_id in argv
    assert "--rate" in argv and cfg.rate in argv
    assert "--volume" in argv and cfg.volume in argv
    assert "--text" in argv and "halo dunia" in argv
    assert "--write-media" in argv


async def test_tts_voice_en_override(settings: Settings, tmp_path: Path) -> None:
    """lang != "id" -> voice_id default Inggris; override param `voice` menang."""
    log = tmp_path / "argv_en.log"
    stub = _write_stub(_ok_stub_body(log))
    tts = EdgeTts(settings, binary=str(stub))

    await tts.synthesize("hello", rel_path="workspace/assets/audio/hello.mp3", lang="en")
    assert settings.models.edge_tts.voice_id in log.read_text(encoding="utf-8")

    log.write_text("", encoding="utf-8")
    await tts.synthesize(
        "hai", rel_path="workspace/assets/audio/hai.mp3", lang="id", voice="id-ID-GadisNeural"
    )
    assert "id-ID-GadisNeural" in log.read_text(encoding="utf-8")


async def test_tts_exit_nonzero(settings: Settings, tmp_path: Path) -> None:
    """Stub exit 1 -> TtsFailed dengan stderr_tail."""
    stub = _write_stub(
        '#!/bin/sh\necho "stub tts failure: quota habis" >&2\nexit 1\n'
    )
    tts = EdgeTts(settings, binary=str(stub))
    with pytest.raises(TtsFailed) as excinfo:
        await tts.synthesize("halo", rel_path="workspace/assets/audio/gagal.mp3")
    assert "stub tts failure" in excinfo.value.stderr_tail


async def test_tts_empty_media(settings: Settings, tmp_root: Path, tmp_path: Path) -> None:
    """Stub sukses tapi file media 0 byte -> TtsFailed (E-MED-03)."""
    stub = _write_stub(
        '#!/bin/sh\nout=""\nprev=""\nfor a in "$@"; do\n'
        '  if [ "$prev" = "--write-media" ]; then out="$a"; break; fi\n'
        '  prev="$a"\ndone\n'
        'if [ -n "$out" ]; then : > "$out"; fi\nexit 0\n'
    )
    tts = EdgeTts(settings, binary=str(stub))
    with pytest.raises(TtsFailed):
        await tts.synthesize("halo", rel_path="workspace/assets/audio/kosong.mp3")
    # Target tidak boleh tercipta untuk media kosong.
    assert not (tmp_root / "workspace" / "assets" / "audio" / "kosong.mp3").exists()


def test_available_returns_bool(settings: Settings) -> None:
    """Kontrak tipe available() untuk binary default (edge-tts tak terpasang di CI)."""
    assert isinstance(EdgeTts(settings).available(), bool)
