"""Test unit assets/validators — gate media + payload rubrik vision QA.

Kasus: PNG noise lolos kedua gate; PNG putih polos terdeteksi blank; magic
bytes salah; ukuran < min_bytes; file hilang -> alasan (bukan crash);
payload rubrik max_score = jumlah bobot (SSOT settings); atribut AssetError.
"""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
from PIL import Image

import core.paths as paths
from assets.validators import (
    AssetError,
    build_vision_rubric_payload,
    image_nonblank,
    png_jpeg_ok,
)
from core.config_loader import Settings


def _noise_png(size: int = 64) -> bytes:
    """PNG nyata via pillow (noise -> ukuran > png_min_bytes, tidak blank)."""
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 256, (size, size, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def _blank_png(size: int = 64) -> bytes:
    """PNG putih polos — pasti blank menurut stddev piksel."""
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _write(rel: str, data: bytes) -> Path:
    """Tulis bytes ke jail (workspace/assets) lalu kembalikan path absolut."""
    target = paths.resolve_write(rel)
    paths.atomic_write_bytes(target, data)
    return target


def test_png_jpeg_ok_noise(settings: Settings) -> None:
    """PNG noise >= min_bytes -> (True, [])."""
    png = _write("workspace/assets/images/ok.png", _noise_png())
    assert len(png.read_bytes()) >= settings.verification.media_validation.png_min_bytes
    ok, reasons = png_jpeg_ok(png, min_bytes=settings.verification.media_validation.png_min_bytes)
    assert ok is True
    assert reasons == []


def test_png_jpeg_ok_jpeg_magic(settings: Settings) -> None:
    """JPEG (magic \\xff\\xd8\\xff) juga diterima (noise -> lolos min_bytes)."""
    rng = np.random.default_rng(3)
    arr = rng.integers(0, 256, (64, 64, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=90)
    jpg = _write("workspace/assets/images/foto.jpg", buf.getvalue())
    assert len(buf.getvalue()) >= settings.verification.media_validation.png_min_bytes
    ok, reasons = png_jpeg_ok(jpg, min_bytes=settings.verification.media_validation.png_min_bytes)
    assert ok is True


def test_png_jpeg_ok_wrong_magic(settings: Settings) -> None:
    """File teks menyamar gambar -> gagal dengan alasan magic bytes."""
    fake = _write("workspace/assets/images/fake.png", b"ini bukan gambar " * 40)
    ok, reasons = png_jpeg_ok(fake, min_bytes=64)
    assert ok is False
    assert any("magic" in r for r in reasons)


def test_png_jpeg_ok_too_small(settings: Settings) -> None:
    """PNG valid tapi < min_bytes -> gagal dengan alasan ukuran."""
    tiny = _write("workspace/assets/images/tiny.png", _blank_png(4))
    ok, reasons = png_jpeg_ok(tiny, min_bytes=settings.verification.media_validation.png_min_bytes)
    assert ok is False
    assert any("min_bytes" in r for r in reasons)


def test_png_jpeg_ok_missing_file() -> None:
    """File tidak ada -> (False, [alasan]) tanpa exception."""
    ok, reasons = png_jpeg_ok(Path("workspace/assets/images/tidak_ada.png"), min_bytes=1)
    assert ok is False
    assert reasons


def test_image_nonblank_noise_ok() -> None:
    """PNG noise -> stddev tinggi -> (True, [])."""
    img = _write("workspace/assets/images/noise.png", _noise_png())
    ok, reasons = image_nonblank(img)
    assert ok is True
    assert reasons == []


def test_image_nonblank_blank_detected() -> None:
    """PNG putih polos -> stddev ~0 -> (False, ['gambar blank'])."""
    img = _write("workspace/assets/images/putih.png", _blank_png())
    ok, reasons = image_nonblank(img)
    assert ok is False
    assert reasons == ["gambar blank"]


def test_image_nonblank_exception_becomes_reason() -> None:
    """File rusak/hilang -> (False, [str(e)]) — bukan crash."""
    ok, reasons = image_nonblank(Path("workspace/assets/images/hilang.png"))
    assert ok is False
    assert len(reasons) == 1


def test_vision_rubric_payload(settings: Settings) -> None:
    """Payload rubrik: images jadi str, max_score = total bobot SSOT."""
    rubric = settings.verification.asset_3d.vision_rubric
    imgs = [
        paths.resolve_write("workspace/assets/images/r1.png"),
        paths.resolve_write("workspace/assets/images/r2.png"),
    ]
    payload = build_vision_rubric_payload("render prop 4 sudut", imgs, rubric)
    assert payload["prompt"] == "render prop 4 sudut"
    assert payload["images"] == [str(p) for p in imgs]
    assert payload["rubric"] == rubric
    assert payload["max_score"] == sum(rubric.values())
    # Rubrik SSOT (anti-brittle w6): max = jumlah nilai rubric dari config.
    assert payload["max_score"] == sum(rubric.values())


def test_asset_error_attributes() -> None:
    """AssetError menyimpan reason (kode E-XXX) + detail terpisah."""
    err = AssetError("E-MED-01", "2D gagal semua percobaan")
    assert err.reason == "E-MED-01"
    assert err.detail == "2D gagal semua percobaan"
    assert "E-MED-01" in str(err)
    bare = AssetError("E-MED-02")
    assert bare.detail == ""
