"""Test unit assets/art2d — 100% offline via klien palsu + MockTransport.

Kasus: sukses percobaan-1 (PNG noise) -> ArtifactRef PNG sha256 benar;
blank di percobaan-1 lalu noise di percobaan-2 -> regen 1x (event
asset_regenerated + mutasi prompt + seed baru); semua percobaan gagal ->
AssetError E-MED-01; chain flux_schnell -> flux_dev dipakai berurutan
(klien NYATA PollinationsClient + httpx.MockTransport).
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
from assets.art2d import Art2D, chain_params_keys
from assets.validators import AssetError
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.pollinations_client import ImageGenerationError, PollinationsClient
from core.state.events_repo import EventsRepo


def _noise_png(size: int = 64) -> bytes:
    """PNG noise via pillow — lolos gate ukuran maupun non-blank."""
    rng = np.random.default_rng(42)
    arr = rng.integers(0, 256, (size, size, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def _blank_png(size: int = 128) -> bytes:
    """PNG \"blank\" yang lolos gate ukuran: noise variansi sangat rendah.

    Piksel ~ N(128, 1.2) -> stddev < 3.0 (blank) tapi tetap tak terkompres
    sehingga ukurannya jauh di atas png_min_bytes.
    """
    rng = np.random.default_rng(7)
    arr = np.clip(rng.normal(128, 1.2, (size, size)), 0, 255).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


class _ScriptedClient:
    """Klien pollinations palsu: melayani antrean respons (bytes/exception)."""

    def __init__(self, responses: list[bytes | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, object]] = []

    async def generate_image(
        self,
        prompt: str,
        *,
        rel_path: str,
        params_key: str = "flux_schnell",
        seed: int | None = None,
    ) -> Path:
        self.calls.append(
            {"prompt": prompt, "params_key": params_key, "seed": seed, "rel_path": rel_path}
        )
        if not self._responses:
            raise ImageGenerationError(0, "antrean respons habis")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        target = paths.resolve_write(rel_path)
        paths.atomic_write_bytes(target, item)
        return target


def _regen_events(events: EventsRepo) -> list[dict]:
    """Baris event asset_regenerated + payload JSON-nya."""
    rows = events.recent(kind="asset_regenerated", limit=20)
    return [json.loads(r["payload"]) for r in rows]


def test_chain_params_keys_mapping(settings: Settings) -> None:
    """Slug pollinations:<model> terpetakan ke kunci pollinations_params."""
    keys = chain_params_keys(settings)
    assert keys == ["flux_schnell", "flux_dev"]
    # Kunci hasil pemetaan harus ada di params (siap dipakai klien nyata).
    for key in keys:
        assert key in settings.models.pollinations_params


async def test_success_first_attempt(settings: Settings, events: EventsRepo) -> None:
    """Sukses percobaan-1: ArtifactRef PNG, sha256/ukuran benar, tanpa regen."""
    noise = _noise_png(64)
    client = _ScriptedClient([noise])
    art = Art2D(settings, events, client=client)  # type: ignore[arg-type]

    ref = await art.generate(
        "kucing pixel art", rel_path="workspace/assets/images/kucing.png", seed=7
    )

    target = paths.resolve_write("workspace/assets/images/kucing.png")
    assert target.read_bytes() == noise
    assert ref.kind == ArtifactKind.PNG
    assert ref.path == "workspace/assets/images/kucing.png"
    assert ref.sha256 == paths.sha256_file(target)
    assert ref.bytes_size == len(noise)
    assert ref.validation == {"min_bytes_ok": True, "nonblank": True, "params_key": "flux_schnell"}
    # Satu panggilan saja; event regen tidak ada.
    assert len(client.calls) == 1
    assert client.calls[0]["seed"] == 7
    assert _regen_events(events) == []


async def test_regen_once_on_blank_then_success(
    settings: Settings, events: EventsRepo
) -> None:
    """Percobaan-1 blank -> regen 1x (event + mutasi prompt + seed baru), lalu sukses."""
    client = _ScriptedClient([_blank_png(), _noise_png(64)])
    art = Art2D(settings, events, client=client)  # type: ignore[arg-type]

    ref = await art.generate("peta hutan", rel_path="workspace/assets/images/hutan.png")

    assert ref.kind == ArtifactKind.PNG
    assert ref.validation["nonblank"] is True
    # Kedua percobaan tetap di model pertama chain (validasi gagal -> ulang
    # percobaan, bukan lanjut model).
    assert [c["params_key"] for c in client.calls] == ["flux_schnell", "flux_schnell"]
    regen = _regen_events(events)
    assert len(regen) == 1
    assert regen[0]["attempt"] == 1
    assert "blank" in regen[0]["reason"]
    assert regen[0]["rel_path"] == "workspace/assets/images/hutan.png"
    # Mutasi prompt + seed baru (seed None -> 0 + attempt 2 = 2).
    assert client.calls[0]["prompt"] == "peta hutan"
    assert "highly detailed" in str(client.calls[1]["prompt"])
    assert client.calls[1]["seed"] == 2


async def test_all_attempts_validation_fail(settings: Settings, events: EventsRepo) -> None:
    """Selalu blank -> habis regen_max percobaan -> AssetError E-MED-01."""
    regen_max = settings.verification.asset_3d.regen_max
    client = _ScriptedClient([_blank_png()] * 12)
    art = Art2D(settings, events, client=client)  # type: ignore[arg-type]

    with pytest.raises(AssetError) as excinfo:
        await art.generate("logo studio", rel_path="workspace/assets/images/logo.png")
    assert excinfo.value.reason == "E-MED-01"
    assert "2D gagal semua percobaan" in excinfo.value.detail
    # Validasi gagal -> break ke percobaan berikutnya: 1 model per percobaan.
    assert len(client.calls) == regen_max
    assert len(_regen_events(events)) == regen_max


async def test_all_models_error_every_attempt(settings: Settings, events: EventsRepo) -> None:
    """Semua model error setiap percobaan -> AssetError E-MED-01."""
    regen_max = settings.verification.asset_3d.regen_max
    client = _ScriptedClient([ImageGenerationError(500, "upstream down")] * 12)
    art = Art2D(settings, events, client=client)  # type: ignore[arg-type]

    with pytest.raises(AssetError) as excinfo:
        await art.generate("skrip gagal", rel_path="workspace/assets/images/err.png")
    assert excinfo.value.reason == "E-MED-01"
    # Error model -> lanjut model berikutnya: 2 model per percobaan.
    assert len(client.calls) == regen_max * 2
    assert [c["params_key"] for c in client.calls[:2]] == ["flux_schnell", "flux_dev"]


async def test_chain_fallback_order_real_client(
    settings: Settings, events: EventsRepo, tmp_root: Path
) -> None:
    """Klien nyata + MockTransport: flux_schnell 500 -> flux_dev sukses, berurutan."""
    noise = _noise_png(64)
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        models.append(payload["model"])
        if len(models) == 1:
            return httpx.Response(500, json={"error": "flux schnell down"})
        b64 = base64.b64encode(noise).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(settings, transport=httpx.MockTransport(handler))
    art = Art2D(settings, events, client=client)
    try:
        ref = await art.generate("pemandangan", rel_path="workspace/assets/images/chain.png")
    finally:
        await client.close()

    assert ref.kind == ArtifactKind.PNG
    # Chain dipakai berurutan: primary flux_schnell gagal -> fallback flux_dev.
    assert models == [
        settings.models.pollinations_params["flux_schnell"].model,
        settings.models.pollinations_params["flux_dev"].model,
    ]
    assert ref.validation["params_key"] == "flux_dev"
    assert paths.resolve_write("workspace/assets/images/chain.png").read_bytes() == noise
    # Sukses dalam percobaan-1 -> tidak ada event regen/fallback.
    assert _regen_events(events) == []
