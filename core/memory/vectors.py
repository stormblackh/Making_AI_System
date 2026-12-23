"""vectors — penyimpanan & pencarian vektor memori di DB UTAMA (SCHEMAS §9.1).

Tabel `memory_vectors` (skema 001): vec BLOB float32 little-endian + dim,
namespace `embed_model` per model embedding (anti-drift E-MEM-04).

Backend: brute-force cosine murni Python (ribuan vektor < 50ms di skala ini).
`sqlite-vec` opsional — bila tersedia tetap satu perilaku API (probe modul
hanya untuk log diagnostik; pengaktifan penuh menyusul Database expose loader).

Hook tambahan E-MEM-01 (EDGE_CASES §6.1): `stats()` (ukuran store),
`check_bloat()` (bandingkan jejak disk dengan ambang
`settings.memory.vector.bloat_warn_mb`/`bloat_vacuum_mb` + event
`memory_bloat`), dan `defrag()` (PRAGMA wal_checkpoint(TRUNCATE) + VACUUM).
"""

from __future__ import annotations

import logging
import math
import struct

from core.config_loader import Settings
from core.ids import now_iso
from core.state.db import Database
from core.state.events_repo import EventsRepo

logger = logging.getLogger("mais.memory")

try:  # probe opsional — TIDAK wajib; API brute-force tetap dipakai
    import sqlite_vec  # noqa: F401 — keberadaannya hanya dicatat di log

    _SQLITE_VEC = True
except ImportError:
    _SQLITE_VEC = False

logger.debug("sqlite_vec tersedia: %s", _SQLITE_VEC)

# Faktor MB untuk konversi byte (1 MiB — satuan config bloat_*_mb).
_MB = 1024.0 * 1024.0


def _pack(vec: list[float]) -> bytes:
    """Serialisasi vektor → BLOB float32 little-endian (struct.pack f*)."""
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(blob: bytes, dim: int) -> list[float]:
    """Deserialisasi BLOB float32 little-endian → list[float]."""
    return list(struct.unpack(f"<{dim}f", blob))


class VectorStore:
    """CRUD + pencarian cosine top-k untuk `memory_vectors`.

    `settings`/`events` opsional (additif): keduanya dibutuhkan hanya oleh hook
    pemantauan bloat `check_bloat()` (E-MEM-01); pemanggil lama yang membangun
    `VectorStore(db)` tetap valid — `stats()`/`defrag()` jalan tanpa keduanya.
    """

    def __init__(
        self,
        db: Database,
        *,
        settings: Settings | None = None,
        events: EventsRepo | None = None,
    ) -> None:
        self.db = db
        self._settings = settings
        self._events = events
        # Anti-spam event bloat: satu event per transisi level (pola ResourceWatch).
        self._bloat_flagged = False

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

    # --------------------------------------------------------------- E-MEM-01

    def stats(self) -> dict[str, int]:
        """Statistik ukuran store vektor untuk pemantauan bloat (E-MEM-01).

        Return ``{"vectors", "vec_bytes", "db_bytes", "wal_bytes", "total_bytes"}``.
        Jejak disk sebenarnya adalah ``total_bytes`` = file DB + file WAL: mode
        WAL bisa menahan halaman tulis baru di ``-wal`` sehingga ukuran file DB
        utama saja akan menyesatkan (bloat tersembunyi di WAL).
        """
        row = self.db.query_one(
            "SELECT COUNT(*) AS vectors, COALESCE(SUM(dim), 0) * 4 AS vec_bytes"
            " FROM memory_vectors"
        )
        db_bytes = self.db.db_path.stat().st_size if self.db.db_path.exists() else 0
        wal_path = self.db.db_path.with_name(self.db.db_path.name + "-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
        return {
            "vectors": int(row["vectors"]) if row else 0,
            "vec_bytes": int(row["vec_bytes"]) if row else 0,
            "db_bytes": int(db_bytes),
            "wal_bytes": int(wal_bytes),
            "total_bytes": int(db_bytes) + int(wal_bytes),
        }

    def check_bloat(self) -> str:
        """Bandingkan jejak disk store dengan ambang bloat (E-MEM-01, EDGE_CASES §6.1).

        Level: ``"ok"`` | ``"warn"`` (total > bloat_warn_mb) | ``"vacuum"``
        (juga > bloat_vacuum_mb — memicu arsip agresif + defrag oleh pemanggil).
        Transisi memasuki level != ok menerbitkan event ``memory_bloat``
        (severity warn) SEKALI (anti-spam); kembali ke "ok" menerbitkan
        ``memory_bloat_cleared`` (info). Ambang dibaca dari
        ``settings.memory.vector`` (SSOT, tidak di-hardcode).

        Return level saat ini (string). Butuh ``settings`` + ``events`` yang
        di-inject saat konstruksi; raise bila hook dipanggil tanpa keduanya.
        """
        if self._settings is None or self._events is None:
            raise RuntimeError(
                "check_bloat membutuhkan settings & events — bangun "
                "VectorStore(db, settings=..., events=...)"
            )
        st = self.stats()
        warn_mb = float(self._settings.memory.vector.bloat_warn_mb)
        vacuum_mb = float(self._settings.memory.vector.bloat_vacuum_mb)
        total_mb = st["total_bytes"] / _MB
        level = "vacuum" if total_mb > vacuum_mb else ("warn" if total_mb > warn_mb else "ok")
        payload = {
            "level": level,
            "total_mb": round(total_mb, 6),
            "warn_mb": warn_mb,
            "vacuum_mb": vacuum_mb,
            **st,
        }
        if level != "ok" and not self._bloat_flagged:
            self._events.log("memory_bloat", "warn", payload)
            self._bloat_flagged = True
        elif level == "ok" and self._bloat_flagged:
            self._events.log("memory_bloat_cleared", "info", payload)
            self._bloat_flagged = False
        return level

    def defrag(self) -> dict[str, int]:
        """PRAGMA wal_checkpoint(TRUNCATE) + VACUUM DB utama (E-MEM-01).

        Dipanggil decay job / jam wind-down SETELAH arsip: mengembalikan halaman
        bebas (baris vektor terhapus) kembali ke OS. Return
        ``{"before_bytes", "after_bytes"}`` — jejak disk (db+wal, lihat
        `stats()`) sebelum/sesudah sehingga pemanggil bisa membuktikan
        penyusutan file.
        """
        before = self.stats()["total_bytes"]
        self.db.wal_checkpoint(truncate=True)
        self.db.execute("VACUUM")
        after = self.stats()["total_bytes"]
        logger.info(
            "defrag E-MEM-01: %d -> %d bytes (reclaim %d)",
            before, after, max(0, before - after),
        )
        return {"before_bytes": before, "after_bytes": after}
