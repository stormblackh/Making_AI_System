"""tests/unit/test_endurance_monitor.py — metrik jam berjalan, jendela sesi
soft/hard, decay episodic (fake), backup + purge file tua. Offline penuh.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core.config_loader import Settings
from core.contracts import Budget, Deliverable, DeliverableKind, EstCost, MissionSpec, NodeType
from core.endurance_monitor import EnduranceMonitor
from core.ids import new_id, now_iso
from core.observability.metrics_hourly import MetricsHourly, hour_key
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo


def payload_of(event: dict[str, Any]) -> dict[str, Any]:
    """Decode kolom payload event (disimpan sebagai JSON string)."""
    return json.loads(event["payload"])


def iso_age(age_s: float) -> str:
    """Timestamp ISO now_iso() format berumur age_s detik."""
    return (
        datetime.now(UTC) - timedelta(seconds=age_s)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FakeReswatch:
    """Reswatch palsu: sample() mengembalikan cuplikan resource tetap."""

    def __init__(self) -> None:
        self.sampled = 0

    def sample(self) -> Any:
        self.sampled += 1
        return SimpleNamespace(ram_avail_mb=4096.0, disk_free_pct=77.0, level="ok")


class FakeEpisodic:
    """Episodic palsu: archive_low_score() mengembalikan angka tetap."""

    def __init__(self, archived: int = 3) -> None:
        self.archived = archived
        self.calls = 0

    def archive_low_score(self, *, now_iso_ts: str | None = None) -> int:
        self.calls += 1
        return self.archived


def make_mission(dag: DagRepo) -> str:
    """Misi wadah node untuk uji hitungan metrik."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji endurance",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=1_000, wall_clock_s=600, disk_mb=100),
    )
    return dag.create_mission("uji endurance", spec, 1_000, "session_test")


def node_in_state(dag: DagRepo, mission_id: str, path: tuple[str, ...]) -> str:
    """Node baru yang menempuh jalur transisi sampai state akhir `path`."""
    node_id = dag.create_node(mission_id, NodeType.CODE, "node uji", ["cukup"], EstCost())
    for state in path:
        dag.transition(node_id, state)
    return node_id


def insert_artifact(db: Database, mission_id: str) -> None:
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (new_id("art"), "task_x", mission_id, "png", "workspace/assets/images/x.png",
         "beef", 2048, None, now_iso()),
    )


# --------------------------------------------------------------- metrik jam

async def test_hour_tick_records_metrics_and_summary(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Node passed/dead_letter + artifact 1 jam terakhir → metrics_hourly terisi."""
    dag = DagRepo(db)
    mission_id = make_mission(dag)
    node_in_state(dag, mission_id, ("ready", "running", "verifying", "passed"))
    node_in_state(dag, mission_id, ("ready", "running", "verifying", "failed", "dead_letter"))
    node_in_state(dag, mission_id, ("ready",))  # ready: tidak dihitung
    insert_artifact(db, mission_id)

    reswatch = FakeReswatch()
    episodic = FakeEpisodic(archived=3)
    mon = EnduranceMonitor(settings, db, events, reswatch=reswatch, episodic=episodic)

    summary = await mon.hour_tick()

    assert isinstance(mon.metrics, MetricsHourly)
    row = db.query_one(
        "SELECT * FROM metrics_hourly WHERE hour=?", (hour_key(now_iso()),)
    )
    assert row is not None
    assert row["tasks_done"] == 1
    assert row["tasks_dlq"] == 1
    assert row["media_generated"] == 1
    assert row["ram_free_mb"] == 4096.0
    assert reswatch.sampled == 1
    assert episodic.calls == 1

    # Ringkasan detak: hitungan + arsip + backup + tanpa sesi → hours None.
    assert summary["tasks_done"] == 1
    assert summary["archived"] == 3
    assert summary["hours_elapsed"] is None
    assert summary["backup_path"] and Path(summary["backup_path"]).is_file()
    assert Path(summary["backup_path"]).name.startswith("mais-")
    assert db.integrity_ok(), "WAL checkpoint quiet tidak boleh merusak DB"


# --------------------------------------------------------------- jendela sesi

async def test_window_soft_limit_event(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Sesi 13 jam (> window 12, < hard 14) → hanya event window_soft_limit."""
    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick(session_started_iso=iso_age(13 * 3600))

    assert summary["hours_elapsed"] is not None
    assert 12.9 < summary["hours_elapsed"] < 13.1
    soft = events.recent(kind="window_soft_limit")
    assert len(soft) == 1
    assert soft[0]["severity"] == "warn"
    assert payload_of(soft[0])["hours_elapsed"] == pytest.approx(13, abs=0.1)
    assert payload_of(soft[0])["window_hours"] == settings.meta.session.window_hours
    assert events.recent(kind="window_hard_limit") == []


async def test_window_hard_limit_event(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Sesi 15 jam (> hard 14) → event window_hard_limit (error) terbit."""
    mon = EnduranceMonitor(settings, db, events)
    await mon.hour_tick(session_started_iso=iso_age(15 * 3600))

    hard = events.recent(kind="window_hard_limit")
    assert len(hard) == 1
    assert hard[0]["severity"] == "error"
    assert payload_of(hard[0])["hard_max_hours"] == settings.meta.session.hard_max_hours
    # Kondisi soft juga terpenuhi pada 15 jam (dua batang tangga independen).
    assert events.recent(kind="window_soft_limit")


async def test_window_within_limits_no_event(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Sesi 5 jam → tidak ada event jendela."""
    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick(session_started_iso=iso_age(5 * 3600))
    assert summary["hours_elapsed"] is not None
    assert events.recent(kind="window_soft_limit") == []
    assert events.recent(kind="window_hard_limit") == []


async def test_session_started_from_checkpoint(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Default sesi: checkpoint kind 'session' state['started'] dipakai bila ada."""
    CheckpointRepo(db).write("session", state={"started": iso_age(13 * 3600)})
    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick()

    assert summary["hours_elapsed"] is not None
    assert summary["hours_elapsed"] > 12
    assert len(events.recent(kind="window_soft_limit")) == 1


async def test_session_started_fallback_created_at(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Checkpoint session tanpa state['started'] → pakai created_at baris."""
    started = iso_age(5 * 3600)
    db.execute(
        "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json, wal_lsn,"
        " created_at) VALUES(?,?,?,?,?,?,?)",
        (new_id("ckpt"), "session", None, None, "{}", None, started),
    )
    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick()
    assert summary["hours_elapsed"] is not None
    assert 4.9 < summary["hours_elapsed"] < 5.1


# --------------------------------------------------------------- decay + backup

async def test_decay_uses_default_episodic(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Episodic default (hashing) dipakai bila tidak disuntik — decay jalan."""
    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick()
    assert summary["archived"] == 0, "tabel memori kosong → tidak ada yang diarsip"


async def test_backup_created_and_old_purged(
    settings: Settings, db: Database, events: EventsRepo, tmp_root: Path
) -> None:
    """Backup baru dibuat di backups_dir; file backup tua (> keep_days) dipurge."""
    backup_dir = settings.path(settings.paths.backups_dir)
    assert backup_dir == tmp_root / "state" / "backups"
    old = backup_dir / "mais-20200101T000000.db"
    old.write_bytes(b"backup tua")
    # umur backup melewati keep_days SSOT (bukan angka hardcode — anti-brittle w6)
    old_days = settings.endurance.backup.keep_days + 3
    old_ts = time.time() - old_days * 86400
    os.utime(old, (old_ts, old_ts))

    mon = EnduranceMonitor(settings, db, events)
    summary = await mon.hour_tick()

    assert not old.exists(), f"backup berumur {old_days} hari (> keep_days SSOT) harus terpurge"
    fresh = Path(summary["backup_path"])
    assert fresh.is_file()
    assert fresh.parent == backup_dir
    assert fresh.name.startswith("mais-")
