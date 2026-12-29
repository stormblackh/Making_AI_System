"""embedder — pipeline embedding memori: NIM primary + fallback hashing (E-MEM-04).

Dua mode:
  - engine ada (NimEngine Wave 1-B) : primary `settings.models.embed[0]`
    (`input_type='passage'` untuk konten, `'query'` untuk pencarian);
    gagal → fallback hashing per-batch.
  - engine None : mode hashing penuh (offline/test) — namespace `local:hashing-embed`.

Namespace per embed_model WAJIB konsisten dengan vektor yang benar-benar
dihasilkan (anti-drift E-MEM-04): setelah tiap operasi, atribut
`last_namespace` berisi model yang DIPAKAI (primary saat sukses,
'local:hashing-embed' saat fallback) — caller menagihnya untuk kolom
`memory_vectors.embed_model`.

w6: degradasi ke hashing TIDAK lagi senyap — event `embed_degraded` (maks
satu per 10 menit) dicatat bila repo events tersuntik, sehingga salah-slug
model embedding (kasus w5: embed-qa-4 404 + nemotron-3.5-embed-8b download-only)
langsung terlihat di status/laporan alih-alih membusuk diam-diam di 512-dim.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import math
import re
import time
from typing import Any

from core.config_loader import Settings

logger = logging.getLogger("mais.memory")

# Namespace fallback hashing (sama dengan entri terakhir chain embed di YAML).
HASHING_NAMESPACE = "local:hashing-embed"
_HASH_DIM = 512
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_DEGRADED_EVENT_GAP_S = 600.0  # anti-spam event embed_degraded (10 menit)


class Embedder:
    """Wrapper embedding NIM dengan fallback hashing deterministik."""

    def __init__(
        self,
        settings: Settings,
        *,
        engine: Any | None = None,
        events: Any | None = None,
    ) -> None:
        """engine: NimEngine (Wave 1-B) — type Any agar modul ini tidak
        bergantung pada implementasi engine (test menyuntik stub).
        events: EventsRepo opsional — mencatat event embed_degraded (w6)."""
        self.settings = settings
        self._engine = engine
        self._events = events
        chain = settings.models.embed
        self._primary: str = chain[0] if chain else HASHING_NAMESPACE
        # Namespace hasil operasi TERAKHIR (dibaca EpisodicMemory, E-MEM-04).
        self.last_namespace: str = self.namespace
        self._last_degraded_log = float("-inf")  # sentinel monotonic (w5.1 lesson)

    # ------------------------------------------------------------------ API

    @property
    def namespace(self) -> str:
        """Model aktif: primary NIM bila engine ada, else hashing penuh."""
        return self._primary if self._engine is not None else HASHING_NAMESPACE

    async def embed_passages(self, texts: list[str]) -> list[list[float]]:
        """Embed daftar konten (passage) — batch sudah urusan engine."""
        if not texts:
            return []
        if self._engine is None:
            return [self._hashing(t) for t in texts]
        try:
            vecs = await self._call_engine(list(texts), input_type="passage")
            self.last_namespace = self._primary
            return vecs
        except Exception as e:  # noqa: BLE001 — fallback total, jangan gagalkan tulis memori
            logger.warning("embed passage gagal (%s) — fallback hashing E-MEM-04", e)
            await self._log_degraded("passage", e)
            self.last_namespace = HASHING_NAMESPACE
            return [self._hashing(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        """Embed satu query pencarian (input_type='query')."""
        if self._engine is None:
            return self._hashing(text)
        try:
            vecs = await self._call_engine([text], input_type="query")
            self.last_namespace = self._primary
            return vecs[0]
        except Exception as e:  # noqa: BLE001 — lihat embed_passages
            logger.warning("embed query gagal (%s) — fallback hashing E-MEM-04", e)
            await self._log_degraded("query", e)
            self.last_namespace = HASHING_NAMESPACE
            return self._hashing(text)

    # -------------------------------------------------------------- internal

    async def _log_degraded(self, mode: str, exc: Exception) -> None:
        """Catat event embed_degraded (maks 1/10 menit) bila repo events ada.

        Tanpa repo (test ringan / konstruksi offline) -> no-op total.
        """
        if self._events is None:
            return
        now = time.monotonic()
        if now - self._last_degraded_log < _DEGRADED_EVENT_GAP_S:
            return
        self._last_degraded_log = now
        try:
            await self._events.alog(
                "embed_degraded",
                "warn",
                {
                    "primary": self._primary,
                    "mode": mode,
                    "error": f"{type(exc).__name__}: {exc}"[:200],
                },
            )
        except Exception:  # noqa: BLE001 — event tidak boleh menggugurkan fallback
            logger.debug("embed_degraded event gagal ditulis", exc_info=True)

    async def _call_engine(self, texts: list[str], *, input_type: str) -> list[list[float]]:
        """Panggil engine.embed; toleran engine sync maupun async."""
        if self._engine is None:
            # Tak terjadi di jalur normal (pemanggil sudah guard None); ini
            # penjaga kontrak agar tiping menyempit dan salah-panggil ketahuan.
            raise RuntimeError("_call_engine tanpa engine — harus via embed_passages/query")
        raw = self._engine.embed(texts, input_type=input_type)
        if inspect.isawaitable(raw):
            raw = await raw
        return [[float(x) for x in vec] for vec in raw]

    @staticmethod
    def _hashing(text: str, dim: int = _HASH_DIM) -> list[float]:
        """Embedding hashing deterministik (offline) — unigram + bigram.

        Token [a-z0-9_]+ dari teks lowercase; tiap token dan bigram
        (pasangan token berurutan) di-hash md5 → slot % dim, dihitung massanya;
        hasil di-L2-normalisasi (eps: teks kosong → vektor nol, tanpa div-0).
        """
        vec: list[float] = [0.0] * dim

        def bump(token: str) -> None:
            digest = hashlib.md5(token.encode("utf-8"), usedforsecurity=False).digest()
            idx = int.from_bytes(digest, "big") % dim
            vec[idx] += 1.0

        tokens = _TOKEN_RE.findall(text.lower())
        for tok in tokens:
            bump(tok)
        # bigram memberi sedikit sinyal urutan/semantik lokal
        for first, second in zip(tokens, tokens[1:], strict=False):
            bump(f"{first}_{second}")
        norm = math.sqrt(sum(x * x for x in vec))
        if norm <= 0.0:
            return vec  # teks kosong → vektor nol (aman dari div-0)
        inv = 1.0 / norm
        return [x * inv for x in vec]
