#!/usr/bin/env bash
# setup_env.sh — siapkan lingkungan dev MAIS (ROADMAP §2 scripts/).
#
# Yang dilakukan:
#   1. python3 -m venv .venv
#   2. .venv/bin/pip install -U pip
#   3. pip install -e ".[dev,assets,tts,ui]"
#   4. cp -n config/keys.env.example config/keys.env  (tidak menimpa)
#   5. chmod 600 config/keys.env
#
# Jalankan dari mana saja — skrip otomatis pindah ke root repo.
set -euo pipefail
cd "$(dirname "$0")/.."

command -v python3 >/dev/null 2>&1 || {
    echo "ERROR: python3 tidak ditemukan di PATH." >&2
    exit 1
}

pyver="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
echo "Python terdeteksi: ${pyver} (butuh >= 3.11)"

echo "==> Membuat virtualenv .venv ..."
python3 -m venv .venv

echo "==> Upgrade pip ..."
.venv/bin/pip install -U pip

echo "==> Install dependensi (base + dev,assets,tts,ui) ..."
.venv/bin/pip install -e ".[dev,assets,tts,ui]"

echo "==> Salin template kunci API (tidak menimpa bila sudah ada) ..."
cp -n config/keys.env.example config/keys.env || true
chmod 600 config/keys.env

cat <<'RINGKASAN'

Ringkasan setup:
  - virtualenv     : .venv
  - entry point    : .venv/bin/mais  (plan | run | resume | status | report | probe)
  - test           : .venv/bin/python -m pytest tests/unit -q
  - lint           : .venv/bin/ruff check core assets mcp tools scripts ui tests
  - dashboard      : .venv/bin/streamlit run ui/dashboard.py
  - watchdog       : python scripts/watchdog_main.py --heartbeat <file> --command "mais run latest"

PERINGATAN:
  config/keys.env masih TEMPLATE — isi dengan kunci asli sebelum menjalankan misi:
    NIM_KEY_1 .. NIM_KEY_5        (NVIDIA NIM)
    POLLINATIONS_API_KEY          (Pollinations 2D image)
  File ini sensitif (chmod 600), gitignored, dan TIDAK PERNAH boleh di-commit.
RINGKASAN
