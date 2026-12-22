"""episodic — lapis memori episodic/procedural MAIS (ARCH §6.9, SCHEMAS §9).

Alur: `write` (episode baru + vektor passage) → `search` (query → cosine top-k
→ touch use_count) → `bump_success` (skor outcome) → `archive_low_score`
(decay job jam quiet: skor < archive_below → archived=1 + vektor dihapus,
E-MEM-01). Namespace vektor selalu diambil dari `Embedder.last_namespace`
supaya konsisten dengan model yang benar-benar memproses teks (E-MEM-04).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from typing import Any

from core.ids import new_id, now_iso, parse_iso
from core.memory.embedder import Embedder
from core.memory.vectors import VectorStore
from core.state.db import Database

logger = logging.getLogger("mais.memory")

_JSON_FIELDS = ("tags", "source_refs")


def _maybe_json(value: object) -> str | None:
    """Serialisasi field JSON (tags/source_refs); None tetap NULL."""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _parse_json_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Ubah kolom JSON string → struktur agar caller tidak menerima dict liar."""
    for field in _JSON_FIELDS:
        raw = row.get(field)
        if isinstance(raw, str):
            try:
                row[field] = json.loads(raw)
            except (ValueError, TypeError):
                pass  # biarkan string mentah — tidak boleh crash saat baca
    return row


class EpisodicMemory:
    """Tulis & ambil episode memori jangka-panjang (SQLite + vektor)."""

    def __init__(self, db: Database, embedder: Embedder, vector_store: VectorStore) -> None:
        self.db = db
        self.embedder = embedder
        self.vector_store = vector_store

    # ------------------------------------------------------------------ tulis

    async def write(
        self,
        *,
        kind: str,
        title: str,
        content: str,
        tags: list[str] | None = None,
        mission_id: str | None = None,
        task_id: str | None = None,
        source_refs: list[str] | None = None,
        success: int = 50,
    ) -> str:
        """INSERT memory_episodes + upsert vektor (title+content, passage).

        Return episode_id (ULID berafix 'mem_').
        """
        episode_id = new_id("mem")
        await self.db.aexecute(
            "INSERT INTO memory_episodes"
            "(id, kind, title, content, tags, mission_id, task_id, source_refs,"
            " success, use_count, last_used_at, decay_score, created_at, archived)"
            " VALUES(?,?,?,?,?,?,?,?,?,0,NULL,1.0,?,0)",
            (
                episode_id,
                kind,
                title,
                content,
                _maybe_json(tags),
                mission_id,
                task_id,
                _maybe_json(source_refs),
                success,
                now_iso(),
            ),
        )
        # Embed title+content gabungan sebagai passage (SCHEMAS §9.1).
        vectors = await self.embedder.embed_passages([f"{title}\n{content}"])
        # sqlite sinkron → via to_thread (CONVENTIONS §1 async-first).
        await asyncio.to_thread(
            self.vector_store.upsert, episode_id, self.embedder.last_namespace, vectors[0]
        )
        return episode_id

    # ------------------------------------------------------------------ baca

    async def search(
        self,
        query: str,
        *,
        k: int = 3,
        min_cos: float = 0.60,
        kinds: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Cari episode paling relevan; touch use_count+last_used_at tiap hasil.

        kinds: filter tambahan setelah id didapat (SQL IN) — membatasi ke
        kind tertentu (episodic|procedural|negative).
        """
        vec = await self.embedder.embed_query(query)
        hits = await asyncio.to_thread(
            self.vector_store.query,
            vec,
            embed_model=self.embedder.last_namespace,
            k=k,
            min_cos=min_cos,
            exclude_archived=True,
        )
        if not hits:
            return []
        ids = [episode_id for episode_id, _cos in hits]
        sql = f"SELECT * FROM memory_episodes WHERE id IN ({','.join('?' * len(ids))})"
        params: list[object] = list(ids)
        if kinds:
            sql += f" AND kind IN ({','.join('?' * len(kinds))})"
            params += list(kinds)
        rows = await self.db.aquery_all(sql, params)
        by_id = {row["id"]: row for row in rows}
        results: list[dict[str, Any]] = []
        # urutan hasil = urutan cosine (hits sudah sorted desc)
        for episode_id, cos in hits:
            if episode_id not in by_id:
                continue
            row = _parse_json_fields(dict(by_id[episode_id]))
            row["cosine"] = round(cos, 6)
            results.append(row)
        if results:
            self._touch([r["id"] for r in results])
        return results

    def get(self, episode_id: str) -> dict[str, Any] | None:
        """Satu episode berdasar id (JSON field sudah diparse), None bila absen."""
        row = self.db.query_one("SELECT * FROM memory_episodes WHERE id=?", (episode_id,))
        return _parse_json_fields(dict(row)) if row else None

    # ------------------------------------------------------------------ mutasi

    def bump_success(self, episode_id: str, delta: int) -> int | None:
        """Geser skor success sebesar delta, clamp 0..100. Return nilai baru."""
        row = self.db.query_one(
            "SELECT success FROM memory_episodes WHERE id=?", (episode_id,)
        )
        if row is None:
            return None
        current = row["success"] if row["success"] is not None else 50
        new_value = max(0, min(100, int(current) + int(delta)))
        self.db.execute(
            "UPDATE memory_episodes SET success=? WHERE id=?", (new_value, episode_id)
        )
        return new_value

    def archive_low_score(self, *, now_iso_ts: str | None = None) -> int:
        """Decay job (E-MEM-01): hitung skor §9.2, archived=1 bila < archive_below.

        decay = 0.4*exp(-Δt/τ) + 0.3*min(1, uses/10) + 0.3*success/100
        Episode terarsip keluar dari index vektor (baris tetap, E-MEM-01).
        Return jumlah episode yang diarsipkan PUTARAN INI.
        """
        decay_cfg = self.embedder.settings.memory.decay
        tau_days = float(decay_cfg.tau_days) if decay_cfg.tau_days > 0 else 1.0
        now_ts = now_iso_ts or now_iso()
        now_dt = parse_iso(now_ts)
        rows = self.db.query_all(
            "SELECT id, use_count, success, created_at FROM memory_episodes WHERE archived=0"
        )
        updates: list[tuple[str, tuple[object, ...]]] = []
        archived_ids: list[str] = []
        for row in rows:
            age_days = (now_dt - parse_iso(row["created_at"])).total_seconds() / 86400.0
            uses = int(row["use_count"] or 0)
            success = int(row["success"]) if row["success"] is not None else 50
            score = (
                0.4 * math.exp(-age_days / tau_days)
                + 0.3 * min(1.0, uses / 10.0)
                + 0.3 * success / 100.0
            )
            flag = 1 if score < decay_cfg.archive_below else 0
            updates.append(
                ("UPDATE memory_episodes SET decay_score=?, archived=? WHERE id=?",
                 (round(score, 6), flag, row["id"]))
            )
            if flag:
                archived_ids.append(row["id"])
        if updates:
            self.db.transaction(updates)  # atomik: semua skor + flag sekaligus
        for episode_id in archived_ids:
            self.vector_store.delete(episode_id)  # keluar dari index vektor
        if archived_ids:
            logger.info(
                "decay job E-MEM-01: %d/%d episode diarsipkan @ %s",
                len(archived_ids), len(rows), now_ts,
            )
        return len(archived_ids)

    # -------------------------------------------------------------- internal

    def _touch(self, episode_ids: list[str]) -> None:
        """use_count+1 & last_used_at=now untuk tiap hasil pencarian."""
        now = now_iso()
        statements: list[tuple[str, tuple[object, ...]]] = [
            (
                "UPDATE memory_episodes SET use_count=COALESCE(use_count,0)+1,"
                " last_used_at=? WHERE id=?",
                (now, episode_id),
            )
            for episode_id in episode_ids
        ]
        self.db.transaction(statements)
