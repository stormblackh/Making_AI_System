"""vectors — penyimpanan & pencarian vektor memori di DB UTAMA (SCHEMAS §9.1).

Tabel `memory_vectors` (skema 001): vec BLOB float32 little-endian + dim,
namespace `embed_model` per model embedding (anti-drift E-MEM-04).

Backend: brute-force cosine murni Python (ribuan vektor < 50ms di skala ini).
`sqlite-vec` opsional — bila tersedia tetap satu perilaku API (probe modul
hanya untuk log diagnostik; pengaktifan penuh menyusul Database expose loader).
"""

from __future__ import annotations

import logging
import math
import struct

from core.ids import now_iso
from core.state.db import Database

logger = logging.getLogger("mais.memory")

try:  # probe opsional — TIDAK wajib; API brute-force tetap dipakai
    import sqlite_vec  # noqa: F401 — keberadaannya hanya dicatat di log

    _SQLITE_VEC = True
except ImportError:
    _SQLITE_VEC = False

logger.debug("sqlite_vec tersedia: %s", _SQLITE_VEC)


def _pack(vec: list[float]) -> bytes:
    """Serialisasi vektor → BLOB float32 little-endian (struct.pack f*)."""
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes, dim: int) -> list[float]:
    """Deserialisasi BLOB float32 little-endian → list[float]."""
    return list(struct.unpack(f"<{dim}f", blob))


class VectorStore:
    """CRUD + pencarian cosine top-k untuk `memory_vectors`."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ tulis

    def upsert(self, episode_id: str, embed_model: str, vec: list[float]) -> None:
        """INSERT OR REPLACE satu vektor (namespace embed_model, E-MEM-04)."""
        self.db.execute(
            "INSERT OR REPLACE INTO memory_vectors"
            "(id, embed_model, vec, dim, created_at) VALUES(?,?,?,?,?)",
            (episode_id, embed_model, _pack(vec), len(vec), now_iso()),
        )

    def delete(self, episode_id: str) -> None:
        """Hapus vektor episode (dipakai decay job saat archived=1, E-MEM-01)."""
        self.db.execute("DELETE FROM memory_vectors WHERE id=?", (episode_id,))

    def count(self, embed_model: str | None = None) -> int:
        """Jumlah vektor, opsional per namespace embed_model."""
        if embed_model is None:
            row = self.db.query_one("SELECT COUNT(*) AS c FROM memory_vectors")
        else:
            row = self.db.query_one(
                "SELECT COUNT(*) AS c FROM memory_vectors WHERE embed_model=?", (embed_model,)
            )
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------------ baca

    def query(
        self,
        vec: list[float],
        *,
        embed_model: str,
        k: int = 3,
        min_cos: float = 0.60,
        exclude_archived: bool = True,
    ) -> list[tuple[str, float]]:
        """Cari episode paling mirip via cosine (brute-force) di satu namespace.

        Hanya membandingkan vektor dengan embed_model sama (E-MEM-04);
        baris episode archived=1 dikeluarkan bila exclude_archived (decay).
        Return [(episode_id, cosine)] terurut menurun, maks k, cosine >= min_cos.
        """
        sql = (
            "SELECT v.id AS vid, v.vec AS vblob, v.dim AS vdim "
            "FROM memory_vectors v JOIN memory_episodes e ON e.id = v.id "
            "WHERE v.embed_model = ?"
        )
        params: list[object] = [embed_model]
        if exclude_archived:
            sql += " AND e.archived = 0"
        rows = self.db.query_all(sql, params)
        q_norm = math.sqrt(sum(x * x for x in vec))
        if q_norm <= 0.0:
            return []  # query vektor nol tak punya arah — tak ada yang mirip
        scored: list[tuple[str, float]] = []
        for row in rows:
            d_vec = _unpack(row["vblob"], int(row["vdim"]))
            if len(d_vec) != len(vec):
                # dimensi beda (namespace bocor / model ganti) → skip, jangan error
                logger.warning(
                    "vektor %s dim %d != query %d — dilewati",
                    row["vid"], len(d_vec), len(vec),
                )
                continue
            d_norm = math.sqrt(sum(x * x for x in d_vec))
            if d_norm <= 0.0:
                continue  # vektor tersimpan nol tidak punya arah — jangan div-0
            cos = sum(a * b for a, b in zip(vec, d_vec, strict=True)) / (q_norm * d_norm)
            if cos >= min_cos:
                scored.append((row["vid"], cos))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:k]
