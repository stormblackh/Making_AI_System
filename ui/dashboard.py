"""dashboard — UI Streamlit decoupled MAIS (ROADMAP §2 ui/, README "Dashboard").

Dashboard HANYA MEMBACA state (sqlite read-only) — tidak pernah menulis DB,
tidak menjadi jalur runtime swarm. Jalankan dengan:

    streamlit run ui/dashboard.py

Struktur: seluruh akses DB dibungkus ``load_frames()`` yang MURNI (tanpa
streamlit, testable tanpa dependensi UI); streamlit hanya dipakai di body
utama untuk merender frame-frame tersebut.
"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

# `streamlit run ui/dashboard.py` menambah dir skrip (ui/), BUKAN repo root,
# ke sys.path — bootstrap ini membuat impor core.* selalu berhasil.
# Catatan: streamlit sengaja TIDAK diimpor di level modul supaya
# `load_frames()` tetap bisa diuji tanpa streamlit terpasang.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from core.config_loader import load_config  # noqa: E402

# Konstanta teknis UI murni.
_PLAN_TIMEOUT_S = 600  # batas keras subprocess `mais plan` dari form
_GALLERY_MAX = 12  # maksimum gambar PNG per render galeri
_EVENTS_SHOWN = 20  # jumlah event terakhir yang ditampilkan
_METRICS_HOURS = 48  # rentang baris metrics_hourly untuk line chart
_SELECT_ALL = "(semua)"  # opsi filter sidebar


def load_frames(db_path: Path | str) -> dict[str, Any]:
    """Baca seluruh data dashboard dari sqlite (MURNI, tanpa streamlit).

    Return: {"missions": [...], "node_state_totals": {state: n},
    "key_pool": [...], "events": [...], "metrics": [...]}.

    Koneksi normal (bukan URI mode=ro) karena SQLite read-only murni bisa
    gagal memulihkan WAL saat tidak ada writer aktif — namun fungsi ini
    TIDAK PERNAH menulis apa pun. DB belum ada / skema belum siap -> frame
    kosong (dashboard tetap tampil, bukan crash).
    """
    empty: dict[str, Any] = {
        "missions": [],
        "node_state_totals": {},
        "key_pool": [],
        "events": [],
        "metrics": [],
    }
    path = Path(db_path)
    if not path.exists():
        return empty
    try:
        conn = sqlite3.connect(path)
    except sqlite3.Error:
        return empty
    conn.row_factory = sqlite3.Row
    try:
        missions = [
            dict(r)
            for r in conn.execute(
                "SELECT id, status, created_at, substr(raw_input, 1, 100) AS goal,"
                " budget_tokens, spent_tokens, session_id"
                " FROM missions ORDER BY created_at DESC, id DESC"
            )
        ]
        counts = [
            dict(r)
            for r in conn.execute(
                "SELECT mission_id, state, COUNT(*) AS n"
                " FROM dag_nodes GROUP BY mission_id, state"
            )
        ]
    except sqlite3.Error:
        conn.close()
        return empty
    per_mission: dict[str, dict[str, int]] = {}
    totals: dict[str, int] = {}
    for row in counts:
        per_mission.setdefault(str(row["mission_id"]), {})[str(row["state"])] = int(row["n"])
        state = str(row["state"])
        totals[state] = totals.get(state, 0) + int(row["n"])
    for m in missions:
        m["node_counts"] = per_mission.get(str(m["id"]), {})
        m["node_total"] = sum(m["node_counts"].values())
    try:
        key_pool = [
            dict(r)
            for r in conn.execute(
                "SELECT key_idx, status, capacity_rpm, last_used_at, last_429_at,"
                " consecutive_429 FROM key_pool_state ORDER BY key_idx ASC"
            )
        ]
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT ts, kind, severity, payload FROM events"
                f" ORDER BY ts DESC, id DESC LIMIT {_EVENTS_SHOWN}"
            )
        ]
        metrics = [
            dict(r)
            for r in conn.execute(
                "SELECT hour, rpm_avg, total_calls, calls_429, tokens_in, tokens_out,"
                " tasks_done, tasks_dlq, media_generated, disk_free_mb, ram_free_mb"
                f" FROM metrics_hourly ORDER BY hour ASC LIMIT {_METRICS_HOURS}"
            )
        ]
    except sqlite3.Error:
        conn.close()
        return empty
    conn.close()
    return {
        "missions": missions,
        "node_state_totals": totals,
        "key_pool": key_pool,
        "events": events,
        "metrics": metrics,
    }


def _gallery_pngs(images_dir: Path) -> list[Path]:
    """Daftar PNG artifact terbaru (terurut nama) untuk galeri."""
    if not images_dir.is_dir():
        return []
    return sorted(images_dir.glob("*.png"), reverse=True)[:_GALLERY_MAX]


def _run_plan(goal: str) -> str:
    """Jalankan `mais plan <goal>` sebagai proses baru; kembalikan output."""
    if shutil.which("mais") is None:
        return (
            "ERROR: entry point `mais` tidak ditemukan di PATH "
            "(aktifkan .venv: pip install -e .)."
        )
    try:
        proc = subprocess.run(
            ["mais", "plan", goal],
            capture_output=True,
            text=True,
            timeout=_PLAN_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"ERROR: `mais plan` melewati batas {_PLAN_TIMEOUT_S:g} s."
    output = proc.stdout.strip()
    if proc.returncode != 0:
        output += f"\n[exit={proc.returncode}] " + proc.stderr.strip()[-500:]
    return output or "(tidak ada output)"


def main() -> None:
    """Body utama dashboard — seluruh streamlit render ada di sini."""
    import streamlit as st

    st.set_page_config(page_title="MAIS Dashboard", layout="wide")
    st.title("MAIS Dashboard")

    settings = load_config()
    db_path = settings.path(settings.paths.state_db)
    frames = load_frames(db_path)
    missions: list[dict[str, Any]] = frames["missions"]

    # Sidebar: pilih run/misi (filter seluruh section di bawah).
    selected = st.sidebar.selectbox(
        "Mission / run",
        [_SELECT_ALL] + [str(m["id"]) for m in missions],
        help="Filter section Misi & Node state ke satu misi.",
    )
    st.sidebar.caption(f"DB: {db_path}")

    # (a) Tabel misi + hitungan node per state (query SQL read-only).
    st.subheader("Misi")
    shown = missions if selected == _SELECT_ALL else [
        m for m in missions if str(m["id"]) == selected
    ]
    st.dataframe(shown, use_container_width=True)

    # (b) Bar chart node state (total global atau misi terpilih).
    st.subheader("Node state")
    if selected == _SELECT_ALL:
        totals: dict[str, int] = frames["node_state_totals"]
    else:
        totals = shown[0]["node_counts"] if shown else {}
    st.bar_chart(totals)

    # (c) Snapshot key pool (tanpa nilai key — hanya key_idx, CONVENTIONS §4.10).
    st.subheader("Key pool")
    st.dataframe(frames["key_pool"], use_container_width=True)

    # (d) 20 event terakhir.
    st.subheader(f"{_EVENTS_SHOWN} event terakhir")
    st.dataframe(frames["events"], use_container_width=True)

    # (e) Galeri artifact PNG dari workspace/assets/images.
    st.subheader("Galeri artifact PNG")
    images_dir = settings.path(settings.paths.workspace) / "assets" / "images"
    pngs = _gallery_pngs(images_dir)
    if pngs:
        st.image([str(p) for p in pngs], caption=[p.name for p in pngs], width=280)
    else:
        st.info(f"Belum ada PNG di {images_dir}")

    # (f) Form kirim misi baru -> subprocess "mais plan <teks>".
    st.subheader("Kirim misi baru")
    with st.form("new_mission"):
        goal = st.text_input("Misi (teks bebas)", placeholder="mis. CLI CSV->chart + test")
        submitted = st.form_submit_button("mais plan")
    if submitted:
        if not goal.strip():
            st.warning("Teks misi kosong.")
        else:
            with st.spinner("menjalankan `mais plan` ..."):
                output = _run_plan(goal.strip())
            st.code(output, language="text")

    # (g) Line chart metrics_hourly.
    st.subheader("Metrics per jam")
    metrics: list[dict[str, Any]] = frames["metrics"]
    if metrics:
        chart = {
            k: [r[k] for r in metrics]
            for k in ("hour", "rpm_avg", "total_calls", "calls_429", "tokens_out")
        }
        st.line_chart(chart, x="hour", y=["total_calls", "calls_429", "rpm_avg"])
        st.dataframe(metrics, use_container_width=True)
    else:
        st.info("Belum ada baris metrics_hourly.")


if __name__ == "__main__":
    main()
