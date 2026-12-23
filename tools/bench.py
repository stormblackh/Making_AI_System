"""bench — soak exporter: simulasi jam-an + ekspor CSV metrik (ROADMAP Fase 6).

``simulate_hours()`` menysipkan baris ``llm_calls`` dummy per jam (data
soak palsu, deterministik), menjalankan ``EnduranceMonitor.hour_tick`` per
jam (metrik + WAL + backup + decay + cek jendela sesi), lalu mengumpulkan
snapshot ``MetricsHourly`` sebagai baris kronologis + ukuran WAL per jam.

``export_csv()`` menulis baris tersebut ke ``logs/report/soak_<ts>.csv``
via PathJail (resolve_write + atomic write).

CLI manual (db TERISOLASI di direktori tmp — tidak menyentuh state asli):
    python tools/bench.py --hours 12 --export
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import sys
import tempfile
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# CLI langsung (python tools/bench.py): pastikan repo root ada di sys.path
# SEBELUM impor modul core/* (pytest/`python -m` sudah menyetelnya sendiri).
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import core.paths as paths_mod  # noqa: E402
from core.config_loader import Settings, load_config  # noqa: E402
from core.endurance_monitor import EnduranceMonitor  # noqa: E402
from core.ids import parse_iso, ulid  # noqa: E402
from core.state.db import Database  # noqa: E402
from core.state.events_repo import EventsRepo  # noqa: E402

REPO_ROOT = Path(_REPO_ROOT)
MB = 1 << 20

# Kolom CSV soak (urutan tetap supaya laporan antar-run bisa di-diff).
_CSV_COLUMNS = [
    "hour",
    "rpm_avg",
    "total_calls",
    "calls_429",
    "tokens_in",
    "tokens_out",
    "tasks_done",
    "tasks_dlq",
    "media_generated",
    "wal_size_mb",
    "disk_free_mb",
    "ram_free_mb",
]

# Bentuk data dummy (model/key tiruan — bukan ID model operasional).
_BENCH_MODEL = "bench/dummy-chat"
_BENCH_KEYS = 5


def _iso_z(dt: datetime) -> str:
    """Format datetime UTC menjadi ISO ala now_iso (akhiran 'Z')."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _calls_for_hour(i: int) -> int:
    """Jumlah panggilan dummy per jam (pola deterministik berputar)."""
    return 12 + (i % 5) * 3


def _insert_dummy_calls(db: Database, hour_start: datetime, n_calls: int) -> None:
    """Sisipkan n baris llm_calls dummy dengan started_at di jam hour_start."""
    for j in range(n_calls):
        started = hour_start + timedelta(minutes=1 + (j * 59) // max(n_calls, 1))
        status = 429 if j % 6 == 5 else 200
        db.execute(
            "INSERT INTO llm_calls(id, task_id, mission_id, key_idx, model, family,"
            " prompt_tokens, output_tokens, http_status, error_code, latency_ms,"
            " attempt, started_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ulid(),
                None,
                None,
                1 + (j % _BENCH_KEYS),
                _BENCH_MODEL,
                "chat",
                100 + j,
                30 + (j % 7),
                status,
                str(status) if status != 200 else None,
                40 + (j % 11) * 5,
                1,
                _iso_z(started),
                _iso_z(started + timedelta(milliseconds=300)),
            ),
        )


def _wal_mb(db: Database) -> float:
    """Ukuran file WAL (-wal) db dalam MB; 0 bila belum ada."""
    wal = Path(str(db.db_path) + "-wal")
    try:
        return wal.stat().st_size / MB
    except OSError:
        return 0.0


async def simulate_hours(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    *,
    hours: int = 24,
    start_ts: str | None = None,
) -> list[dict[str, Any]]:
    """Simulasikan `hours` jam soak; return baris metrics_hourly kronologis.

    Jendela simulasi berakhir pada jam milik `start_ts` (default: jam sekarang),
    sehingga baris jam terakhir selalu terisi data. Setiap baris diperkaya
    kolom tambahan `wal_size_mb` (ukuran WAL setelah hour_tick).
    """
    if hours < 1:
        raise ValueError(f"hours harus >= 1, dapat {hours}")
    monitor = EnduranceMonitor(settings, db, events)
    metrics = monitor.metrics

    base = parse_iso(start_ts) if start_ts else datetime.now(UTC)
    first_hour = base.replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=hours - 1
    )
    session_started_iso = _iso_z(first_hour)

    hour_keys: list[str] = []
    wal_sizes: list[float] = []
    for i in range(hours):
        hour_start = first_hour + timedelta(hours=i)
        hour_keys.append(hour_start.strftime("%Y-%m-%dT%H:%M:%S"))
        _insert_dummy_calls(db, hour_start, _calls_for_hour(i))
        # Agregasi jam SIMULASI (bukan jam nyata) -> baris metrics_hourly.
        await asyncio.to_thread(metrics.record, ts=hour_keys[-1])
        # Detak maintenance jam-an penuh (WAL, backup, decay, cek jendela sesi).
        await monitor.hour_tick(session_started_iso=session_started_iso)
        wal_sizes.append(await asyncio.to_thread(_wal_mb, db))

    # Snapshot dikumpulkan lalu disejajarkan ke jendela simulasi (mencegah
    # baris jam-nyata ikut terbawa bila jam dinding berganti di tengah proses).
    snapshot = await asyncio.to_thread(metrics.snapshot, hours + 1)
    by_hour = {row["hour"]: row for row in snapshot}
    rows: list[dict[str, Any]] = []
    for key, wal in zip(hour_keys, wal_sizes, strict=True):
        row = by_hour.get(key)
        if row is None:
            row = await db.aquery_one(
                "SELECT * FROM metrics_hourly WHERE hour=?", (key,)
            )
        assert row is not None, f"baris metrics_hourly {key} harus sudah tertulis"
        row["wal_size_mb"] = round(wal, 3)
        rows.append(row)
    return rows


def export_csv(rows: Iterable[dict[str, Any]], out_rel: str) -> Path:
    """Tulis baris soak ke CSV via PathJail; return path absolut file.

    `out_rel` berakhiran '.csv' dipakai apa adanya; selain itu dianggap
    direktori tujuan dan diberi nama file `soak_<stempel>.csv`.
    """
    if out_rel.endswith(".csv"):
        target_rel = out_rel
    else:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        target_rel = f"{out_rel.rstrip('/')}/soak_{stamp}.csv"
    target = paths_mod.resolve_write(target_rel)  # PathViolation -> fail-fast
    buf = io.StringIO()
    writer = csv.DictWriter(
        buf, fieldnames=_CSV_COLUMNS, extrasaction="ignore", restval=""
    )
    writer.writeheader()
    writer.writerows(rows)
    paths_mod.atomic_write_text(target, buf.getvalue())
    return target


def _make_tmp_root(db_arg: str | None) -> tuple[Path, Path]:
    """Root proyek terisolasi (tempfile) + path db state di dalamnya."""
    root = Path(tempfile.mkdtemp(prefix="mais_bench_"))
    for sub in (
        "config",
        "state",
        "state/backups",
        "workspace/code",
        "workspace/temp",
        "memory",
        "memory/session",
        "logs",
        "logs/report",
        "skills",
        "skills/_auto",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)
    paths_mod.set_project_root(root)
    if db_arg:
        db_path = Path(db_arg)
        db_path = db_path if db_path.is_absolute() else root / db_arg
    else:
        db_path = root / "state" / "mais.db"
    return root, db_path


def main(argv: list[str] | None = None) -> int:
    """Jalankan soak simulasi pada db tmp; print ringkasan (+ ekspor CSV)."""
    parser = argparse.ArgumentParser(
        prog="bench", description="Soak exporter simulasi jam-an MAIS (data dummy, offline)."
    )
    parser.add_argument("--hours", type=int, default=24, help="Jumlah jam disimulasikan.")
    parser.add_argument(
        "--export", action="store_true", help="Ekspor CSV ke logs/report/soak_<ts>.csv."
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path db state (default: root tmp state/mais.db; relatif terhadap root tmp).",
    )
    args = parser.parse_args(argv)

    root, db_path = _make_tmp_root(args.db)
    settings = load_config(REPO_ROOT / "config" / "swarm_config.yaml", root=root)
    db = Database(db_path, migrations_dir=REPO_ROOT / "core" / "state" / "migrations")
    events = EventsRepo(db)
    try:
        rows = asyncio.run(simulate_hours(settings, db, events, hours=args.hours))
    finally:
        db.close()

    total_calls = sum(int(r["total_calls"] or 0) for r in rows)
    calls_429 = sum(int(r["calls_429"] or 0) for r in rows)
    tokens_out = sum(int(r["tokens_out"] or 0) for r in rows)
    print(f"root tmp   : {root}")
    print(f"db         : {db_path}")
    print(f"jam        : {len(rows)} baris metrics_hourly (kronologis)")
    print(f"llm_calls  : total={total_calls} 429={calls_429} tokens_out={tokens_out}")
    if args.export:
        out = export_csv(rows, "logs/report")
        print(f"CSV        : {out}")
    print(
        json.dumps(
            {"hours": len(rows), "total_calls": total_calls, "calls_429": calls_429},
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
