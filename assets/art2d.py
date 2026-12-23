"""art2d — pabrik aset 2D: chain Pollinations FLUX + regen dengan mutasi prompt.

Alur (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-01/03):
  chain dari `settings.models.asset_2d` (slug "pollinations:<model>" di-strip
  prefix-nya lalu dipetakan ke kunci `pollinations_params`) -> per percobaan,
  coba tiap model BERURUTAN (fallback model); unduhan sukses divalidasi
  (`png_jpeg_ok` + `image_nonblank`). Validasi gagal -> event
  `asset_regenerated` (warn) + mutasi prompt (rotasi istilah gaya) + seed
  baru (seed+attempt), ulang maks `settings.verification.asset_3d.regen_max`.
  Seluruh percobaan habis -> AssetError("E-MED-01").

Klien dapat di-inject (param `client`) supaya test 100% offline.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import core.paths as paths
from assets.validators import AssetError, image_nonblank, png_jpeg_ok
from core.config_loader import Settings
from core.contracts import ArtifactKind, ArtifactRef
from core.pollinations_client import ImageGenerationError, PollinationsClient
from core.state.events_repo import EventsRepo

logger = logging.getLogger(__name__)

# Prefix slug model pollinations di chain settings.models.asset_2d.
_POLLINATIONS_PREFIX = "pollinations:"
# Mutasi prompt per percobaan ulang (E-MED-03): rotasi istilah gaya —
# string teknis mutasi, bukan parameter tuning.
_PROMPT_MUTATIONS = (
    ", highly detailed, clean edges, centered composition",
    ", dramatic lighting, sharp focus, balanced composition",
    ", vivid colors, crisp outlines, dynamic framing",
)


def chain_params_keys(settings: Settings) -> list[str]:
    """Ubah chain `settings.models.asset_2d` menjadi daftar params_key.

    Slug "pollinations:<nama>" di-strip prefix-nya. Bila hasil strip bukan
    kunci langsung `pollinations_params`, dipetakan balik lewat kolom
    `model` params (chain memakai nama model penuh, params memakai nama
    pendek mis. "flux_schnell"). Entry non-pollinations (runner lain)
    diabaikan untuk pabrik 2D.
    """
    params = settings.models.pollinations_params
    by_model = {p.model: key for key, p in params.items()}
    keys: list[str] = []
    for slug in settings.models.asset_2d:
        if not slug.startswith(_POLLINATIONS_PREFIX):
            continue
        name = slug[len(_POLLINATIONS_PREFIX):]
        keys.append(by_model.get(name, name))
    return keys


class Art2D:
    """Pabrik gambar 2D: chain model + validasi konten + regen bermutasi."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        client: PollinationsClient | None = None,
    ) -> None:
        self._settings = settings
        self._events = events
        self._client = client if client is not None else PollinationsClient(settings)

    async def generate(
        self, prompt: str, *, rel_path: str, seed: int | None = None
    ) -> ArtifactRef:
        """Generate satu gambar 2D ke `rel_path` (jail); return ArtifactRef.

        Raise AssetError("E-MED-01") bila seluruh percobaan (maks
        `regen_max`) gagal — baik error generasi model maupun validasi.
        """
        keys = chain_params_keys(self._settings)
        if not keys:
            raise AssetError("E-MED-01", "chain asset_2d tanpa model pollinations")
        regen_max = self._settings.verification.asset_3d.regen_max
        min_bytes = self._settings.verification.media_validation.png_min_bytes
        reason = "belum ada percobaan"
        for attempt in range(1, regen_max + 1):
            cur_prompt, cur_seed = self._attempt_params(prompt, seed, attempt)
            for params_key in keys:
                try:
                    out_path = await self._client.generate_image(
                        cur_prompt, rel_path=rel_path, params_key=params_key, seed=cur_seed
                    )
                except ImageGenerationError as e:
                    # Model ini gagal -> coba model berikutnya dalam chain.
                    reason = f"model {params_key}: {e.detail}"
                    continue
                ok, reasons = await self._validate(out_path, min_bytes=min_bytes)
                if ok:
                    return await self._build_ref(rel_path, params_key)
                # Konten buruk (blank/terlalu kecil): ulang percobaan dengan
                # prompt mutasi + seed baru, jangan lanjut ke model berikutnya.
                reason = "; ".join(reasons)
                break
            await self._events.alog(
                "asset_regenerated",
                "warn",
                {"rel_path": rel_path, "attempt": attempt, "reason": reason},
            )
        raise AssetError(
            "E-MED-01", f"2D gagal semua percobaan ({regen_max}); terakhir: {reason}"
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _attempt_params(
        self, prompt: str, seed: int | None, attempt: int
    ) -> tuple[str, int | None]:
        """Prompt & seed untuk percobaan ke-`attempt`.

        Percobaan pertama memakai parameter apa adanya; percobaan
        berikutnya menambah mutasi gaya (rotasi) dan seed baru = seed+attempt.
        """
        if attempt <= 1:
            return prompt, seed
        # Percobaan ke-2 memakai mutasi pertama (contoh spesifikasi), lalu rotasi.
        mutated = prompt + _PROMPT_MUTATIONS[(attempt - 2) % len(_PROMPT_MUTATIONS)]
        return mutated, (seed or 0) + attempt

    async def _validate(self, path: Path, *, min_bytes: int) -> tuple[bool, list[str]]:
        """Gate konten gambar: magic+ukuran dulu, lalu deteksi blank."""
        ok, reasons = await asyncio.to_thread(png_jpeg_ok, path, min_bytes=min_bytes)
        if not ok:
            return False, reasons
        return await asyncio.to_thread(image_nonblank, path)

    async def _build_ref(self, rel_path: str, params_key: str) -> ArtifactRef:
        """ArtifactRef PNG + sha256/ukuran file via core.paths."""
        target = paths.resolve_write(rel_path)
        sha = await asyncio.to_thread(paths.sha256_file, target)
        return ArtifactRef(
            kind=ArtifactKind.PNG,
            path=rel_path,
            sha256=sha,
            bytes_size=target.stat().st_size,
            validation={"min_bytes_ok": True, "nonblank": True, "params_key": params_key},
        )
