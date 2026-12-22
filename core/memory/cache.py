"""cache — SemanticCache: gate ketat 0.98, TTL 24 jam, audit sampling 5%.

(SCHEMAS §10; EDGE_CASES §6.2 E-MEM-02)

Kunci: sha256(model | normalize(prompt) | json(params sort_keys)) — normalize =
trim + collapse whitespace + lowercase (casing asli tetap disimpan di wrapper
respons). Hit semantic memakai gate similarity 0.98 (BUKAN fuzzy lebar —
maksud beda tidak boleh kena jawaban mirip). Vektor prompt tersimpan di dict
internal per sesi (model → cache_key → vec); tabel semantic_cache tetap
sumber kebenaran untuk respons. Invalidasi massal untuk event
model_deprecated / contract_drift lewat invalidate().
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from core.ids import now_iso, parse_iso

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.memory.embedder import Embedder
    from core.state.db import Database

logger = logging.getLogger("mais.memory")

_WS_RE = re.compile(r"\s+")


def _cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity dua vektor; vektor nol → 0.0 (aman div-0)."""
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return sum(x * y for x, y in zip(a, b, strict=True)) / (norm_a * norm_b)


def _wrap(prompt_norm: str, response: str) -> str:
    """Serialisasi wrapper JSON respons (prompt_norm + response)."""
    return json.dumps({"prompt_norm": prompt_norm, "response": response}, ensure_ascii=False)


def _unwrap(wrapped: str) -> str | None:
    """Ambil field 'response' dari wrapper; None bila wrapper rusak."""
    try:
        data = json.loads(wrapped)
    except (ValueError, TypeError):
        return None
    if isinstance(data, dict) and "response" in data:
        return str(data["response"])
    return None


class SemanticCache:
    """Cache respons model berbasis kunci eksak + gerbang kemiripan ketat."""

    def __init__(self, db: Database, embedder: Embedder, settings: Settings) -> None:
        self.db = db
        self.embedder = embedder
        self.settings = settings
        # vektor hidup selama sesi ini saja: model → {cache_key: vec}
        self._vecs: dict[str, dict[str, list[float]]] = {}

    # ------------------------------------------------------------------ kunci

    @staticmethod
    def normalize(prompt: str) -> str:
        """Normalisasi SCHEMAS §10: trim + collapse whitespace + lowercase."""
        return _WS_RE.sub(" ", prompt.strip().lower())

    def _cache_key(self, model: str, prompt: str, params: dict[str, Any]) -> str:
        """sha256(model | normalize(prompt) | json(params sort_keys))."""
        canon = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
        raw = f"{model}|{self.normalize(prompt)}|{canon}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _expires_iso(ttl_hours: int) -> str:
        """Timestamp kedaluwarsa = sekarang + ttl_hours (format now_iso)."""
        expires = datetime.now(UTC) + timedelta(hours=max(0, ttl_hours))
        return expires.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    @staticmethod
    def _is_expired(expires_at: str, now: datetime | None = None) -> bool:
        """True bila now >= expires_at (timestamp rusak dianggap kedaluwarsa)."""
        now = now or datetime.now(UTC)
        try:
            return now >= parse_iso(expires_at)
        except (ValueError, TypeError):
            return True

    # ------------------------------------------------------------------ baca

    async def get(self, *, model: str, prompt: str, params: dict[str, Any]) -> str | None:
        """Ambil respons ter-cache; exact key dulu, lalu gerbang 0.98 (E-MEM-02).

        Baris kedaluwarsa langsung dihapus (miss). Hit menaikkan kolom hits.
        """
        key = self._cache_key(model, prompt, params)
        now = datetime.now(UTC)
        row = self.db.query_one(
            "SELECT response, expires_at FROM semantic_cache WHERE cache_key=? AND model=?",
            (key, model),
        )
        if row is not None:
            if self._is_expired(row["expires_at"], now):
                self._drop(key, model)
                return None
            self._bump(key)
            return _unwrap(row["response"])
        return await self._semantic_lookup(model=model, prompt=prompt, key=key, now=now)

    async def _semantic_lookup(
        self, *, model: str, prompt: str, key: str, now: datetime
    ) -> str | None:
        """Cari baris model sama yang mirip sangat ketat (gate 0.98)."""
        gate = self.settings.memory.semantic_cache.similarity_gate
        rows = self.db.query_all(
            "SELECT cache_key, response, expires_at FROM semantic_cache WHERE model=?",
            (model,),
        )
        model_vecs = self._vecs.get(model, {})
        query_vec: list[float] | None = None
        for r in rows:
            if r["cache_key"] == key or self._is_expired(r["expires_at"], now):
                continue
            cached_vec = model_vecs.get(r["cache_key"])
            if cached_vec is None:
                continue  # vektor hanya hidup sesi ini (put sebelum get)
            if query_vec is None:
                query_vec = await self.embedder.embed_query(self.normalize(prompt))
            if _cosine(query_vec, cached_vec) >= gate:
                self._bump(r["cache_key"])
                logger.debug("semantic cache hit (cosine >= %.2f) untuk %s", gate, model)
                return _unwrap(r["response"])
        return None

    # ------------------------------------------------------------------ tulis

    async def put(
        self,
        *,
        model: str,
        prompt: str,
        params: dict[str, Any],
        response: str,
        ttl_hours: int | None = None,
    ) -> None:
        """Simpan respons (INSERT OR REPLACE) + vektor prompt ke dict sesi.

        ttl_hours opsional meng-override TTL konfigurasi (untuk test/ops).
        """
        prompt_norm = self.normalize(prompt)
        key = self._cache_key(model, prompt, params)
        ttl = self.settings.memory.semantic_cache.ttl_hours if ttl_hours is None else ttl_hours
        prompt_hash = hashlib.sha256(prompt_norm.encode("utf-8")).hexdigest()
        self.db.execute(
            "INSERT OR REPLACE INTO semantic_cache"
            "(cache_key, model, response, prompt_hash, hits, created_at, expires_at)"
            " VALUES(?,?,?,?,0,?,?)",
            (key, model, _wrap(prompt_norm, response), prompt_hash, now_iso(),
             self._expires_iso(ttl)),
        )
        vectors = await self.embedder.embed_passages([prompt_norm])
        self._vecs.setdefault(model, {})[key] = vectors[0]

    # -------------------------------------------------------------- invalidasi

    def invalidate(self, *, model: str | None = None) -> int:
        """Hapus massal (model_deprecated / contract_drift — E-MEM-02).

        model None berarti seluruh cache. Return jumlah baris terhapus.
        """
        if model is None:
            removed = self.db.execute("DELETE FROM semantic_cache")
            self._vecs.clear()
        else:
            removed = self.db.execute("DELETE FROM semantic_cache WHERE model=?", (model,))
            self._vecs.pop(model, None)
        logger.info("semantic cache invalidate: %d baris (model=%s)", removed, model or "*")
        return removed

    # ------------------------------------------------------------------ audit

    def stats(self) -> dict[str, int]:
        """Ringkasan {'entries', 'hits'} dari tabel."""
        row = self.db.query_one(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(hits), 0) AS hits FROM semantic_cache"
        )
        if row is None:
            return {"entries": 0, "hits": 0}
        return {"entries": int(row["entries"]), "hits": int(row["hits"])}

    async def audit_sample(
        self,
        engine: Any | None = None,
        fresh_fn: Callable[[str, str], Any] | None = None,
    ) -> dict[str, Any]:
        """Sampling audit (SCHEMAS §10): 1 dari setiap N baris ber-hit dicek.

        N = 100 / audit_sample_pct (default 5% → 20). Bila fresh_fn diberikan,
        tiap sampel dibandingkan dengan fresh call; respons berbeda = drift →
        kunci di-flush (E-MEM-02). fresh_fn(model, prompt_norm) boleh async.
        engine disediakan untuk kompatibilitas pemanggil (tidak dipakai di
        implementasi dasar — subkelas boleh memakainya untuk re-embed).
        """
        del engine
        pct = self.settings.memory.semantic_cache.audit_sample_pct
        step = max(1, 100 // max(1, pct))
        rows = self.db.query_all(
            "SELECT cache_key, model, response FROM semantic_cache"
            " WHERE hits > 0 ORDER BY created_at DESC"
        )
        sample = rows[::step]
        report: dict[str, Any] = {
            "sampled": len(sample),
            "checked": 0,
            "drift": 0,
            "flushed_keys": [],
        }
        if fresh_fn is None:
            return report
        for row in sample:
            try:
                wrapper = json.loads(row["response"])
            except (ValueError, TypeError):
                continue
            prompt_norm = str(wrapper.get("prompt_norm", ""))
            cached_response = wrapper.get("response")
            fresh = fresh_fn(str(row["model"]), prompt_norm)
            if inspect.isawaitable(fresh):
                fresh = await fresh
            report["checked"] += 1
            if str(fresh) != str(cached_response):
                self._drop(row["cache_key"], str(row["model"]))
                report["drift"] += 1
                report["flushed_keys"].append(row["cache_key"])
        if report["drift"]:
            logger.warning("audit cache: %d drift di-flush (E-MEM-02)", report["drift"])
        return report

    # ------------------------------------------------------------------ internal

    def _bump(self, key: str) -> None:
        """Naikkan hit counter satu baris."""
        self.db.execute("UPDATE semantic_cache SET hits=hits+1 WHERE cache_key=?", (key,))

    def _drop(self, key: str, model: str) -> None:
        """Hapus satu baris + vektor internalnya."""
        self.db.execute("DELETE FROM semantic_cache WHERE cache_key=?", (key,))
        self._vecs.get(model, {}).pop(key, None)
