"""Test unit core/observability — TraceRecorder, MetricsHourly, DailyReport.

Semua offline: baris llm_calls/missions/events ditanam langsung via
Database.execute (meniru pencatatan engine), tanpa HTTP dan tanpa file di
luar tmp_root.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from core.config_loader import Settings
from core.ids import new_id
from core.observability.metrics_hourly import MetricsHourly
from core.observability.report import DailyReport
from core.observability.trace_recorder import TraceRecorder
from core.state.db import Database
from core.state.events_repo import EventsRepo

# "Sekarang" tetap untuk laporan — jendela 24 jam: 2026-01-14T23:59 .. 2026-01-15T23:59.
NOW = "2026-01-15T23:59:00.000Z"


def _insert_call(
    db: Database,
    *,
    ts: str,
    status: int = 200,
    prompt_tokens: int = 100,
    output_tokens: int = 50,
    latency_ms: int = 120,
) -> None:
    """Tanam satu baris llm_calls (meniru pencatatan oleh NimEngine)."""
    db.execute(
        """INSERT INTO llm_calls
               (id, task_id, mission_id, key_idx, model, family, prompt_tokens,
                output_tokens, http_status, error_code, latency_ms, attempt,
                started_at, finished_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            new_id("call_"),
            None,
            None,
            1,
            "test-model",
            "chat",
            prompt_tokens,
            output_tokens,
            status,
            None,
            latency_ms,
            0,
            ts,
            ts,
        ),
    )


def _seed_report_data(db: Database) -> None:
    """Data agregat untuk DailyReport: misi, node, calls, events, pool, cache, skill."""
    db.execute(
        """INSERT INTO missions(id, raw_input, mission_spec, status, budget_tokens,
               created_at, session_id) VALUES(?,?,?,?,?,?,?)""",
        ("m_1", "buat game demo", "{}", "running", 1000,
         "2026-01-15T08:00:00.000Z", "run_1"),
    )
    db.execute(
        """INSERT INTO missions(id, raw_input, mission_spec, status, budget_tokens,
               created_at, session_id) VALUES(?,?,?,?,?,?,?)""",
        ("m_2", "riset pasar", "{}", "completed", 500,
         "2026-01-15T09:00:00.000Z", "run_1"),
    )
    db.execute(
        """INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,
               state, attempt, est_cost, debate_depth, version, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("n_1", "m_1", "code", "tulis modul", "[]", "passed", 1, "{}", 0, 1,
         "2026-01-15T08:10:00.000Z", "2026-01-15T09:00:00.000Z"),
    )
    db.execute(
        """INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,
               state, attempt, est_cost, debate_depth, version, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("n_2", "m_1", "asset_2d", "render hero", "[]", "failed", 2, "{}", 0, 3,
         "2026-01-15T08:11:00.000Z", "2026-01-15T10:00:00.000Z"),
    )
    _insert_call(db, ts="2026-01-15T10:05:00.000Z", status=429,
                 prompt_tokens=0, output_tokens=0, latency_ms=5)
    _insert_call(db, ts="2026-01-15T11:05:00.000Z", status=200, latency_ms=100)
    _insert_call(db, ts="2026-01-15T12:05:00.000Z", status=200, latency_ms=300)
    # Di luar jendela 24 jam — tidak boleh ikut terhitung.
    _insert_call(db, ts="2026-01-10T10:00:00.000Z", status=200,
                 prompt_tokens=999, output_tokens=999, latency_ms=999)
    db.execute(
        "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
        ("e_1", "2026-01-15T09:00:00.000Z", "rate_storm", "warn", "{}"),
    )
    db.execute(
        "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
        ("e_2", "2026-01-15T09:30:00.000Z", "node_transition", "info", "{}"),
    )
    db.execute(
        "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
        ("e_3", "2026-01-10T09:00:00.000Z", "lama", "info", "{}"),
    )
    db.execute(
        """INSERT INTO key_pool_state(key_idx, status, capacity_rpm, last_used_at,
               last_429_at, consecutive_429) VALUES(?,?,?,?,?,?)""",
        (1, "active", 38, "2026-01-15T12:00:00.000Z", None, 0),
    )
    db.execute(
        """INSERT INTO key_pool_state(key_idx, status, capacity_rpm, last_used_at,
               last_429_at, consecutive_429) VALUES(?,?,?,?,?,?)""",
        (2, "cooldown", 20, "2026-01-15T11:00:00.000Z", "2026-01-15T11:00:00.000Z", 2),
    )
    db.execute(
        """INSERT INTO semantic_cache(cache_key, model, response, prompt_hash, hits,
               created_at, expires_at) VALUES(?,?,?,?,?,?,?)""",
        ("k1", "test-model", "{}", "h1", 3,
         "2026-01-15T09:00:00.000Z", "2026-01-16T09:00:00.000Z"),
    )
    db.execute(
        """INSERT INTO skills_registry(name, path, description, version, origin,
               status, usage_count, success_rate, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        ("skill-a", "skills/a/SKILL.md", "deskripsi a", "0.1.0", "authored",
         "active", 7, 0.9, "2026-01-15T09:00:00.000Z"),
    )
    db.execute(
        """INSERT INTO retries(id, task_id, attempt, reason, action, detail, created_at)
           VALUES(?,?,?,?,?,?,?)""",
        ("r_1", "t_1", 1, "E-API-03", "repair_pass", None, "2026-01-15T09:30:00.000Z"),
    )


# ------------------------------------------------------------------ TraceRecorder

def test_span_start_end_duration(db: Database) -> None:
    rec = TraceRecorder(db)
    span_id = rec.start_span("llm.chat", "worker", attributes={"model": "m1"})
    assert span_id.startswith("span_")
    time.sleep(0.01)  # pastikan jam maju minimal 1 ms
    duration = rec.end_span(span_id, attributes={"attempt": 1})
    assert duration is not None and duration > 0
    row = db.query_one("SELECT * FROM distributed_traces WHERE span_id=?", (span_id,))
    assert row is not None
    assert row["trace_id"].startswith("trace_")
    assert row["status"] == "ok"
    assert row["end_time"] is not None
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert json.loads(row["attributes"]) == {"model": "m1", "attempt": 1}


def test_nested_span_and_trace_tree(db: Database) -> None:
    rec = TraceRecorder(db)
    root = rec.start_span("mission.run", "orchestrator")
    trace_id = db.query_one(
        "SELECT trace_id FROM distributed_traces WHERE span_id=?", (root,)
    )["trace_id"]
    child = rec.start_span(
        "node.exec", "worker", trace_id=trace_id, parent_span_id=root,
        attributes={"node": "n_1"},
    )
    rec.end_span(child)
    rec.end_span(root)

    tree = rec.trace_tree(trace_id)
    assert [s["span_id"] for s in tree] == [root, child]  # terurut start_time
    assert tree[0]["parent_span_id"] is None
    assert tree[1]["parent_span_id"] == root
    assert tree[1]["attributes"] == {"node": "n_1"}


async def test_span_context_manager_ok(db: Database) -> None:
    rec = TraceRecorder(db)
    async with rec.span("verdict.check", "critic") as span_id:
        pass
    row = db.query_one("SELECT * FROM distributed_traces WHERE span_id=?", (span_id,))
    assert row is not None
    assert row["status"] == "ok"
    assert row["end_time"] is not None


async def test_span_context_manager_error(db: Database) -> None:
    rec = TraceRecorder(db)
    with pytest.raises(RuntimeError):
        async with rec.span("boom.op", "worker") as span_id:
            raise RuntimeError("kaboom")
    row = db.query_one("SELECT * FROM distributed_traces WHERE span_id=?", (span_id,))
    assert row is not None
    assert row["status"] == "error"
    assert "kaboom" in row["error_message"]


# ------------------------------------------------------------------ MetricsHourly

def test_metrics_record_and_snapshot(db: Database) -> None:
    ts = "2026-01-15T10:30:00.000Z"
    _insert_call(db, ts="2026-01-15T10:05:00.000Z", prompt_tokens=100,
                 output_tokens=40, latency_ms=100)
    _insert_call(db, ts="2026-01-15T10:15:00.000Z", status=429,
                 prompt_tokens=0, output_tokens=0, latency_ms=5)
    _insert_call(db, ts="2026-01-15T10:45:00.000Z", prompt_tokens=60,
                 output_tokens=20, latency_ms=200)
    # Jam berikutnya — tidak boleh ikut agregasi jam 10.
    _insert_call(db, ts="2026-01-15T11:05:00.000Z", prompt_tokens=999,
                 output_tokens=999, latency_ms=999)

    m = MetricsHourly(db)
    agg = m.aggregate(ts=ts)
    assert agg["hour"] == "2026-01-15T10:00:00"
    assert agg["total_calls"] == 3
    assert agg["calls_429"] == 1
    assert agg["rpm_avg"] == pytest.approx(3 / 60.0)
    assert agg["tokens_in"] == 160
    assert agg["tokens_out"] == 60

    # aggregate default memakai waktu sekarang → format kunci jam tetap ISO.
    assert m.aggregate()["hour"].endswith(":00:00")

    row1 = m.record(ts=ts, tasks_done=2, tasks_dlq=1, media_generated=1,
                    ram_free_mb=2048.0, disk_free_mb=512.0)
    assert row1["total_calls"] == 3
    assert row1["tasks_done"] == 2

    # Record kedua di jam sama: tasks/media AKUMULASI, llm RECOMPUTE,
    # ram menimpa (tidak None), disk dipertahankan (None).
    row2 = m.record(ts=ts, tasks_done=3, media_generated=2, ram_free_mb=1024.0)
    assert row2["tasks_done"] == 5
    assert row2["tasks_dlq"] == 1
    assert row2["media_generated"] == 3
    assert row2["ram_free_mb"] == 1024.0
    assert row2["disk_free_mb"] == 512
    assert row2["calls_429"] == 1

    snap = m.snapshot(24)
    assert len(snap) == 1
    assert snap[0]["hour"] == "2026-01-15T10:00:00"
    assert snap[0]["total_calls"] == 3


# ------------------------------------------------------------------ DailyReport

def test_report_collect(settings: Settings, db: Database, events: EventsRepo) -> None:
    _seed_report_data(db)
    report = DailyReport(settings, db, events)
    data = report.collect(now=NOW)
    assert data["missions_total"] == 2
    assert data["missions_by_status"] == {"running": 1, "completed": 1}
    assert data["nodes_by_state"] == {"passed": 1, "failed": 1}
    assert data["llm"]["calls"] == 3  # baris 2026-01-10 di luar jendela
    assert data["llm"]["calls_429"] == 1
    assert data["llm"]["tokens_in"] == 200
    assert data["llm"]["tokens_out"] == 100
    assert data["llm"]["latency_p50_ms"] == 100.0
    assert data["llm"]["latency_p95_ms"] == 300.0
    assert data["events_top"] == [
        {"kind": "node_transition", "count": 1},
        {"kind": "rate_storm", "count": 1},
    ]  # event "lama" (2026-01-10) di luar jendela
    assert data["key_pool"][0]["status"] == "active"
    assert data["cache"] == {"entries": 1, "hits": 3}
    assert data["skills_top"][0]["name"] == "skill-a"
    assert data["retries_by_reason"] == [{"reason": "E-API-03", "count": 1}]


async def test_report_write(
    settings: Settings, db: Database, events: EventsRepo, tmp_root: Path
) -> None:
    _seed_report_data(db)
    report = DailyReport(settings, db, events)
    path = await report.write(run_id="run_1", now=NOW)
    assert path.name == "report_20260115.md"
    assert path.parent == tmp_root / "logs" / "report"
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert "Laporan Harian MAIS — 2026-01-15" in text
    assert "Run: run_1" in text
    assert "Total misi: 2" in text
    assert "Panggilan 429" in text
    assert "rate_storm" in text
    assert "| 1 | active |" in text
    assert "skill-a" in text
    assert "E-API-03" in text
    assert "Rekomendasi" in text
    # Tanpa emoji: tidak ada karakter di rentang emoji/symbol-presentation.
    assert not any(0x1F000 <= ord(c) <= 0x1FFFF or 0x2600 <= ord(c) <= 0x27BF for c in text)
