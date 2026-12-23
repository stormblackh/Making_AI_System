"""Test unit assets/audio — edge-tts TIDAK terpasang: stub executable menyalin
fixture WAV (dibuat ffmpeg lavfi sekali per test) ke argumen --write-media,
persis pola tests/unit/test_edge_tts.py. FFmpeg dipakai NYATA.

Kasus: sukses (normalize + RMS > floor) -> ArtifactRef WAV; gate RMS gagal
(silent) -> retry voice alternatif -> masih gagal -> AssetError E-MED-03;
TtsUnavailable -> placeholder sine 440 Hz -> validation placeholder True.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path

import pytest

import core.paths as paths
from assets.audio import AudioFactory
from assets.validators import AssetError
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.edge_tts_client import EdgeTts
from core.ffmpeg_ctl import FFmpegCtl
from core.state.events_repo import EventsRepo


async def _make_wav(settings: Settings, out: Path, *, silent: bool = False) -> Path:
    """Fixture WAV nyata via subprocess ffmpeg (sine 0.5 s / silence)."""
    src = "anullsrc=r=48000:cl=mono:duration=0.5" if silent else "sine=frequency=440:duration=0.5"
    proc = await asyncio.create_subprocess_exec(
        settings.nim.lokal.video_encode, "-nostdin", "-y",
        "-f", "lavfi", "-i", src,
        "-c:a", "pcm_s16le", str(out),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", "replace")[-300:]
    return out


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable (tempfile + os.chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


def _copy_stub_body(wav_fixture: Path, log_path: Path) -> str:
    """Stub edge-tts: catat argv (append), salin fixture WAV nyata ke --write-media."""
    return f'''#!/bin/sh
# Stub edge-tts untuk test MAIS.
echo "$@" >> "{log_path}"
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
  cp "{wav_fixture}" "$out"
fi
exit 0
'''


def _payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event (JSON string di kolom payload) urut kronologis."""
    rows = events.recent(kind=kind, limit=20)  # terbaru dulu -> dibalik
    return [json.loads(r["payload"]) for r in rows][::-1]


async def test_tts_success(settings: Settings, events: EventsRepo, tmp_root: Path,
                           tmp_path: Path) -> None:
    """Stub TTS menyalin WAV nyata -> normalize -> RMS > floor -> ArtifactRef."""
    fixture = await _make_wav(settings, tmp_path / "sine.wav")
    log = tmp_path / "argv.log"
    tts = EdgeTts(settings, binary=str(_write_stub(_copy_stub_body(fixture, log))))
    factory = AudioFactory(settings, events, tts=tts, ffmpeg=FFmpegCtl(settings))

    ref = await factory.generate(
        "halo pemain, selamat datang!", rel_path="workspace/assets/audio/npc.wav"
    )

    target = paths.resolve_write("workspace/assets/audio/npc.wav")
    assert target.exists() and target.stat().st_size > 0
    assert ref.kind == ArtifactKind.WAV
    assert ref.path == "workspace/assets/audio/npc.wav"
    assert ref.sha256 == paths.sha256_file(target)
    assert ref.validation["placeholder"] is False
    assert ref.validation["jalur"] == "edge-tts"
    assert ref.validation["rms_db"] > settings.verification.media_validation.audio_rms_floor_db
    # Hasil normalize: WAV 48 kHz mono 16-bit.
    info = await FFmpegCtl(settings).probe(target)
    stream = info["streams"][0]
    assert stream["sample_rate"] == "48000"
    assert stream["channels"] == 1
    assert stream["codec_name"] == "pcm_s16le"
    # Voice default id-ID dipakai; file kerja dibersihkan; tanpa event fallback.
    argv = log.read_text(encoding="utf-8")
    assert settings.models.edge_tts.voice_id_id in argv
    assert not list((tmp_root / "workspace" / "temp").glob("tts_*"))
    assert _payloads(events, "asset_fallback") == []


async def test_gate_retry_alt_voice_then_e_med_03(
    settings: Settings, events: EventsRepo, tmp_root: Path, tmp_path: Path
) -> None:
    """Audio silent -> retry voice alternatif -> masih silent -> E-MED-03."""
    fixture = await _make_wav(settings, tmp_path / "silent.wav", silent=True)
    log = tmp_path / "argv.log"
    tts = EdgeTts(settings, binary=str(_write_stub(_copy_stub_body(fixture, log))))
    factory = AudioFactory(settings, events, tts=tts, ffmpeg=FFmpegCtl(settings))

    with pytest.raises(AssetError) as excinfo:
        await factory.generate("narasi", rel_path="workspace/assets/audio/gagal.wav")
    assert excinfo.value.reason == "E-MED-03"
    assert "audio gagal" in excinfo.value.detail
    # Dua percobaan: voice id-ID lalu alternatif EN (E-MED-03: retry voice baru).
    argv = log.read_text(encoding="utf-8")
    assert settings.models.edge_tts.voice_id_id in argv
    assert settings.models.edge_tts.voice_id in argv
    # Setiap percobaan gagal tercatat sebagai event regen (audit lengkap).
    regen = _payloads(events, "asset_regenerated")
    assert [r["attempt"] for r in regen] == [1, 2]
    assert "silent" in regen[0]["reason"]
    # Media silent tidak tertinggal di jail.
    assert not paths.resolve_write("workspace/assets/audio/gagal.wav").exists()


async def test_tts_failed_retries_then_e_med_03(
    settings: Settings, events: EventsRepo, tmp_path: Path
) -> None:
    """Stub exit != 0 dua kali -> retry voice alternatif -> AssetError E-MED-03."""
    log = tmp_path / "argv.log"
    stub = _write_stub(f'#!/bin/sh\necho "$@" > "{log}"\necho "tts stub error" >&2\nexit 1\n')
    tts = EdgeTts(settings, binary=str(stub))
    factory = AudioFactory(settings, events, tts=tts, ffmpeg=FFmpegCtl(settings))

    with pytest.raises(AssetError) as excinfo:
        await factory.generate("narasi", rel_path="workspace/assets/audio/gagal2.wav")
    assert excinfo.value.reason == "E-MED-03"
    assert "tts" in excinfo.value.detail
    # Dua percobaan (voice alternatif) masing-masing meninggalkan event regen.
    assert [r["attempt"] for r in _payloads(events, "asset_regenerated")] == [1, 2]


async def test_tts_unavailable_placeholder(
    settings: Settings, events: EventsRepo, tmp_root: Path
) -> None:
    """Binary hilang -> fallback local:ffmpeg_normalize: sine -> placeholder True."""
    factory = AudioFactory(
        settings, events, tts=EdgeTts(settings, binary="/tidak/ada/edge-tts"),
        ffmpeg=FFmpegCtl(settings),
    )

    ref = await factory.generate(
        "narasi sistem", rel_path="workspace/assets/audio/system.wav"
    )

    target = paths.resolve_write("workspace/assets/audio/system.wav")
    assert target.exists() and target.stat().st_size > 0
    assert ref.kind == ArtifactKind.WAV
    assert ref.validation["placeholder"] is True
    assert ref.validation["jalur"] == "ffmpeg_normalize"
    assert ref.validation["rms_db"] > settings.verification.media_validation.audio_rms_floor_db
    # Durasi placeholder ~2 s (sine lavfi) dan tetap 48 kHz mono.
    ctl = FFmpegCtl(settings)
    assert await ctl.duration_s(target) >= 1.5
    fallbacks = _payloads(events, "asset_fallback")
    assert len(fallbacks) == 1 and fallbacks[0]["jalur"] == "ffmpeg_normalize"
    # File kerja sine di workspace/temp dibersihkan.
    assert not list((tmp_root / "workspace" / "temp").glob("sine_*"))
