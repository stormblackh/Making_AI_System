"""reset_state — bersihkan seluruh state runtime MAIS (non-produksi).

Menghapus ISI direktori runtime + file DB: workspace/, state/mais.db*,
state/memory.db*, state/backups/, logs/, memory/session/, skills/_auto/.
Semua path diambil dari ``Settings`` (settings.path) — TIDAK ADA path
hardcode, sehingga root proyek palsu (MAIS_ROOT) ikut bersih dengan benar.

Guard keamanan: tanpa ``--yes`` skrip hanya mencetak PREVIEW lalu keluar
dengan kode 1; ``--keep-backups`` mempertahankan isi state/backups/.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

# CLI langsung (python scripts/reset_state.py): pastikan repo root di sys.path.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.config_loader import Settings, load_config  # noqa: E402

MB = 1 << 20


def _dir_targets(settings: Settings) -> list[tuple[str, Path]]:
    """Pasangan (label, direktori) yang ISINYA akan dihapus."""
    return [
        ("workspace/", settings.path(settings.paths.workspace)),
        ("state/backups/", settings.path(settings.paths.backups_dir)),
        ("logs/", settings.path(settings.paths.logs)),
        ("memory/session/", settings.path(settings.paths.memory_session)),
        ("skills/_auto/", settings.path(settings.skills.auto_dir)),
    ]


def _db_file_targets(settings: Settings) -> list[tuple[str, list[Path]]]:
    """File DB utama/vektor + sidecar WAL/SHM (glob nama + '*')."""
    out: list[tuple[str, list[Path]]] = []
    for label, rel in (
        ("state/mais.db*", settings.paths.state_db),
        ("state/memory.db*", settings.paths.memory_db),
    ):
        db_path = settings.path(rel)
        out.append((label, sorted(db_path.parent.glob(db_path.name + "*"))))
    return out


def _collect_files(root: Path) -> list[Path]:
    """Semua file/symlink di bawah root (tidak menghapus; untuk preview)."""
    if not root.exists():
        return []
    return [p for p in sorted(root.rglob("*")) if p.is_file() or p.is_symlink()]


def _clear_dir(dir_path: Path) -> tuple[int, int]:
    """Hapus ISI direktori (direktorinya tetap ada); return (file, bytes)."""
    files = _collect_files(dir_path)
    total = sum(_safe_size(p) for p in files)
    if dir_path.exists():
        for child in sorted(dir_path.iterdir()):
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                _safe_unlink(child)
    return len(files), total


def _safe_size(path: Path) -> int:
    """Ukuran file (0 bila hilang/tak terbaca)."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _safe_unlink(path: Path) -> None:
    """Hapus file/symlink, toleran hilang."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _unlink_files(paths: list[Path]) -> tuple[int, int]:
    """Hapus daftar file; return (file, bytes)."""
    total = sum(_safe_size(p) for p in paths)
    for p in paths:
        _safe_unlink(p)
    return len(paths), total


def _preview(settings: Settings, keep_backups: bool) -> list[tuple[str, int, int]]:
    """Ringkasan per target: (label, jumlah file, ukuran bytes) TANPA menghapus."""
    rows: list[tuple[str, int, int]] = []
    for label, db_files in _db_file_targets(settings):
        rows.append((label, len(db_files), sum(_safe_size(p) for p in db_files)))
    for label, dir_path in _dir_targets(settings):
        if keep_backups and label == "state/backups/":
            continue
        files = _collect_files(dir_path)
        rows.append((label, len(files), sum(_safe_size(p) for p in files)))
    return rows


def _print_rows(rows: list[tuple[str, int, int]]) -> None:
    """Cetak tabel ringkasan target ke stdout."""
    for label, n_files, size in rows:
        print(f"  {label:<18} {n_files:>5} file  {size / MB:>10.1f} MB")
    total_files = sum(r[1] for r in rows)
    total_bytes = sum(r[2] for r in rows)
    print(f"  {'TOTAL':<18} {total_files:>5} file  {total_bytes / MB:>10.1f} MB")


def main(argv: list[str] | None = None) -> int:
    """Entry point reset_state; return kode keluar proses."""
    parser = argparse.ArgumentParser(
        prog="reset_state",
        description="Hapus seluruh state runtime MAIS (preview dulu, --yes untuk eksekusi).",
    )
    parser.add_argument(
        "--yes", action="store_true", help="Benar-benar menghapus (tanpa ini: preview saja)."
    )
    parser.add_argument(
        "--keep-backups",
        action="store_true",
        help="Pertahankan isi state/backups/ (backup harian mais-*.db).",
    )
    args = parser.parse_args(argv)

    settings = load_config()
    print(f"Root proyek : {settings.root}")
    print(f"Mode        : {'EKSEKUSI' if args.yes else 'PREVIEW'}"
          f"{' (backups dipertahankan)' if args.keep_backups else ''}")
    rows = _preview(settings, keep_backups=args.keep_backups)
    _print_rows(rows)

    if not args.yes:
        print("\nBelum ada yang dihapus. Jalankan ulang dengan --yes untuk benar-benar "
              "menghapus isi runtime di atas.")
        return 1

    # Eksekusi: file DB dulu (hindari akses ke db yang masih dibuka), lalu isi direktori.
    for label, db_files in _db_file_targets(settings):
        n_files, size = _unlink_files(db_files)
        print(f"hapus {label:<16} {n_files} file ({size / MB:.1f} MB)")
    for label, dir_path in _dir_targets(settings):
        if args.keep_backups and label == "state/backups/":
            print(f"lewati {label:<15} (--keep-backups)")
            continue
        n_files, size = _clear_dir(dir_path)
        print(f"hapus {label:<16} {n_files} file ({size / MB:.1f} MB)")
    print("Selesai — seluruh state runtime bersih; direktori runtime tetap ada.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
