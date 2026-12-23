"""Test unit core/trimesh_validator — GLB valid dibangun via trimesh
(dependensi opsional terpasang di lingkungan uji).

Kasus: GLB box valid -> ok True + stats terisi; byte korup (magic salah /
magic benar tapi isi rusak) -> ok False + reasons non-kosong; magic_ok unit;
quick_ok (magic + batas ukuran).
"""

from __future__ import annotations

from pathlib import Path

import pytest

import core.paths as paths
from core.config_loader import Settings
from core.trimesh_validator import TrimeshValidator


def _make_box_glb() -> Path:
    """Fixture: GLB valid (scene box) diekspor via trimesh ke jail temp."""
    trimesh = pytest.importorskip("trimesh")
    box = trimesh.creation.box(extents=(1.0, 1.0, 1.0))
    scene = trimesh.Scene({"box": box})
    out = paths.resolve_write("workspace/temp/box.glb")
    scene.export(out)
    return out


def test_validate_ok(settings: Settings) -> None:
    """GLB box valid: ok True, stats mesh terisi lengkap."""
    validator = TrimeshValidator(settings)
    glb = _make_box_glb()
    assert validator.magic_ok(glb) is True

    result = validator.validate(glb)
    assert result["ok"] is True
    assert result["reasons"] == []
    stats = result["stats"]
    assert stats["n_meshes"] == 1
    assert stats["vertices"] == 8
    assert stats["faces"] == 12
    assert stats["watertight"] is True
    assert stats["bounds_m"] == [[-0.5, -0.5, -0.5], [0.5, 0.5, 0.5]]
    assert stats["file_mb"] > 0


def test_validate_corrupt_bad_magic(settings: Settings) -> None:
    """Byte korup dengan magic salah -> ok False + alasan magic."""
    bad = paths.resolve_write("workspace/temp/bad_magic.glb")
    paths.atomic_write_bytes(bad, b"INI-BUKAN-GLB" + b"x" * 512)
    validator = TrimeshValidator(settings)
    assert validator.magic_ok(bad) is False
    result = validator.validate(bad)
    assert result["ok"] is False
    assert result["reasons"]
    assert any("magic" in r for r in result["reasons"])


def test_validate_corrupt_magic_ok_load_fails(settings: Settings) -> None:
    """Magic `glTF` benar tapi isi rusak -> gagal load masuk reasons."""
    bad = paths.resolve_write("workspace/temp/bad_load.glb")
    paths.atomic_write_bytes(bad, b"glTF\x02\x00\x00\x00" + b"korup" * 128)
    validator = TrimeshValidator(settings)
    assert validator.magic_ok(bad) is True
    result = validator.validate(bad)
    assert result["ok"] is False
    assert any("gagal load" in r for r in result["reasons"])


def test_validate_missing_file(settings: Settings, tmp_root: Path) -> None:
    """Path tidak ada -> ok False + reasons (bukan exception)."""
    missing = tmp_root / "workspace" / "temp" / "hilang.glb"
    result = TrimeshValidator(settings).validate(missing)
    assert result["ok"] is False
    assert result["reasons"]


def test_magic_ok_missing_file(settings: Settings, tmp_root: Path) -> None:
    """magic_ok pada file hilang -> False (bukan raise)."""
    validator = TrimeshValidator(settings)
    assert validator.magic_ok(tmp_root / "workspace" / "temp" / "tidak_ada.glb") is False


def test_quick_ok(settings: Settings) -> None:
    """quick_ok: magic + ukuran; batas max_mb diberhormati."""
    validator = TrimeshValidator(settings)
    glb = _make_box_glb()
    # Default max_mb = nim.media_response_max_mb (file kecil -> lolos).
    assert validator.quick_ok(glb) is True
    # Batas eksplisit longgar -> lolos.
    assert validator.quick_ok(glb, max_mb=10.0) is True
    # Batas eksplisit di bawah ukuran file -> gagal.
    assert validator.quick_ok(glb, max_mb=1e-6) is False
    # File non-GLB -> gagal tanpa peduli batas.
    bad = paths.resolve_write("workspace/temp/plain.bin")
    paths.atomic_write_bytes(bad, b"data biner biasa")
    assert validator.quick_ok(bad) is False
