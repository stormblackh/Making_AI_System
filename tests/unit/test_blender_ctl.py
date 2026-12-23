"""Test unit core/blender_ctl — blender TIDAK terpasang:
- deteksi binary hilang (available() + run_script raise BlenderUnavailable);
- builder skrip murni (substring kunci, angka default dari SSOT config,
  PathViolation fail-fast, tanpa `--factory-startup` di isi skrip);
- parse_markers (2 marker valid + abaikan baris lain);
- jalur subprocess penuh diuji lewat stub executable pengganti blender.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

import core.paths as paths
from core.blender_ctl import BlenderCtl, BlenderRunError, BlenderUnavailable
from core.config_loader import Settings


def _write_stub(body: str) -> Path:
    """Stub executable pengganti blender (tempfile + os.chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


async def test_run_script_binary_missing(settings: Settings) -> None:
    """Binary blender hilang -> available()==False + BlenderUnavailable."""
    ctl = BlenderCtl(settings, binary="/tidak/ada/blender")
    assert ctl.available() is False
    with pytest.raises(BlenderUnavailable):
        await ctl.run_script(Path("skrip_apapun.py"))


def test_available_default_binary_returns_bool(settings: Settings) -> None:
    """Kontrak tipe available() untuk binary default dari konfigurasi."""
    assert isinstance(BlenderCtl(settings).available(), bool)


async def test_run_script_stub_success(settings: Settings) -> None:
    """Jalur subprocess penuh via stub: stdout dikembalikan + marker terparse."""
    stub = _write_stub(
        '#!/bin/sh\necho "Blender 0.0.0-stub (hash mais)"\n'
        "echo 'MAIS_JSON: {\"ok\": true, \"frames\": 3, \"out_dir\": \"/x/frames\"}'\n"
        "exit 0\n"
    )
    ctl = BlenderCtl(settings, binary=str(stub))
    assert ctl.available() is True
    stdout = await ctl.run_script(Path("render.py"))
    assert "Blender 0.0.0-stub" in stdout
    markers = ctl.parse_markers(stdout)
    assert len(markers) == 1
    assert markers[0] == {"ok": True, "frames": 3, "out_dir": "/x/frames"}


async def test_run_script_stub_failure(settings: Settings) -> None:
    """Stub exit 2 -> BlenderRunError(stderr_tail)."""
    stub = _write_stub('#!/bin/sh\necho "render gagal total: no GPU" >&2\nexit 2\n')
    ctl = BlenderCtl(settings, binary=str(stub))
    with pytest.raises(BlenderRunError) as excinfo:
        await ctl.run_script(Path("render.py"))
    assert "render gagal total" in excinfo.value.stderr_tail


def test_build_glb_export_script(settings: Settings, tmp_root: Path) -> None:
    """Builder export GLB: substring kunci + path absolut jail tertanam."""
    ctl = BlenderCtl(settings)
    script = ctl.build_glb_export_script(target_rel="workspace/assets/models/prop.glb")
    assert "bpy.ops.export_scene.gltf" in script
    assert "subsurf" in script
    assert "MAIS_JSON:" in script
    # `--factory-startup` adalah arg CLI, TIDAK boleh ada di isi skrip.
    assert "--factory-startup" not in script
    assert str(paths.resolve_write("workspace/assets/models/prop.glb")) in script


def test_build_glb_export_script_rejects_unknown_primitive(settings: Settings) -> None:
    ctl = BlenderCtl(settings)
    with pytest.raises(ValueError, match="primitive"):
        ctl.build_glb_export_script(
            target_rel="workspace/assets/models/x.glb", primitive="torus"
        )


def test_build_glb_export_script_path_violation(settings: Settings) -> None:
    """target_rel ilegal -> PathViolation saat build (sebelum spawn subprocess)."""
    ctl = BlenderCtl(settings)
    with pytest.raises(paths.PathViolation):
        ctl.build_glb_export_script(target_rel="config/keys.env")


def test_build_render_script(settings: Settings) -> None:
    """Builder render: import glb + render per sudut + angka dari SSOT config."""
    ctl = BlenderCtl(settings)
    script = ctl.build_render_script(
        model_rel="workspace/assets/models/prop.glb",
        out_dir_rel="workspace/assets/images/renders",
    )
    assert "bpy.ops.import_scene.gltf" in script
    assert "write_still" in script
    assert "MAIS_JSON:" in script
    assert "--factory-startup" not in script
    # Angka default dari config (models.blender + verification.asset_3d.render).
    assert f"ANGLES = {list(settings.models.blender.render_angles)}" in script
    assert f"ELEVATION = {settings.models.blender.render_elevation}" in script
    assert f"PX = {settings.verification.asset_3d.render.px}" in script
    assert f"SAMPLES = {settings.verification.asset_3d.render.samples}" in script


def test_build_video_script(settings: Settings) -> None:
    """Builder video orbit: PNG sequence + default dari models.blender."""
    ctl = BlenderCtl(settings)
    script = ctl.build_video_script(
        model_rel="workspace/assets/models/prop.glb",
        out_dir_rel="workspace/assets/video/frames",
    )
    assert "frame_" in script
    assert "MAIS_JSON:" in script
    assert "bpy.ops.import_scene.gltf" in script
    assert f"FRAMES = {settings.models.blender.video_fps}" in script
    assert f"WIDTH = {settings.models.blender.video_resolution[0]}" in script
    assert f"HEIGHT = {settings.models.blender.video_resolution[1]}" in script


def test_build_video_script_rejects_zero_frames(settings: Settings) -> None:
    ctl = BlenderCtl(settings)
    with pytest.raises(ValueError, match="frames"):
        ctl.build_video_script(
            model_rel="workspace/assets/models/prop.glb",
            out_dir_rel="workspace/assets/video/frames",
            frames=0,
        )


def test_parse_markers(settings: Settings) -> None:
    """2 marker valid terparse; baris noise + marker rusak diabaikan."""
    ctl = BlenderCtl(settings)
    stdout = (
        "Blender 4.2.0 (hash abcdef)\n"
        "Read prefs: /home/u/.config/blender/4.2/config/userpref.blend\n"
        'MAIS_JSON: {"ok": true, "path": "/x/prop.glb"}\n'
        "Fra:1 Mem:60M (Peak 65M) | Scene, Part 1-16 | Rendering Stept 1/8\n"
        'MAIS_JSON: {"ok": true, "angle": 45, "path": "/x/render_045.png"}\n'
        "MAIS_JSON: ini bukan json\n"
        "Saved: '/x/render_045.png'\n"
        "Time: 00:01.23 (Saving: 00:00.01)\n"
    )
    markers = ctl.parse_markers(stdout)
    assert len(markers) == 2
    assert markers[0] == {"ok": True, "path": "/x/prop.glb"}
    assert markers[1] == {"ok": True, "angle": 45, "path": "/x/render_045.png"}


def test_parse_markers_empty(settings: Settings) -> None:
    """stdout tanpa marker -> list kosong."""
    assert BlenderCtl(settings).parse_markers("hanya log biasa\nFra:1\n") == []
