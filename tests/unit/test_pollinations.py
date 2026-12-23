"""Test unit core/pollinations_client — 100% offline via httpx.MockTransport.

Kasus: sukses b64_json (PNG nyata via pillow), sukses url (handler GET kedua),
error 500, magic bytes salah, file < png_min_bytes, PathViolation rel_path
ilegal, dan absennya header Authorization saat tidak ada key.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path

import httpx
import numpy as np
import pytest
from PIL import Image

import core.paths as paths
from core.config_loader import Settings
from core.pollinations_client import ImageGenerationError, PollinationsClient


def _png_bytes(size: int = 64) -> bytes:
    """PNG nyata via pillow (noise -> ukuran > png_min_bytes)."""
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 256, (size, size, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def _tiny_png() -> bytes:
    """PNG valid 1x1 — sengaja di bawah png_min_bytes."""
    buf = io.BytesIO()
    Image.new("RGB", (1, 1), (255, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


async def test_generate_image_b64_success(settings: Settings, tmp_root: Path) -> None:
    """Sukses bentuk (a): JSON b64_json -> file PNG tersimpan di jail."""
    png = _png_bytes(64)
    assert len(png) >= settings.verification.media_validation.png_min_bytes
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.content)
        b64 = base64.b64encode(png).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(
        settings, transport=httpx.MockTransport(handler), api_key="test-pollinations-key"
    )
    try:
        out = await client.generate_image(
            "kucing pixel art",
            rel_path="workspace/assets/images/kucing.png",
            params_key="flux_schnell",
            seed=42,
        )
    finally:
        await client.close()

    # Path absolut di dalam jail, isi byte-identik.
    assert out.is_absolute()
    assert str(out).startswith(str(tmp_root))
    assert out.read_bytes() == png

    # Header Authorization hanya bila key ada; nilai key TIDAK masuk log.
    assert captured["auth"] == "Bearer test-pollinations-key"

    # Payload persis dari settings.models.pollinations_params.
    params = settings.models.pollinations_params["flux_schnell"]
    payload = captured["payload"]
    assert payload["model"] == params.model
    assert payload["prompt"] == "kucing pixel art"
    assert payload["steps"] == params.steps
    assert payload["width"] == params.width
    assert payload["height"] == params.height
    assert payload["seed"] == 42


async def test_generate_image_url_success(settings: Settings) -> None:
    """Sukses bentuk (a): JSON url -> GET kedua mengembalikan biner PNG."""
    png = _png_bytes(64)
    got_get: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200, json={"data": [{"url": "https://cdn.example.test/img.png"}]}
            )
        got_get["url"] = str(request.url)
        got_get["auth"] = request.headers.get("authorization")
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        out = await client.generate_image(
            "neraka dungeon",
            rel_path="workspace/assets/images/dungeon.png",
            seed=None,
        )
    finally:
        await client.close()

    assert got_get["url"] == "https://cdn.example.test/img.png"
    # URL CDN beda origin dengan base_url -> key TIDAK dikirim (anti-bocor).
    assert got_get["auth"] is None
    assert out.exists() and out.read_bytes() == png


async def test_generate_image_binary_body_success(settings: Settings) -> None:
    """Sukses bentuk (b): body biner langsung (content-type image/*)."""
    png = _png_bytes(64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=png, headers={"content-type": "image/png"})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        out = await client.generate_image("logo", rel_path="workspace/assets/images/logo.png")
    finally:
        await client.close()
    assert out.read_bytes() == png


async def test_generate_image_http_500(settings: Settings) -> None:
    """Error 5xx dari server -> ImageGenerationError(status=500)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "upstream flux down"})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ImageGenerationError) as excinfo:
            await client.generate_image("x", rel_path="workspace/assets/images/x.png")
    finally:
        await client.close()
    assert excinfo.value.status == 500
    assert "flux down" in excinfo.value.detail


async def test_generate_image_bad_magic(settings: Settings) -> None:
    """Respons sukses tapi konten bukan PNG/JPEG -> ImageGenerationError."""
    fake = b"ini teks yang menyamar sebagai gambar " * 40  # > png_min_bytes

    def handler(request: httpx.Request) -> httpx.Response:
        b64 = base64.b64encode(fake).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ImageGenerationError) as excinfo:
            await client.generate_image("x", rel_path="workspace/assets/images/x.png")
    finally:
        await client.close()
    assert excinfo.value.status == 200
    assert "magic" in excinfo.value.detail


async def test_generate_image_too_small(settings: Settings) -> None:
    """PNG valid tapi < png_min_bytes -> ImageGenerationError."""
    tiny = _tiny_png()
    assert len(tiny) < settings.verification.media_validation.png_min_bytes

    def handler(request: httpx.Request) -> httpx.Response:
        b64 = base64.b64encode(tiny).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ImageGenerationError) as excinfo:
            await client.generate_image("x", rel_path="workspace/assets/images/x.png")
    finally:
        await client.close()
    assert "kecil" in excinfo.value.detail


async def test_generate_image_path_violation(settings: Settings) -> None:
    """rel_path ilegal (secret) -> PathViolation, fail-fast sebelum request."""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, content=_png_bytes(64))

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(paths.PathViolation):
            await client.generate_image("rahasia", rel_path="config/keys.env")
    finally:
        await client.close()
    assert calls == []  # kuota API tidak terpakai untuk target ilegal


async def test_no_auth_header_without_key(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tanpa api_key (env/config kosong) -> tidak ada header Authorization."""
    monkeypatch.delenv(settings.nim.pollinations.auth_env, raising=False)
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        b64 = base64.b64encode(_png_bytes(64)).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    try:
        await client.generate_image("x", rel_path="workspace/assets/images/x.png")
    finally:
        await client.close()
    assert captured["auth"] is None
