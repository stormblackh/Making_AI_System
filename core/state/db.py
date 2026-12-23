"""db — koneksi SQLite WAL + migrasi + disiplin single-writer (SCHEMAS §2, §6).

Kebijakan:
  - Mode WAL, journal_size_limit 64MB, wal_autocheckpoint 1000.
  - Semua penulisan lewat SATU koneksi + threading.Lock (single-writer discipline);
    pembacaan lewat koneksi per-thread (WAL: reader tidak memblok writer).
  - Di sisi asyncio: pembungkus async via asyncio.to_thread (ROADMAP §1 async-first).
  - Migrasi idempoten dari core/state/migrations/*.sql, dicatat di schema_migrations.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import threading
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from core.ids import now_iso

_PRAGMAS = [
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA journal_size_limit=67108864",  # 64 MB
    "PRAGMA wal_autocheckpoint=1000",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
]


class Database:
    """Koneksi SQLite tervalidasi + migrasi; aman dipakai lintas thread & task."""

    def __init__(self, db_path: Path, migrations_dir: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._local = threading.local()
        for pragma in _PRAGMAS:
            self._conn.execute(pragma)
        if migrations_dir is not None:
            self.apply_migrations(migrations_dir)

    # -------------------------------------------------------------- util dasar

    def _read_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            pragmas = (
                "PRAGMA journal_mode=WAL",
                "PRAGMA busy_timeout=5000",
                "PRAGMA foreign_keys=ON",
            )
            for pragma in pragmas:
                conn.execute(pragma)
            self._local.conn = conn
        return conn

    # -------------------------------------------------------------- tulis (lock)

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Satu statement tulis; return rowcount."""
        with self._write_lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            return cur.rowcount

    def transaction(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> None:
        """Batch tulis ATOMIK: semua sukses atau semua rollback (granular-commit)."""
        with self._write_lock:
            try:
                for sql, params in statements:
                    self._conn.execute(sql, tuple(params))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # -------------------------------------------------------------- baca (WAL reader)

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        row = self._read_conn().execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None

    def query_all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        rows = self._read_conn().execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- async wrappers

    async def aexecute(self, sql: str, params: Iterable[Any] = ()) -> int:
        return await asyncio.to_thread(self.execute, sql, params)

    async def atransaction(self, statements: Sequence[tuple[str, Sequence[Any]]]) -> None:
        await asyncio.to_thread(self.transaction, statements)

    async def aquery_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.query_one, sql, params)

    async def aquery_all(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.query_all, sql, params)

    # -------------------------------------------------------------- maintenance

    def apply_migrations(self, migrations_dir: Path) -> list[int]:
        """Terapkan .sql berurut sesuai versi; idempoten."""
        applied: list[int] = []
        files = sorted(migrations_dir.glob("*.sql"))
        for f in files:
            m = re.match(r"(\d+)", f.name)
            if not m:
                raise ValueError(f"nama file migrasi ilegal: {f.name} (harus NNN_*.sql)")
            version = int(m.group(1))
            try:
                done = self.query_one(
                    "SELECT version FROM schema_migrations WHERE version=?", (version,)
                )
            except sqlite3.OperationalError:  # tabel dibuat oleh migrasi pertama
                done = None
            if done:
                continue
            sql = f.read_text(encoding="utf-8")
            with self._write_lock:
                try:
                    self._conn.executescript(sql)
                    self._conn.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES(?, ?)",
                        (version, now_iso()),
                    )
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
            applied.append(version)
        return applied

    def wal_checkpoint(self, truncate: bool = False) -> None:
        """E-END-01: cekpoin WAL; TRUNCATE dipanggil Sentinel saat quiet/wind-down."""
        mode = "TRUNCATE" if truncate else "PASSIVE"
        with self._write_lock:
            self._conn.execute(f"PRAGMA wal_checkpoint({mode})")

    def integrity_ok(self) -> bool:
        """PRAGMA integrity_check; dipakai crash-recovery langkah 1."""
        row = self.query_one("PRAGMA integrity_check")
        return bool(row and row.get("integrity_check") == "ok")

    def backup_to(self, dst: Path) -> Path:
        """Backup via SQLite Online Backup API (aman saat WAL aktif)."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst = dst.with_name(dst.name + ".tmp")
        target = sqlite3.connect(dst)
        try:
            with self._write_lock:
                self._conn.backup(target)
        finally:
            target.close()
        final = dst.with_name(dst.name[: -len(".tmp")])
        dst.replace(final)
        return final

    def close(self) -> None:
        with self._write_lock:
            self._conn.close()
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()
