"""tests/unit/test_watchdog.py — heartbeat stale, node stalled, reaper/reswatch
fake, loop_once. Semua test OFFLINE: hanya DB SQLite tmp + komponen fake kecil.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from core.config_loader import Settings
from core.contracts import Budget, Deliverable, DeliverableKind, EstCost, MissionSpec, NodeType
from core.ids import new_id
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.watchdog import Watchdog


def payload_of(event: dict[str, Any]) -> dict[str, Any]:
    """Decode kolom payload event (disimpan sebagai JSON string)."""
    return json.loads(event["payload"])


def iso_age(age_s: float) -> str:
    """Timestamp ISO now_iso() format berumur age_s detik."""
    return (
        datetime.now(UTC) - timedelta(seconds=age_s)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def insert_heartbeat(db: Database, age_s: float) -> str:
    """Cekpoin heartbeat lama via insert langsung (spec test)."""
    ckpt_id = new_id("ckpt")
    db.execute(
        "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json, wal_lsn,"
        " created_at) VALUES(?,?,?,?,?,?,?)",
        (ckpt_id, "heartbeat", None, None, "{}", None, iso_age(age_s)),
    )
    return ckpt_id


def make_running_node(dag: DagRepo) -> str:
    """Node baru yang sudah transisi sampai 'running'."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim="uji watchdog",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=1_000, wall_clock_s=600, disk_mb=100),
    )
    mission_id = dag.create_mission("uji watchdog", spec, 1_000, "session_test")
    node_id = dag.create_node(mission_id, NodeType.CODE, "uji stall", ["cukup"], EstCost())
    for state in ("ready", "running"):
        dag.transition(node_id, state)
    return node_id


class FakeReaper:
    """Reaper palsu: sweep() mengembalikan jumlah zombie yang ditentukan."""

    def __init__(self, killed: int) -> None:
        self.killed = killed
        self.sweep_count = 0

    async def sweep(self) -> int:
        self.sweep_count += 1
        return self.killed


class FakeReswatch:
    """Reswatch palsu: check() mengembalikan snapshot level tetap."""

    def __init__(self, level: str = "ok") -> None:
        self.level = level
        self.check_count = 0

    def check(self) -> Any:
        self.check_count += 1
        return SimpleNamespace(level=self.level, ram_avail_mb=2048.0, disk_free_pct=50.0)


class FakeCheckpoint:
    """Checkpoint palsu: latest() mengembalikan baris heartbeat ditentukan."""

    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row

    def latest(self, kind: str) -> dict[str, Any] | None:
        assert kind == "heartbeat"
        return self.row


# --------------------------------------------------------------- heartbeat

async def test_heartbeat_fresh_ok(settings: Settings, db: Database, events: EventsRepo) -> None:
    """Heartbeat muda (< 2x heartbeat_s) → heartbeat_ok True, tanpa event."""
    insert_heartbeat(db, age_s=10)  # heartbeat_s=60 → stale > 120 s
    report = await Watchdog(settings, db, events).tick()
    assert report["heartbeat_ok"] is True
    assert events.recent(kind="heartbeat_stale") == []


async def test_heartbeat_stale_event(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Heartbeat 300 s (> 2x60) → heartbeat_ok False + event heartbeat_stale (warn)."""
    insert_heartbeat(db, age_s=300)
    report = await Watchdog(settings, db, events).tick()
    assert report["heartbeat_ok"] is False
    evs = events.recent(kind="heartbeat_stale")
    assert len(evs) == 1
    assert evs[0]["severity"] == "warn"
    assert "age_s" in payload_of(evs[0])


async def test_heartbeat_absent_ok(settings: Settings, db: Database, events: EventsRepo) -> None:
    """Belum ada checkpoint heartbeat sama sekali → dianggap sehat."""
    report = await Watchdog(settings, db, events).tick()
    assert report["heartbeat_ok"] is True
    assert events.recent(kind="heartbeat_stale") == []


async def test_heartbeat_via_fake_checkpoint(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Injeksi checkpoint palsu didahulukan daripada repo bawaan."""
    fake = FakeCheckpoint({"kind": "heartbeat", "created_at": iso_age(999)})
    report = await Watchdog(settings, db, events, checkpoint=fake).tick()
    assert report["heartbeat_ok"] is False
    assert events.recent(kind="heartbeat_stale")


# --------------------------------------------------------------- node stalled

async def test_node_stalled_event(settings: Settings, db: Database, events: EventsRepo) -> None:
    """Node running dengan updated_at > sandbox_s + 60 → event node_stalled."""
    dag = DagRepo(db)
    fresh = make_running_node(dag)
    stale = make_running_node(dag)
    stall_s = float(settings.local_resources.hard_timeouts.sandbox_s) + 120
    db.execute(
        "UPDATE dag_nodes SET updated_at=? WHERE id=?", (iso_age(stall_s), stale)
    )

    report = await Watchdog(settings, db, events).tick()

    assert report["stalled_nodes"] == [stale]
    assert fresh not in report["stalled_nodes"]
    evs = events.recent(kind="node_stalled")
    assert len(evs) == 1
    assert evs[0]["severity"] == "warn"
    assert payload_of(evs[0])["node_ids"] == [stale]


async def test_node_running_fresh_not_stalled(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Node running yang baru tersentuh tidak dipaksa stalled."""
    dag = DagRepo(db)
    make_running_node(dag)
    report = await Watchdog(settings, db, events).tick()
    assert report["stalled_nodes"] == []
    assert events.recent(kind="node_stalled") == []


# --------------------------------------------------------------- reaper/reswatch

async def test_reaper_and_reswatch_wired(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """reaper.sweep() → zombies_killed; reswatch.check() → resource_level."""
    insert_heartbeat(db, age_s=5)
    reaper = FakeReaper(killed=2)
    reswatch = FakeReswatch(level="high")
    wd = Watchdog(settings, db, events, reaper=reaper, reswatch=reswatch)

    report = await wd.tick()

    assert report["zombies_killed"] == 2
    assert reaper.sweep_count == 1
    assert report["resource_level"] == "high"
    assert reswatch.check_count == 1


async def test_tick_without_optional_components(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Tanpa reaper/reswatch: field default tetap lengkap di laporan."""
    report = await Watchdog(settings, db, events).tick()
    assert set(report) == {"heartbeat_ok", "stalled_nodes", "zombies_killed", "resource_level"}
    assert report["zombies_killed"] == 0
    assert report["resource_level"] is None


# --------------------------------------------------------------- loop_once

async def test_loop_once_matches_tick(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """loop_once = pembungkus tipis tick (tanpa loop tak berujung)."""
    insert_heartbeat(db, age_s=1)
    wd = Watchdog(settings, db, events)
    via_loop = await wd.loop_once()
    via_tick = await wd.tick()
    assert via_loop.keys() == via_tick.keys()
    assert via_loop["heartbeat_ok"] is True
    assert via_tick["heartbeat_ok"] is True
