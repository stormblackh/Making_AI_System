"""pollinations_client — klien 2D image FLUX via Pollinations.ai (Endpoint B).

Alur (ARCHITECTURE §6.6):
  payload dari settings.models.pollinations_params -> POST /images/generations
  -> respons JSON (b64_json / url) ATAU body biner image/* -> validasi magic
  bytes PNG/JPEG + ukuran (media_validation) -> tulis atomik ke jail
  via core.paths -> return Path absolut.

Kegagalan dibungkus ImageGenerationError(status, detail); status 0 berarti
kegagalan non-HTTP (jaringan / timeout / konten invalid setelah respons OK).
Path ilegal tetap meneruskan PathViolation agar caller me-log event
`path_violation` (severity security) — diuji fail-fast SEBELUM memakai kuota API.

KEAMANAN: nilai API key TIDAK PERNAH dicatat — hanya dilekat di header; saat
mengunduh URL hasil, header Authorization hanya dikirim bila same-origin
dengan base_url agar key tidak bocor ke CDN pihak ketiga.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

import core.paths as paths
from core.config_loader import Settings

logger = logging.getLogger(__name__)

# Konstanta teknis murni (bukan tuning — CONVENTIONS §1): magic bytes gambar.
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
_BODY_TAIL = 300  # panjang ekor body respons untuk pesan error

SleepFn = Callable[[float], Awaitable[None]]


class ImageGenerationError(Exception):
    """Kegagalan generasi gambar (HTTP non-2xx, jaringan, timeout, konten invalid)."""

    def __init__(self, status: int, detail: str) -> None:
        self.status = status
        self.detail = detail
        super().__init__(f"image generation gagal (status={status}): {detail}")


class PollinationsClient:
    """Klien async Pollinations.ai untuk generasi gambar 2D (FLUX)."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        api_key: str | None = None,
        sleep_fn: SleepFn | None = None,
    ) -> None:
        self._settings = settings
        self._api_key = api_key
        # Disiapkan untuk backoff/retry antar-attempt (belum dipakai alur utama).
        self._sleep_fn = sleep_fn
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(float(settings.nim.timeouts.pollinations_image_s)),
        )

    async def generate_image(
        self,
        prompt: str,
        *,
        rel_path: str,
        params_key: str = "flux_schnell",
        seed: int | None = None,
    ) -> Path:
        """Generate satu gambar dan simpan atomik ke `rel_path` (jail).

        Raise: PathViolation (target ilegal), ImageGenerationError (semua
        kegagalan lain). Return: Path absolut hasil tulis.
        """
        # Fail-fast: target wajib sah di jail sebelum menghabiskan kuota API.
        target = paths.resolve_write(rel_path)
        params = self._settings.models.pollinations_params[params_key]
        payload: dict[str, Any] = {
            "model": params.model,
            "prompt": prompt,
            "steps": params.steps,
            "width": params.width,
            "height": params.height,
        }
        if seed is not None:
            payload["seed"] = seed
        url = (
            f"{self._settings.nim.pollinations.base_url}"
            f"{self._settings.nim.pollinations.image_endpoint}"
        )
        logger.info(
            "pollinations: generate params_key=%s model=%s %dx%d steps=%d prompt_len=%d",
            params_key,
            params.model,
            params.width,
            params.height,
            params.steps,
            len(prompt),
        )
        hard_s = float(self._settings.nim.timeouts.pollinations_image_s)
        try:
            # Hard cap total (POST + kemungkinan GET unduhan), E-MED-01.
            data, status = await asyncio.wait_for(self._fetch_image(url, payload), timeout=hard_s)
        except TimeoutError as e:
            raise ImageGenerationError(0, f"timeout {hard_s:g}s (E-MED-01)") from e
        except httpx.TransportError as e:
            raise ImageGenerationError(0, f"jaringan: {type(e).__name__}") from e
        self._validate_image(data, status)
        paths.atomic_write_bytes(target, data)
        logger.info("pollinations: gambar tersimpan %s (%d B)", target.name, len(data))
        return target

    async def close(self) -> None:
        """Tutup klien httpx internal."""
        await self._client.aclose()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _fetch_image(self, url: str, payload: dict[str, Any]) -> tuple[bytes, int]:
        """POST generasi; terima JSON (b64/url) atau biner; return (bytes, status)."""
        headers: dict[str, str] = {}
        key = self._api_key or self._settings.pollinations_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        resp = await self._client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            raise ImageGenerationError(resp.status_code, _body_tail(resp))
        ctype = resp.headers.get("content-type", "")
        if ctype.startswith("image/"):
            # Bentuk (b): body biner langsung.
            return resp.content, resp.status_code
        return await self._from_json(resp, headers)

    async def _from_json(
        self, resp: httpx.Response, headers: dict[str, str]
    ) -> tuple[bytes, int]:
        """Bentuk (a): JSON {"data":[{"b64_json"| "url"}]}."""
        try:
            body = resp.json()
        except ValueError as e:
            raise ImageGenerationError(
                resp.status_code, "respons bukan JSON maupun biner image/*"
            ) from e
        items = body.get("data") if isinstance(body, dict) else None
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            raise ImageGenerationError(resp.status_code, "respons JSON tanpa data[0]")
        item = items[0]
        if isinstance(item.get("b64_json"), str):
            try:
                return base64.b64decode(item["b64_json"]), resp.status_code
            except (binascii.Error, ValueError) as e:
                raise ImageGenerationError(resp.status_code, "b64_json tidak valid") from e
        url = item.get("url")
        if isinstance(url, str) and url:
            # Authorization hanya same-origin (anti bocor key ke CDN luar).
            get_headers = headers if self._same_origin(url) else {}
            r2 = await self._client.get(url, headers=get_headers)
            if r2.status_code >= 400:
                raise ImageGenerationError(r2.status_code, _body_tail(r2))
            return r2.content, r2.status_code
        raise ImageGenerationError(resp.status_code, "data[0] tanpa b64_json/url")

    def _same_origin(self, url: str) -> bool:
        """True bila url ber-origin sama dengan base_url pollinations."""
        base = urlparse(self._settings.nim.pollinations.base_url)
        target = urlparse(url)
        return (base.scheme, base.netloc) == (target.scheme, target.netloc)

    def _validate_image(self, data: bytes, status: int) -> None:
        """Gate konten: magic bytes PNG/JPEG + min/max ukuran dari settings."""
        if not (data.startswith(_PNG_MAGIC) or data.startswith(_JPEG_MAGIC)):
            raise ImageGenerationError(
                status, f"magic bytes bukan PNG/JPEG (awal: {data[:8].hex()})"
            )
        min_b = self._settings.verification.media_validation.png_min_bytes
        if len(data) < min_b:
            raise ImageGenerationError(
                status, f"gambar terlalu kecil: {len(data)} B < png_min_bytes={min_b}"
            )
        max_mb = self._settings.nim.media_response_max_mb
        if len(data) > max_mb << 20:
            raise ImageGenerationError(
                status, f"gambar {len(data)} B melebihi media_response_max_mb={max_mb}"
            )


def _body_tail(resp: httpx.Response) -> str:
    """Ekor body respons untuk detail error (tanpa header, tanpa nilai key)."""
    return resp.content[-_BODY_TAIL:].decode("utf-8", "replace").strip()
