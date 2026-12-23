#!/usr/bin/env bash
# tools/preflight.sh — bootstrap & preflight MAIS (ROADMAP Fase 0).
#
# Cek lingkungan sebelum menjalankan MAIS pertama kali:
#   - FATAL : python3 >= 3.11, ffmpeg ada, config/swarm_config.yaml ada;
#   - WARN  : disk bebas >= 20 GB dan RAM >= 8 GB (ambang ROADMAP Fase 0) —
#             dilaporkan sebagai WARN bila kurang supaya container dev kecil
#             tetap bisa menjalankan suite offline; hardware target produksi
#             wajib memenuhi ambang ini (lihat catatan di ringkasan);
#   - WARN  : config/keys.env belum ada (sarankan salin template), DNS/TCP
#             endpoint NIM + Pollinations gagal (offline dev diizinkan),
#             edge-tts / blender belum terpasang (opsional);
#   - mkdir -p direktori runtime (idempoten): workspace/{code,assets/*,temp},
#     state/backups, memory/session, logs/report, skills/_auto.
#
# Exit 0 bila SEMUA cek fatal lolos; selain itu exit 1.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

DISK_MIN_KB=$((20 * 1024 * 1024))  # 20 GB (ROADMAP Fase 0)
RAM_MIN_KB=$((8 * 1024 * 1024))    # 8 GB (ROADMAP Fase 0)

fatal_count=0

ok()   { printf '[OK]   %s\n' "$1"; }
warn() { printf '[WARN] %s\n' "$1"; }
fail() { printf '[FAIL] %s\n' "$1"; fatal_count=$((fatal_count + 1)); }

echo "== MAIS preflight — root: $ROOT =="

# --- python3 >= 3.11 (parse minor) ------------------------------------------
if command -v python3 >/dev/null 2>&1; then
    py_version="$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
    py_major="${py_version%%.*}"
    py_minor="${py_version#*.}"
    if [ "$py_major" -eq 3 ] && [ "$py_minor" -ge 11 ]; then
        ok "python3 ${py_version} (>= 3.11)"
    else
        fail "python3 ${py_version} di bawah syarat 3.11"
    fi
else
    fail "python3 tidak ditemukan di PATH"
fi

# --- ffmpeg (wajib encode video/audio; versi opsional) ----------------------
if command -v ffmpeg >/dev/null 2>&1; then
    ff_version="$(ffmpeg -version 2>/dev/null | head -n 1 || true)"
    ok "ffmpeg tersedia${ff_version:+ — ${ff_version}}"
else
    fail "ffmpeg tidak ditemukan (wajib untuk encode video/audio)"
fi

# --- disk bebas >= 20 GB ------------------------------------------------------
disk_kb="$(df -Pk "$ROOT" | awk 'NR==2 {print $4}')"
if [ -n "${disk_kb:-}" ] && [ "$disk_kb" -ge "$DISK_MIN_KB" ]; then
    ok "disk bebas $((disk_kb / 1024 / 1024)) GB (>= 20 GB)"
else
    warn "disk bebas $(( ${disk_kb:-0} / 1024 / 1024 )) GB — di bawah ambang 20 GB (ROADMAP Fase 0)"
fi

# --- RAM >= 8 GB (fallback: /proc/meminfo tidak ada → skip) ------------------
if [ -r /proc/meminfo ]; then
    ram_kb="$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo)"
    if [ -n "${ram_kb:-}" ] && [ "$ram_kb" -ge "$RAM_MIN_KB" ]; then
        ok "RAM total $((ram_kb / 1024 / 1024)) GB (>= 8 GB)"
    else
        warn "RAM total $(( ${ram_kb:-0} / 1024 / 1024 )) GB — di bawah ambang 8 GB (ROADMAP Fase 0)"
    fi
else
    warn "/proc/meminfo tidak terbaca — cek RAM dilewati (fallback skip)"
fi

# --- edge-tts / blender (opsional, status saja) -------------------------------
if command -v edge-tts >/dev/null 2>&1; then
    ok "edge-tts tersedia (TTS neural lokal)"
else
    warn "edge-tts tidak ditemukan (opsional — pip install 'mais[tts]')"
fi
if command -v blender >/dev/null 2>&1; then
    ok "blender tersedia (pabrik aset 3D/video)"
else
    warn "blender tidak ditemukan (opsional — jalur asset_3d/asset_video butuh MCP)"
fi

# --- direktori runtime (mkdir -p idempoten) ----------------------------------
for dir in \
    workspace/code \
    workspace/assets/images \
    workspace/assets/models \
    workspace/assets/video \
    workspace/assets/audio \
    workspace/temp \
    state/backups \
    memory/session \
    logs/report \
    skills/_auto
do
    mkdir -p "$ROOT/$dir"
done
ok "direktori runtime siap (workspace/ state/ memory/ logs/ skills/_auto)"

# --- konfigurasi --------------------------------------------------------------
if [ -f "$ROOT/config/swarm_config.yaml" ]; then
    ok "config/swarm_config.yaml ada"
else
    fail "config/swarm_config.yaml tidak ditemukan"
fi

if [ -f "$ROOT/config/keys.env" ]; then
    ok "config/keys.env ada"
else
    warn "config/keys.env belum ada — salin template: cp config/keys.env.example config/keys.env lalu isi NIM_KEY_1..5"
fi

# --- DNS/TCP endpoint (kegagalan = WARN; offline dev diizinkan) ---------------
for host in integrate.api.nvidia.com gen.pollinations.ai; do
    if getent hosts "$host" >/dev/null 2>&1; then
        ok "DNS/TCP $host terresolusi"
    else
        warn "DNS/TCP $host tidak terresolusi (offline dev diizinkan)"
    fi
done

# --- ringkasan -----------------------------------------------------------------
echo
if [ "$fatal_count" -eq 0 ]; then
    echo "PREFLIGHT OK — semua cek fatal lolos; MAIS siap dipakai."
    exit 0
fi
echo "PREFLIGHT FAIL — ${fatal_count} cek fatal gagal."
exit 1
