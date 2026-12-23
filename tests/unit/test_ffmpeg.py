"""Test unit core/ffmpeg_ctl — pengujian NYATA (ffmpeg 7 terpasang lokal),
input kecil & durasi <= 2 s sesuai catatan lingkungan.

Kasus: normalize_audio (sine lavfi 0.5 s) -> probe + RMS; make_slideshow
(2 PNG 64x64, 1 fps) -> durasi >= video_min_duration_s; encode_video_h264;
probe file rusak -> FFmpegError.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from PIL import Image

import core.paths as paths
from core.config_loader import Settings
from core.ffmpeg_ctl import FFmpegCtl, FFmpegError


async def _run_raw(settings: Settings, argv: list[str]) -> None:
    """Helper test: subprocess ffmpeg mentah untuk membuat fixture input."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", "replace")[-300:]


def _png(path: Path, color: tuple[int, int, int]) -> Path:
    """Fixture: PNG kecil 64x64 via pillow di dalam jail."""
    paths.ensure_parent(path)
    Image.new("RGB", (64, 64), color).save(path)
    return path


async def test_normalize_audio_and_rms(settings: Settings) -> None:
    """sine 0.5 s -> normalize EBU R128 -> wav 48 kHz mono 16-bit, RMS > floor."""
    ctl = FFmpegCtl(settings)
    sine = paths.resolve_write("workspace/temp/sine.wav")
    await _run_raw(
        settings,
        [
            settings.nim.lokal.video_encode, "-nostdin", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=0.5",
            "-c:a", "pcm_s16le", str(sine),
        ],
    )
    assert sine.exists() and sine.stat().st_size > 0

    out = await ctl.normalize_audio(sine, "workspace/assets/audio/normalized.wav")
    assert out.exists() and out.stat().st_size > 0
    assert str(out).endswith("normalized.wav")

    # Durasi terjaga (loudnorm tidak mengubah panjang).
    dur = await ctl.duration_s(out)
    assert 0 < dur < 2.0

    # Spesifikasi output: 48 kHz, mono, 16-bit PCM.
    info = await ctl.probe(out)
    stream = info["streams"][0]
    assert stream["sample_rate"] == "48000"
    assert stream["channels"] == 1
    assert stream["codec_name"] == "pcm_s16le"

    # RMS di atas lantai audio (E-MED-03: silent = gagal).
    rms = await ctl.audio_rms_db(out)
    assert rms > settings.verification.media_validation.audio_rms_floor_db


async def test_make_slideshow(settings: Settings) -> None:
    """2 PNG -> slideshow h264 1 fps 64x64 -> durasi >= video_min_duration_s."""
    ctl = FFmpegCtl(settings)
    img1 = _png(paths.resolve_write("workspace/temp/frame_a.png"), (200, 40, 40))
    img2 = _png(paths.resolve_write("workspace/temp/frame_b.png"), (40, 40, 200))

    out = await ctl.make_slideshow(
        [img1, img2], "workspace/assets/video/slideshow.mp4", fps=1, width=64, height=64
    )
    assert out.exists() and out.stat().st_size > 0

    info = await ctl.probe(out)
    stream = info["streams"][0]
    assert stream["codec_name"] == "h264"
    assert (stream["width"], stream["height"]) == (64, 64)
    dur = float(info["format"]["duration"])
    assert dur >= settings.verification.media_validation.video_min_duration_s
    assert await ctl.duration_s(out) == dur


async def test_encode_video_h264(settings: Settings) -> None:
    """Re-encode slideshow -> h264 lagi, durasi terjaga."""
    ctl = FFmpegCtl(settings)
    src = paths.resolve_write("workspace/temp/src.mp4")
    await _run_raw(
        settings,
        [
            settings.nim.lokal.video_encode, "-nostdin", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=1:size=64x64:rate=10",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(src),
        ],
    )
    out = await ctl.encode_video_h264(src, "workspace/assets/video/reencode.mp4", fps=10)
    assert out.exists()
    dur = await ctl.duration_s(out)
    assert dur >= 0.9  # ~1 s input
    info = await ctl.probe(out)
    assert info["streams"][0]["codec_name"] == "h264"


async def test_probe_corrupt_raises(settings: Settings) -> None:
    """File rusak -> ffprobe exit != 0 -> FFmpegError (bukan crash)."""
    ctl = FFmpegCtl(settings)
    bad = paths.resolve_write("workspace/temp/corrupt.mp4")
    paths.atomic_write_bytes(bad, b"ini sama sekali bukan container media")
    with pytest.raises(FFmpegError):
        await ctl.probe(bad)
    with pytest.raises(FFmpegError):
        await ctl.duration_s(bad)


async def test_output_path_violation(settings: Settings) -> None:
    """rel_out ilegal (secret) -> PathViolation fail-fast sebelum encode jalan."""
    ctl = FFmpegCtl(settings)
    img = _png(paths.resolve_write("workspace/temp/pv.png"), (10, 10, 10))
    with pytest.raises(paths.PathViolation):
        await ctl.make_slideshow([img], "config/keys.env")
    with pytest.raises(paths.PathViolation):
        await ctl.normalize_audio(img, "config/keys.env")
    with pytest.raises(paths.PathViolation):
        await ctl.encode_video_h264(img, "config/keys.env")


async def test_audio_rms_silent_floor(settings: Settings) -> None:
    """Audio digital-silent masih terparse; nilai <= floor -> caller menolak."""
    ctl = FFmpegCtl(settings)
    silent = paths.resolve_write("workspace/temp/silence.wav")
    await _run_raw(
        settings,
        [
            settings.nim.lokal.video_encode, "-nostdin", "-y",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:duration=0.5",
            "-c:a", "pcm_s16le", str(silent),
        ],
    )
    rms = await ctl.audio_rms_db(silent)
    assert rms <= settings.verification.media_validation.audio_rms_floor_db
