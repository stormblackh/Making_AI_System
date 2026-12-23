"""Test unit assets/video — ffmpeg NYATA; blender via stub executable.

Kasus: fallback slideshow 2 PNG -> mp4 (durasi >= minimum, ArtifactRef MP4);
gate durasi gagal (duration_s dipalsukan 0.5) -> AssetError E-MED-02; tanpa
images & tanpa blender -> AssetError; jalur camera-rig penuh via stub
blender (frame PNG -> encode image2 h264 1920x1080); stub blender gagal ->
fallback slideshow.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest
from PIL import Image

import core.paths as paths
from assets.validators import AssetError
from assets.video import VideoFactory
from core.blender_ctl import BlenderCtl
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.ffmpeg_ctl import FFmpegCtl
from core.state.events_repo import EventsRepo


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable (tempfile + os.chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


def _png(rel: str, color: tuple[int, int, int]) -> Path:
    """PNG kecil 64x64 via pillow di dalam jail."""
    target = paths.resolve_write(rel)
    paths.ensure_parent(target)
    Image.new("RGB", (64, 64), color).save(target)
    return target


def _frames_stub_body(frame_src: Path, n: int) -> str:
    """Stub blender video: tulis N salinan fixture sebagai frame_%04d.png."""
    return rf'''#!/bin/sh
# Stub blender untuk test MAIS: baca OUT_DIR skrip bpy, tulis N frame PNG.
script=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--python" ]; then script="$a"; break; fi
  prev="$a"
done
outdir=$(sed -n 's/^OUT_DIR = r"\(.*\)"/\1/p' "$script")
mkdir -p "$outdir"
i=1
while [ "$i" -le {n} ]; do
  f=$(printf "%s/frame_%04d.png" "$outdir" "$i")
  cp "{frame_src}" "$f"
  i=$((i + 1))
done
echo 'MAIS_JSON: {{"ok": true, "frames": {n}}}'
exit 0
'''


def _payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event (JSON string di kolom payload) urut kronologis."""
    rows = events.recent(kind=kind, limit=20)  # terbaru dulu -> dibalik
    return [json.loads(r["payload"]) for r in rows][::-1]


async def test_slideshow_fallback(settings: Settings, events: EventsRepo) -> None:
    """2 PNG -> slideshow ffmpeg -> mp4 durasi >= minimum + event fallback."""
    img1 = _png("workspace/temp/va.png", (200, 40, 40))
    img2 = _png("workspace/temp/vb.png", (40, 40, 200))
    factory = VideoFactory(settings, events)  # blender tidak tersedia di CI

    ref = await factory.generate(
        "kenburns intro", rel_path="workspace/assets/video/intro.mp4", images=[img1, img2]
    )

    target = paths.resolve_write("workspace/assets/video/intro.mp4")
    assert target.exists() and target.stat().st_size > 0
    assert ref.kind == ArtifactKind.MP4
    assert ref.path == "workspace/assets/video/intro.mp4"
    assert ref.sha256 == paths.sha256_file(target)
    min_s = settings.verification.media_validation.video_min_duration_s
    assert ref.validation["duration_s"] >= min_s
    assert ref.validation["fps"] == settings.models.blender.video_fps
    assert ref.validation["jalur"] == "ffmpeg_slideshow"
    fallbacks = _payloads(events, "asset_fallback")
    assert len(fallbacks) == 1 and fallbacks[0]["jalur"] == "ffmpeg_slideshow"


async def test_duration_gate_e_med_02(
    settings: Settings, events: EventsRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """duration_s dipalsukan 0.5s (< minimum) -> AssetError E-MED-02."""
    img = _png("workspace/temp/vgate.png", (10, 10, 10))
    ctl = FFmpegCtl(settings)

    async def fake_duration(path: Path) -> float:
        return 0.5

    monkeypatch.setattr(ctl, "duration_s", fake_duration)
    factory = VideoFactory(settings, events, ffmpeg=ctl)

    with pytest.raises(AssetError) as excinfo:
        await factory.generate(
            "klip pendek", rel_path="workspace/assets/video/short.mp4", images=[img]
        )
    assert excinfo.value.reason == "E-MED-02"


async def test_no_images_no_blender_raises(settings: Settings, events: EventsRepo) -> None:
    """Tanpa model_rel/images dan blender tak ada -> AssetError E-MED-02."""
    factory = VideoFactory(settings, events)
    with pytest.raises(AssetError) as excinfo:
        await factory.generate("tanpa sumber", rel_path="workspace/assets/video/x.mp4")
    assert excinfo.value.reason == "E-MED-02"


async def test_blender_rig_stub_success(
    settings: Settings, events: EventsRepo, tmp_root: Path, tmp_path: Path
) -> None:
    """Jalur camera-rig via stub: frame PNG -> mp4 h264 resolusi video_resolution."""
    fps = settings.models.blender.video_fps
    frame_src = tmp_path / "frame_src.png"
    Image.new("RGB", (64, 64), (10, 200, 30)).save(frame_src)
    # Stub menulis fps+6 frame -> durasi (fps+6)/fps > 1 s di atas gate minimum.
    stub = _write_stub(_frames_stub_body(frame_src, fps + 6))
    model_rel = "workspace/assets/models/rig_model.glb"
    paths.atomic_write_bytes(paths.resolve_write(model_rel), b"glTF-dummy-fixture")
    factory = VideoFactory(settings, events, blender=BlenderCtl(settings, binary=str(stub)))

    ref = await factory.generate(
        "orbit kamera 360", rel_path="workspace/assets/video/orbit.mp4", model_rel=model_rel
    )

    target = paths.resolve_write("workspace/assets/video/orbit.mp4")
    assert target.exists() and target.stat().st_size > 0
    assert ref.kind == ArtifactKind.MP4
    assert ref.validation["jalur"] == "blender_camera_rig_ffmpeg"
    min_s = settings.verification.media_validation.video_min_duration_s
    assert ref.validation["duration_s"] >= min_s
    info = await FFmpegCtl(settings).probe(target)
    stream = info["streams"][0]
    assert stream["codec_name"] == "h264"
    assert (stream["width"], stream["height"]) == settings.models.blender.video_resolution
    # Jalur 1 sukses: tanpa event fallback; frame & skrip kerja dibersihkan.
    assert _payloads(events, "asset_fallback") == []
    assert not list((tmp_root / "workspace" / "temp").glob("frames_*"))
    assert not list((tmp_root / "workspace" / "temp").glob("rig_*"))


async def test_blender_rig_fail_falls_back(
    settings: Settings, events: EventsRepo
) -> None:
    """Stub blender exit != 0 -> fallback slideshow dari images."""
    stub = _write_stub('#!/bin/sh\necho "render gagal: cycles crash" >&2\nexit 4\n')
    model_rel = "workspace/assets/models/rig_model.glb"
    paths.atomic_write_bytes(paths.resolve_write(model_rel), b"glTF-dummy-fixture")
    img1 = _png("workspace/temp/vfail1.png", (90, 30, 120))
    img2 = _png("workspace/temp/vfail2.png", (30, 120, 90))
    factory = VideoFactory(settings, events, blender=BlenderCtl(settings, binary=str(stub)))

    ref = await factory.generate(
        "intro gagal render",
        rel_path="workspace/assets/video/rescue.mp4",
        images=[img1, img2],
        model_rel=model_rel,
    )

    assert ref.kind == ArtifactKind.MP4
    assert ref.validation["jalur"] == "ffmpeg_slideshow"
    fallbacks = _payloads(events, "asset_fallback")
    assert len(fallbacks) == 1
    assert "blender" in fallbacks[0]["reason"]
