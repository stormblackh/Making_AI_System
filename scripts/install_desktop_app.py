"""install_desktop_app — pasang MAIS Control Center ke menu aplikasi Linux (w7).

Menulis ``~/.local/share/applications/mais-control-center.desktop`` dengan
``Exec`` ABSOLUT ke entry point ``mais`` (venv aktif diprioritaskan) + ikon ke
``~/.local/share/icons/mais-control-center.svg`` — muncul di menu aplikasi
desktop (GNOME/KDE) dan launcher. Pemakaian:

    python -m scripts.install_desktop_app             # pasang
    python -m scripts.install_desktop_app --uninstall # lepas

Fungsi inti murni (``desktop_entry``/``locate_mais_bin``) diuji di
tests/unit/test_control_center.py tanpa menyentuh HOME asli.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

APP_ID = "mais-control-center"
TEMPLATE = Path(__file__).resolve().parents[1] / "deploy" / "desktop" / f"{APP_ID}.desktop"
ICON_SRC = Path(__file__).resolve().parents[1] / "ui" / "static" / "favicon.svg"


def locate_mais_bin() -> Path | None:
    """Cari executable ``mais``: venv saat ini → ~/.local/bin → PATH."""
    here = Path(sys.executable).resolve().parent / "mais"
    if here.is_file():
        return here
    local = Path.home() / ".local" / "bin" / "mais"
    if local.is_file():
        return local
    found = shutil.which("mais")
    return Path(found) if found else None


def desktop_entry(mais_bin: Path) -> str:
    """Isi .desktop final — Exec absolut + icon terpasang (murni, mudah diuji)."""
    text = TEMPLATE.read_text(encoding="utf-8")
    lines = []
    for line in text.splitlines():
        if line.startswith("Exec="):
            line = f"Exec={mais_bin} ui"
        elif line.startswith("Icon="):
            line = f"Icon={APP_ID}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def install(home: Path | None = None) -> list[Path]:
    """Pasang .desktop + ikon ke XDG dir milik ``home`` (default HOME asli)."""
    if not TEMPLATE.is_file():
        raise FileNotFoundError(f"template .desktop tidak ada: {TEMPLATE}")
    if not ICON_SRC.is_file():
        raise FileNotFoundError(f"ikon sumber tidak ada: {ICON_SRC}")
    mais_bin = locate_mais_bin()
    if mais_bin is None:
        raise FileNotFoundError(
            "entry point `mais` tidak ditemukan — aktifkan venv "
            "(pip install -e .) lalu jalankan lagi"
        )
    base = Path(home) if home is not None else Path.home()
    apps_dir = base / ".local" / "share" / "applications"
    icons_dir = base / ".local" / "share" / "icons"
    apps_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)
    desktop = apps_dir / f"{APP_ID}.desktop"
    icon = icons_dir / f"{APP_ID}.svg"
    desktop.write_text(desktop_entry(mais_bin), encoding="utf-8")
    shutil.copyfile(ICON_SRC, icon)
    os.chmod(desktop, 0o755)  # beberapa DE menandai executable
    return [desktop, icon]


def uninstall(home: Path | None = None) -> list[Path]:
    """Hapus .desktop + ikon; return daftar file yang benar-benar terhapus."""
    base = Path(home) if home is not None else Path.home()
    removed: list[Path] = []
    for path in (
        base / ".local" / "share" / "applications" / f"{APP_ID}.desktop",
        base / ".local" / "share" / "icons" / f"{APP_ID}.svg",
    ):
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def main(argv: list[str] | None = None) -> int:
    """Entry CLI: pasang / lepas entry menu desktop."""
    parser = argparse.ArgumentParser(prog="mais-install-desktop")
    parser.add_argument("--uninstall", action="store_true", help="lepas entry desktop")
    args = parser.parse_args(argv)
    if args.uninstall:
        removed = uninstall()
        print("dihapus:" if removed else "tidak ada yang terpasang")
        for path in removed:
            print(f"  - {path}")
        return 0
    try:
        written = install()
    except FileNotFoundError as exc:
        print(f"gagal: {exc}")
        return 1
    print("terpasang — cari \"MAIS Control Center\" di menu aplikasi:")
    for path in written:
        print(f"  + {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
