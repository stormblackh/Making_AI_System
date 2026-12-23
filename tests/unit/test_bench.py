"""Unit test tools/bench.py — simulate_hours + export_csv (offline, db fixture).

Simulasi hanya menysipkan data dummy ke db tmp + menjalankan EnduranceMonitor
hour_tick; tidak ada jaringan, tidak menyentuh state repo sungguhan.
"""

from __future__ import annotations

from tools.bench import export_csv, simulate_hours


async def test_simulate_hours_6_jam(settings, db, events, tmp_root):
    rows = await simulate_hours(settings, db, events, hours=6)
    assert len(rows) == 6
    # urutan kronologis (line chart siap pakai)
    assert [r["hour"] for r in rows] == sorted(r["hour"] for r in rows)
    # llm_calls dummy teragregasi benar: jumlah baris == total_calls snapshot
    total = db.query_one("SELECT COUNT(*) AS c FROM llm_calls")["c"]
    assert total > 0
    assert sum(int(r["total_calls"]) for r in rows) == total
    # kolom per jam lengkap (metrics_hourly + wal_size_mb dari Path stat)
    for row in rows:
        assert {
            "hour",
            "rpm_avg",
            "total_calls",
            "calls_429",
            "tokens_in",
            "tokens_out",
            "disk_free_mb",
            "ram_free_mb",
            "wal_size_mb",
        } <= set(row)


async def test_simulate_hours_start_ts_eksplisit(settings, db, events):
    rows = await simulate_hours(
        settings, db, events, hours=3, start_ts="2026-01-01T05:30:00.000Z"
    )
    assert [r["hour"] for r in rows] == [
        "2026-01-01T03:00:00",
        "2026-01-01T04:00:00",
        "2026-01-01T05:00:00",
    ]


async def test_simulate_hours_hours_tak_valid(settings, db, events):
    try:
        await simulate_hours(settings, db, events, hours=0)
    except ValueError as exc:
        assert "hours" in str(exc)
    else:
        raise AssertionError("hours=0 harus raise ValueError")


async def test_export_csv_dari_simulasi(settings, db, events, tmp_root):
    rows = await simulate_hours(settings, db, events, hours=6)
    out = export_csv(rows, "logs/report")
    assert out.parent == tmp_root / "logs" / "report"
    assert out.name.startswith("soak_") and out.name.endswith(".csv")
    lines = out.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 + 6  # header + 6 baris data
    assert lines[0].startswith("hour,")
    for kolom in ("total_calls", "calls_429", "wal_size_mb", "ram_free_mb"):
        assert kolom in lines[0]
    # baris data memuat kunci jam simulasi (bukan jam nyata lain)
    assert rows[0]["hour"] in lines[1]


def test_export_csv_nama_file_eksplisit(tmp_root):
    out = export_csv([{"hour": "2026-01-01T00:00:00", "total_calls": 1}], "logs/report/x.csv")
    assert out.name == "x.csv"
    assert out.exists()
