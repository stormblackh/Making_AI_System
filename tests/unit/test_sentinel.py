"""Unit test core/swarm/sentinel.py — ladder, steering, jendela, heartbeat.

Offline: reswatch FAKE (ResourceSnapshot palsu), SessionMemory file nyata di
tmp_root, checkpoint ke DB tmp. Semua parameter dari settings SSOT.
"""

from __future__ import annotations

import json
from datetime import timedelta

import core.paths as paths
from core.ids import now_iso, parse_iso
from core.localguard.reswatch import ResourceSnapshot
from core.session_memory import SessionMemory
from core.swarm.maintenance import MaintenanceScheduler
from core.swarm.sentinel import Sentinel


class FakeReswatch:
    """ResourceWatch palsu: level bisa diganti antar evaluate."""

    def __init__(self, level: str = "ok") -> None:
        self.level = level

    def check(self) -> ResourceSnapshot:
        return ResourceSnapshot(
            ram_avail_mb=8000.0, disk_free_pct=50.0, level=self.level  # type: ignore[arg-type]
        )


def iso_hours_ago(hours: float) -> str:
    """Timestamp ISO `hours` jam yang lalu (format now_iso)."""
    dt = parse_iso(now_iso()) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def payloads(events, kind: str) -> list[dict]:
    """Decode payload JSON event terbaru (urut terbaru duluan)."""
    return [json.loads(e["payload"]) for e in events.recent(kind=kind)]


async def test_degrade_one_rung_on_critical(db, settings, events) -> None:
    """Sampel critical → turun 1 anak tangga + event degrade (error)."""
    sent = Sentinel(settings, db, events, reswatch=FakeReswatch("critical"))
    assert sent.level() == "L0"
    level = await sent.evaluate()
    assert level == "reduce_parallelism"
    rows = payloads(events, "degrade")
    assert len(rows) == 1
    assert rows[0] == {"from": "L0", "to": "reduce_parallelism", "reason": "critical"}
    # Degradasi TIDAK berarti stop penuh.
    assert sent.should_stop() is False


async def test_recover_after_two_healthy_samples(db, settings, events) -> None:
    """Dua sampel ok berturut-turut → naik 1 anak tangga + event recover."""
    reswatch = FakeReswatch("critical")
    sent = Sentinel(settings, db, events, reswatch=reswatch)
    await sent.evaluate()  # L0 → reduce_parallelism
    reswatch.level = "ok"
    await sent.evaluate()  # sampel sehat #1: belum pulih
    assert sent.level() == "reduce_parallelism"
    assert not payloads(events, "recover")
    await sent.evaluate()  # sampel sehat #2: naik 1
    assert sent.level() == "L0"
    rows = payloads(events, "recover")
    assert len(rows) == 1
    assert rows[0] == {"from": "reduce_parallelism", "to": "L0"}


async def test_steer_pause_resume_and_text(db, settings, events, tmp_root) -> None:
    """Steering PAUSE/RESUME/STEER via file steering.md SessionMemory nyata."""
    run_id = "run01"
    mem = SessionMemory(settings, run_id)
    rel = f"memory/session/{run_id}/steering.md"
    sent = Sentinel(settings, db, events, session_memory=mem)

    paths.atomic_write_text(paths.resolve_write(rel), "PAUSE\n")
    await sent.evaluate()
    assert sent.paused is True
    assert sent.should_stop() is True
    assert events.recent(kind="steering_pause")
    # File steering dikonsumsi sekali: evaluate ulang tanpa file → tetap paused.
    await sent.evaluate()
    assert sent.paused is True

    paths.atomic_write_text(paths.resolve_write(rel), "RESUME\n")
    await sent.evaluate()
    assert sent.paused is False
    assert sent.should_stop() is False
    assert events.recent(kind="steering_resume")

    paths.atomic_write_text(paths.resolve_write(rel), "STEER fokus kode dulu\n")
    await sent.evaluate()
    assert events.recent(kind="steering_text")
    assert sent.pending_steer() == "fokus kode dulu"
    assert sent.pending_steer() is None  # sekali baca lalu kosong


async def test_hard_max_wind_down_safe_stop(db, settings, events) -> None:
    """Usia sesi > hard_max_hours → safe_stop penuh + event wind_down."""
    sent = Sentinel(
        settings, db, events,
        reswatch=FakeReswatch("ok"),
        session_started_iso=iso_hours_ago(hours=15),  # hard_max_hours = 14
    )
    level = await sent.evaluate()
    assert level == "safe_stop"
    assert sent.should_stop() is True
    assert len(payloads(events, "wind_down")) == 1
    # Event wind_down hanya sekali (anti-spam).
    await sent.evaluate()
    assert len(payloads(events, "wind_down")) == 1


async def test_window_soft_limit_emitted_once(db, settings, events) -> None:
    """window_hours < usia < hard_max → event window_soft_limit sekali saja."""
    sent = Sentinel(
        settings, db, events,
        reswatch=FakeReswatch("ok"),
        session_started_iso=iso_hours_ago(hours=13),  # window 12, hard_max 14
    )
    await sent.evaluate()
    assert len(payloads(events, "window_soft_limit")) == 1
    assert sent.should_stop() is False
    assert sent.level() == "L0"
    await sent.evaluate()
    assert len(payloads(events, "window_soft_limit")) == 1


async def test_media_frozen_and_parallelism(db, settings, events) -> None:
    """media_frozen aktif mulai anak tangga freeze_media; paralelisme 1 sejak rung 1."""
    reswatch = FakeReswatch("critical")
    sent = Sentinel(settings, db, events, reswatch=reswatch)
    assert sent.parallelism() == settings.local_resources.heavy_semaphore
    assert sent.media_frozen() is False
    await sent.evaluate()  # idx 1: reduce_parallelism
    assert sent.parallelism() == 1
    assert sent.media_frozen() is False
    await sent.evaluate()  # idx 2: freeze_media
    assert sent.level() == "freeze_media"
    assert sent.media_frozen() is True


async def test_heartbeat_checkpoint_written(db, settings, events) -> None:
    """Tiap evaluate menulis checkpoint kind='heartbeat' berisi {level, paused}."""
    sent = Sentinel(settings, db, events)
    await sent.evaluate()
    row = db.query_one(
        "SELECT * FROM checkpoints WHERE kind='heartbeat' ORDER BY created_at DESC"
    )
    assert row is not None
    state = json.loads(row["state_json"])
    assert state == {"level": "L0", "paused": False}


async def test_evaluate_returns_current_level(db, settings, events) -> None:
    """evaluate() mengembalikan level ladder saat ini (string)."""
    sent = Sentinel(settings, db, events, reswatch=FakeReswatch("critical"))
    assert await sent.evaluate() == "reduce_parallelism"
    assert await sent.evaluate() == "freeze_media"
    assert await sent.evaluate() == "skeleton"
    assert await sent.evaluate() == "safe_stop"
    assert sent.should_stop() is True
    # Sudah dasar ladder: critical lagi tidak menambah event degrade.
    n_before = len(events.recent(kind="degrade"))
    await sent.evaluate()
    assert len(events.recent(kind="degrade")) == n_before


# ------------------------------------------------------------------ W5-F: maintenance


class StubMaintenance:
    """Stub scheduler W5-F: mencatat panggilan due/maybe_spawn/run_winddown."""

    def __init__(self) -> None:
        self.due_calls = 0
        self.spawn_calls = 0
        self.winddown_calls = 0

    def due(self, now=None):  # noqa: ANN201 — stub tanpa tipe ketat
        self.due_calls += 1
        return []

    def maybe_spawn(self, now=None):  # noqa: ANN201 — stub tanpa tipe ketat
        self.spawn_calls += 1
        self.due()  # maybe_spawn nyata memanggil due() internal
        return None

    async def run_winddown(self):  # noqa: ANN201 — stub, return diabaikan sentinel
        self.winddown_calls += 1
        return None


async def test_tick_calls_maybe_spawn(db, settings, events) -> None:
    """(W5-F #9) Tiap evaluate() memanggil maintenance.maybe_spawn (due dipanggil)."""
    stub = StubMaintenance()
    sent = Sentinel(settings, db, events, maintenance=stub)
    await sent.evaluate()
    await sent.evaluate()
    assert stub.spawn_calls == 2  # satu per tick
    assert stub.due_calls == 2
    assert stub.winddown_calls == 0  # belum wind-down


async def test_winddown_runs_maintenance_once(db, settings, events) -> None:
    """(W5-F) hard_max → event wind_down + run_winddown sekali (tidak diulang)."""
    stub = StubMaintenance()
    sent = Sentinel(
        settings,
        db,
        events,
        reswatch=FakeReswatch("ok"),
        session_started_iso=iso_hours_ago(hours=15),  # hard_max_hours = 14
        maintenance=stub,
    )
    await sent.evaluate()
    assert sent.should_stop() is True
    assert len(payloads(events, "wind_down")) == 1
    assert stub.winddown_calls == 1
    assert stub.spawn_calls == 1
    # Evaluate ulang: event wind_down & maintenance wind-down tetap sekali.
    await sent.evaluate()
    assert len(payloads(events, "wind_down")) == 1
    assert stub.winddown_calls == 1


async def test_default_maintenance_lazy_built_once(db, settings, events) -> None:
    """(W5-F) maintenance=None → dibangun lazy satu kali; tick awal tanpa job."""
    sent = Sentinel(settings, db, events)
    m1 = sent.maintenance
    assert isinstance(m1, MaintenanceScheduler)
    assert sent.maintenance is m1  # dibangun sekali, lalu dipakai ulang
    await sent.evaluate()
    # Baru "lahir" (interval belum lewat) → tidak ada job yang dijalankan.
    assert events.recent(kind="maintenance_run") == []
    assert events.recent(kind="maintenance_noop") == []
