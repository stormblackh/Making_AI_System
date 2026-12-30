"""PathJail — allowlist path anti traversal + util file atomik (Pilar 10, E-SW-03).

Semua operasi file agen WAJIB melalui modul ini:
  - resolusi absolut + prefix-check terhadap allowlist;
  - blokir keras akses ke secrets (.env, config/keys.env), DB, .git, sistem luar;
  - symlink di-resolve dulu (os.path.realpath) supaya tidak bisa lolos lewat link;
  - penulisan file markdown/log selalu atomik (temp + os.replace).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
from pathlib import Path

# Direktori yang boleh ditulis agen (relatif terhadap root proyek).
_WRITABLE = [
    "workspace/code",
    "workspace/assets",
    "workspace/temp",
    "workspace/uploads",
    "memory/session",
    "logs/report",
    "skills/_auto",
    "contracts",
]
# Direktori yang boleh dibaca agen.
_READABLE = [
    *_WRITABLE,
    "config",
    "skills",
    "memory",
    "logs",
    "docs",
    "tests",
    "assets",
    "core",
    "mcp",
    "tools",
    "scripts",
]
# Pola yang SELALU ditolak (sebelum allowlist).
_FORBIDDEN_NAMES = {".env", "keys.env", "credentials"}
_FORBIDDEN_SUFFIX = (".db", ".db-wal", ".db-shm", ".sqlite")


class PathViolation(Exception):
    """Akses path di luar jail — di-log caller sebagai event `path_violation`."""

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"path_violation: {path!r} ({reason})")


def _project_root() -> Path:
    """Deteksi root proyek: env MAIS_ROOT, atau naik dari CWD mencari pyproject.toml 'mais'."""
    env = os.environ.get("MAIS_ROOT")
    if env:
        root = Path(env).resolve()
        if (root / "pyproject.toml").exists():
            return root
        return root  # root eksplisit dipercaya (dipakai test dengan tmp dir)
    cur = Path.cwd().resolve()
    for candidate in (cur, *cur.parents):
        f = candidate / "pyproject.toml"
        if f.exists():
            try:
                if 'name = "mais"' in f.read_text(encoding="utf-8"):
                    return candidate
            except OSError:
                continue
    raise RuntimeError(
        "MAIS_ROOT tidak ditemukan — set env MAIS_ROOT atau jalankan dari root proyek"
    )


_root_lock = threading.Lock()
_root_cache: Path | None = None


def project_root() -> Path:
    """Root proyek (cached per-proses)."""
    global _root_cache
    with _root_lock:
        if _root_cache is None:
            _root_cache = _project_root()
        return _root_cache


def set_project_root(root: Path) -> None:
    """Override root (dipakai test)."""
    global _root_cache
    with _root_lock:
        _root_cache = Path(root).resolve()


def _check(rel: str, allow_roots: list[str]) -> Path:
    """Validasi path relatif terhadap allowlist; kembalikan absolut (realpath)."""
    if not rel or "\x00" in rel:
        raise PathViolation(rel, "kosong/ilegal")
    name = os.path.basename(rel)
    if name in _FORBIDDEN_NAMES or name.startswith("*_api_key"):
        raise PathViolation(rel, "nama file terlarang (secret)")
    if rel.endswith(_FORBIDDEN_SUFFIX):
        raise PathViolation(rel, "file database tidak boleh diakses agen")
    root = project_root()
    abs_p = (root / rel).resolve(strict=False)
    real = Path(os.path.realpath(abs_p))  # ikuti symlink
    if real != abs_p and root not in real.parents and real != root:
        raise PathViolation(rel, f"symlink keluar jail: {real}")
    allowed = [(root / a).resolve() for a in allow_roots]
    if not any(real == a or a in real.parents for a in allowed):
        raise PathViolation(rel, "di luar allowlist")
    return real


def resolve_write(rel: str) -> Path:
    """Path absolut sah untuk PENULISAN agen."""
    return _check(rel, _WRITABLE)


def resolve_read(rel: str) -> Path:
    """Path absolut sah untuk PEMBACAAN agen."""
    return _check(rel, _READABLE)


def ensure_parent(path: Path) -> None:
    """Buat direktori parent bila belum ada."""
    path.parent.mkdir(parents=True, exist_ok=True)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Tulis file secara atomik (temp + os.replace) — tidak ada state setengah jadi."""
    ensure_parent(path)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Tulis file teks atomik."""
    atomic_write_bytes(path, text.encode(encoding))


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    """Hash sha256 file (streaming, RAM aman untuk file besar)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def purge_dir(dir_path: Path, max_age_s: float, now: float | None = None) -> int:
    """Hapus file di dir_path yang lebih tua dari max_age_s (E-MED-04/LOC-03).

    Return: jumlah file yang dihapus.
    """
    import time

    now = now if now is not None else time.time()
    removed = 0
    if not dir_path.exists():
        return 0
    for entry in dir_path.rglob("*"):
        if entry.is_file():
            try:
                if now - entry.stat().st_mtime > max_age_s:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def du_mb(path: Path) -> float:
    """Total ukuran direktori dalam MB (untuk kuota media)."""
    total = 0
    for entry in path.rglob("*"):
        try:
            if entry.is_file():
                total += entry.stat().st_size
        except OSError:
            continue
    return total / (1 << 20)


def copy_into_jail(src: Path, rel_dst: str) -> Path:
    """Salin file eksternal (mis. hasil unduhan) ke dalam jail; return path absolut."""
    dst = resolve_write(rel_dst)
    ensure_parent(dst)
    shutil.copyfile(src, dst)
    return dst
