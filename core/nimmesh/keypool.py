"""keypool — 5-key pool LRU + status key (ARCHITECTURE §6.7, SCHEMAS §4).

Status key (tabel key_pool_state): active | cooldown | suspect | dead.
- pick() memilih key 'active' dengan last_used paling lama (LRU rotation)
  supaya beban tersebar merata di 5 key.
- mark_429 → cooldown; 4x 429 berturut-turut → suspect (E-API-01/E-API-05).
- revive_expired memulihkan key 'cooldown' yang umurnya sudah lewat cooldown_s.
- mark_dead untuk 401/403 konsisten (E-API-05); hanya user yang bisa memulihkan
  dengan regenerasi key.

Nilai API key TIDAK PERNAH keluar dari modul ini: log/DB/snapshot hanya
memuat key_idx. LRU internal memakai jam monotonic (bukan jam dinding).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from core.ids import now_iso
from core.state.db import Database

SUSPECT_AFTER_429 = 4  # ambang 429 berturut-turut -> suspect (E-API-05)


class PoolExhausted(Exception):
    """Tidak ada key berstatus 'active' yang bisa dipakai."""


class KeyPool:
    """Rotasi key LRU dengan status persisten ke tabel key_pool_state."""

    def __init__(
        self,
        keys: list[str],
        db: Database,
        cooldown_s: int,
        *,
        now_fn: Callable[[], float] = time.monotonic,
        suspect_after: int = SUSPECT_AFTER_429,
    ) -> None:
        """keys: daftar nilai key (rahasia); db: tabel key_pool_state;
        cooldown_s: lama cooldown sebelum revive (settings.model_rotation).
        """
        self._keys = list(keys)
        self.db = db
        self.cooldown_s = cooldown_s
        self._now = now_fn
        self._suspect_after = suspect_after
        # state internal per key_idx (1-based): jam LRU monotonic + jam dinding ISO
        self._status: dict[int, str] = {}
        self._last_used: dict[int, float] = {}
        self._last_used_iso: dict[int, str] = {}
        self._last_429_iso: dict[int, str] = {}
        self._cooldown_since: dict[int, float] = {}
        self._consecutive: dict[int, int] = {}
        for idx in range(1, len(self._keys) + 1):
            self._status[idx] = "active"
            self._consecutive[idx] = 0
            self._ensure_row(idx)

    # ------------------------------------------------------------------ akses

    def key(self, idx: int) -> str:
        """Ambil nilai key berdasarkan idx (hanya untuk header Authorization)."""
        if not (1 <= idx <= len(self._keys)):
            raise PoolExhausted(f"key_idx {idx} di luar pool ({len(self._keys)} key)")
        return self._keys[idx - 1]

    def __len__(self) -> int:
        return len(self._keys)

    # ------------------------------------------------------------------ LRU

    def pick(self) -> int:
        """Pilih key 'active' dengan last_used paling lama (LRU).

        Raise PoolExhausted jika tidak ada key aktif sama sekali.
        """
        aktif = [i for i, s in self._status.items() if s == "active"]
        if not aktif:
            raise PoolExhausted(f"tidak ada key aktif dari {len(self._keys)} key")
        idx = min(aktif, key=lambda i: (self._last_used.get(i, 0.0), i))
        self.mark_used(idx)
        return idx

    def mark_used(self, idx: int) -> None:
        """Catat pemakaian key (LRU bergerak; kolom last_used_at diperbarui)."""
        self._last_used[idx] = self._now()
        self._last_used_iso[idx] = now_iso()
        self._persist(idx)

    # ------------------------------------------------------------------ status

    def revive_expired(self) -> int:
        """Pulihkan key 'cooldown' yang umurnya > cooldown_s -> 'active'.

        Key 'suspect'/'dead' TIDAK dipulihkan otomatis (butuh mark_ok / user).
        Return jumlah key yang berhasil direvive.
        """
        now = self._now()
        revived = 0
        for idx, since in list(self._cooldown_since.items()):
            if self._status.get(idx) == "cooldown" and (now - since) >= self.cooldown_s:
                self._status[idx] = "active"
                self._cooldown_since.pop(idx, None)
                self._persist(idx)
                revived += 1
        return revived

    def mark_429(self, idx: int) -> None:
        """Key kena rate-limit: cooldown + hitung 429 berturut-turut (E-API-01).

        consecutive >= suspect_after -> 'suspect' (keluar rotasi lebih lama).
        """
        self._consecutive[idx] = self._consecutive.get(idx, 0) + 1
        if self._consecutive[idx] >= self._suspect_after:
            self._status[idx] = "suspect"
        else:
            self._status[idx] = "cooldown"
        self._cooldown_since[idx] = self._now()
        self._last_429_iso[idx] = now_iso()
        self._persist(idx)

    def mark_ok(self, idx: int) -> None:
        """Panggilan sukses: reset hitungan 429 dan status kembali 'active'."""
        self._consecutive[idx] = 0
        self._status[idx] = "active"
        self._cooldown_since.pop(idx, None)
        self._persist(idx)

    def mark_dead(self, idx: int) -> None:
        """Key mati (401/403 konsisten, E-API-05) — keluar rotasi permanen."""
        self._status[idx] = "dead"
        self._persist(idx)

    # ------------------------------------------------------------------ observability

    def set_capacity_rpm(self, idx: int, rpm: float) -> None:
        """Perbarui kapasitas RPM per key di DB (untuk dashboard)."""
        self.db.execute(
            "UPDATE key_pool_state SET capacity_rpm=? WHERE key_idx=?", (rpm, idx)
        )

    def snapshot(self) -> list[dict[str, Any]]:
        """Status pool untuk dashboard — TANPA nilai key, hanya key_idx."""
        caps = {
            r["key_idx"]: r["capacity_rpm"]
            for r in self.db.query_all("SELECT key_idx, capacity_rpm FROM key_pool_state")
        }
        return [
            {
                "key_idx": i,
                "status": self._status.get(i, "active"),
                "capacity_rpm": caps.get(i),
                "consecutive_429": self._consecutive.get(i, 0),
            }
            for i in range(1, len(self._keys) + 1)
        ]

    # ------------------------------------------------------------------ persist

    def _ensure_row(self, idx: int) -> None:
        """Buat baris key_pool_state jika belum ada (idempoten)."""
        self.db.execute(
            "INSERT OR IGNORE INTO key_pool_state(key_idx, status) VALUES(?, 'active')",
            (idx,),
        )

    def _persist(self, idx: int) -> None:
        """Simpan setiap perubahan status ke tabel key_pool_state."""
        self.db.execute(
            "UPDATE key_pool_state SET status=?, last_used_at=?, last_429_at=?, "
            "consecutive_429=? WHERE key_idx=?",
            (
                self._status.get(idx),
                self._last_used_iso.get(idx),
                self._last_429_iso.get(idx),
                self._consecutive.get(idx, 0),
                idx,
            ),
        )
