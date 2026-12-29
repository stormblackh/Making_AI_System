"""app_window — buka Control Center sebagai JENDELA APP desktop (w7).

Dipakai ``cmd_ui``: mencari browser berbasis Chromium/Chromium-Embedded dan
meluncurkan mode ``--app`` (jendela tanpa baris URL — terasa aplikasi native,
pola Antigravity/VSCode), fallback ``webbrowser`` biasa bila tidak ada.

Modul murni stdlib + TIDAK mengimpor ``core.*`` supaya ringan diimpor CLI.
"""

from __future__ import annotations

import shutil
import subprocess
import webbrowser

# Kandidat browser app-mode (urutan preferensi; mana pun yang ada di PATH).
APP_BROWSER_CANDIDATES: tuple[str, ...] = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "brave-browser",
    "microsoft-edge",
    "microsoft-edge-stable",
    "vivaldi-stable",
    "vivaldi",
)

_WINDOW_SIZE = "1440,920"
_WM_CLASS = "mais-control-center"


def find_app_browser() -> str | None:
    """Browser app-mode pertama yang ditemukan di PATH; None bila tak ada."""
    for name in APP_BROWSER_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    return None


def app_window_command(browser: str, url: str) -> list[str]:
    """Argv peluncuran jendela app (murni — mudah diuji tanpa menjalankan)."""
    return [
        browser,
        f"--app={url}",
        f"--window-size={_WINDOW_SIZE}",
        f"--class={_WM_CLASS}",
        "--no-first-run",
        "--no-default-browser-check",
    ]


def open_app_window(url: str) -> bool:
    """Buka jendela app; True bila mode --app, False bila fallback browser.

    Proses browser dibiarkan hidup (Popen tanpa wait) — umurnya milik sesi
    desktop, bukan proses ``mais ui``.
    """
    browser = find_app_browser()
    if browser is not None:
        subprocess.Popen(
            app_window_command(browser, url),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    return webbrowser.open(url)


__all__ = ["APP_BROWSER_CANDIDATES", "app_window_command", "find_app_browser",
           "open_app_window"]
