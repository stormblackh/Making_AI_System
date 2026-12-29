"""tests/unit/test_maintenance.py — MaintenanceScheduler (W5-F, STATUS §3.7).

Offline penuh: job di-inject sebagai stub async (tanpa NIM), clock di-inject
lewat parameter ``now`` (tanpa sleep), state file dibaca balik dari tmp_root.
Semua interval/limit dari ``settings.maintenance`` (SSOT swarm_config.yaml).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from core.swarm.maintenance import MaintenanceScheduler

# Epoch dasar tetap (bukan time.time) — test bebas jam dinding.
T0 = 1_700_000_000.0


class RecordingJob:
    """Stub job async: mencatat max_tasks yang diterima per panggilan."""

    def __init__(self, result: str = "ok", block: asyncio.Event | None = None) -> None:
        self.result = result
        self.block = block
        self.calls: list[int] = []

    async def __call__(self, max_tasks: int) -> str:
        self.calls.append(max_tasks)
        if self.block is not None:
            await self.block.wait()
        return self.result


def payloads(events: Any, kind: str) -> list[dict]:
    """Decode payload JSON event terbaru untuk satu kind."""
    return [json.loads(e["payload"]) for e in events.recent(kind=kind)]


def read_state(settings) -> dict:
    """Baca balik file state last-run (source of truth antar-instance)."""
    return json.loads(settings.path("state/maintenance_state.json").read_text())


# ------------------------------------------------------------------ due()


async def test_due_empty_on_fresh_init(settings, db) -> None:
    """(1) due() kosong saat init; file state belum ada -> last-run = now."""
    sched = MaintenanceScheduler(settings, db)
    assert sched.due(now=T0) == []
    # "Kelahiran" dipersist: panggilan due() berikutnya membaca T0 yang sama.
    assert read_state(settings) == {"librarian": T0, "skill_author": T0}


async def test_due_librarian_after_interval(settings, db) -> None:
    """(2) due() berisi 'librarian' setelah clock maju melewati interval."""
    sched = MaintenanceScheduler(settings, db)
    assert sched.due(now=T0) == []  # kelahiran
    now = T0 + settings.maintenance.librarian_interval_s + 1
    # skill_author (7200s) belum jatuh tempo pada 3601s.
    assert sched.due(now=now) == ["librarian"]


async def test_due_intervals_differ_per_job(settings, db) -> None:
    """(3) Jam ke-1 hanya librarian; jam ke-2 keduanya (3600 vs 7200)."""
    sched = MaintenanceScheduler(settings, db)
    assert sched.due(now=T0) == []
    hour = float(settings.maintenance.librarian_interval_s)
    assert hour * 2 == float(settings.maintenance.skill_author_interval_s)
    assert sched.due(now=T0 + hour) == ["librarian"]
    assert sched.due(now=T0 + 2 * hour) == ["librarian", "skill_author"]


# ------------------------------------------------------------------ run_due()


async def test_run_due_runs_writes_event_and_state(settings, db, events) -> None:
    """(4) run_due: job jalan, event maintenance_run tertulis, state maju."""
    lib = RecordingJob(result="archived=2 audit=ok")
    auth = RecordingJob(result="authored=1")
    sched = MaintenanceScheduler(settings, db, librarian=lib, skill_author=auth)
    sched.due(now=T0)
    now = T0 + settings.maintenance.skill_author_interval_s + 1
    report = await sched.run_due(now=now)
    # Kedua job dieksekusi berurutan dengan max_tasks dari konfigurasi.
    assert report.jobs_run == ["librarian", "skill_author"]
    assert lib.calls == [settings.maintenance.max_tasks_per_run]
    assert auth.calls == [settings.maintenance.max_tasks_per_run]
    assert report.results == {"librarian": "archived=2 audit=ok", "skill_author": "authored=1"}
    assert report.duration_s >= 0.0
    # Satu event maintenance_run per job (payload job/durasi/hasil ringkas).
    rows = payloads(events, "maintenance_run")
    assert {r["job"] for r in rows} == {"librarian", "skill_author"}
    for row in rows:
        assert row["result"] in ("archived=2 audit=ok", "authored=1")
        assert row["duration_s"] >= 0.0
        assert row["max_tasks"] == settings.maintenance.max_tasks_per_run
    # File state ter-update (baca balik) — tidak due lagi sedetik kemudian.
    assert read_state(settings) == {"librarian": now, "skill_author": now}
    assert sched.due(now=now + 1) == []


async def test_run_due_passes_max_tasks(settings, db) -> None:
    """(5) Job menerima batas max_tasks_per_run dari scheduler."""
    lib = RecordingJob()
    sched = MaintenanceScheduler(settings, db, librarian=lib)
    sched.due(now=T0)
    # Hanya librarian yang due (3601 < 7200) -> skill_author tidak dieksekusi.
    await sched.run_due(now=T0 + settings.maintenance.librarian_interval_s + 1)
    assert lib.calls == [settings.maintenance.max_tasks_per_run]


async def test_second_instance_does_not_repeat(settings, db) -> None:
    """(6) Instance baru (state file sama) tidak mengulang job yang baru jalan."""
    lib = RecordingJob()
    sched1 = MaintenanceScheduler(settings, db, librarian=lib)
    sched1.due(now=T0)
    await sched1.run_due(now=T0 + settings.maintenance.skill_author_interval_s + 1)
    assert lib.calls == [settings.maintenance.max_tasks_per_run]
    # w6: waktu "nanti" dihitung dari interval SSOT (anti-brittle tuning):
    # cukup lama setelah run terakhir agar TIDAK ada job yang due lagi.
    after = (
        T0
        + settings.maintenance.skill_author_interval_s
        + 1
        + settings.maintenance.librarian_interval_s
        - 60
    )
    sched2 = MaintenanceScheduler(settings, db, librarian=lib)
    assert sched2.due(now=after) == []
    report = await sched2.run_due(now=after)
    assert report.jobs_run == []
    assert lib.calls == [settings.maintenance.max_tasks_per_run]  # tidak ada ulangan


# ------------------------------------------------------------------ maybe_spawn()


async def test_maybe_spawn_no_overlap(settings, db) -> None:
    """(7) maybe_spawn saat putaran lain berjalan -> None (anti tumpang tindih)."""
    release = asyncio.Event()
    lib = RecordingJob(result="slow", block=release)
    sched = MaintenanceScheduler(settings, db, librarian=lib)
    sched.due(now=T0)
    t1 = sched.maybe_spawn(now=T0 + settings.maintenance.librarian_interval_s + 1)
    assert t1 is not None
    # Job sedang berjalan (menunggu release) -> panggilan ulang ditolak.
    assert sched.maybe_spawn(now=T0 + 7202) is None
    assert sched.maybe_spawn(now=T0 + 7202) is None
    release.set()
    report = await t1
    assert report.jobs_run == ["librarian"]
    # Selesai: _running reset -> putaran berikutnya bisa di-spawn.
    t2 = sched.maybe_spawn(now=T0 + 7202)
    assert t2 is not None
    report2 = await t2
    assert report2.jobs_run == ["librarian", "skill_author"]


# ------------------------------------------------------------------ run_winddown()


async def test_run_winddown_runs_both_once(settings, db, events) -> None:
    """(8a) run_winddown menjalankan keduanya sekali, di luar interval."""
    lib = RecordingJob(result="wd-lib")
    auth = RecordingJob(result="wd-auth")
    sched = MaintenanceScheduler(settings, db, librarian=lib, skill_author=auth)
    report = await sched.run_winddown(now=T0)
    assert report.jobs_run == ["librarian", "skill_author"]
    assert report.results == {"librarian": "wd-lib", "skill_author": "wd-auth"}
    assert lib.calls == [settings.maintenance.max_tasks_per_run]
    assert auth.calls == [settings.maintenance.max_tasks_per_run]
    rows = payloads(events, "maintenance_run")
    assert {r["job"] for r in rows} == {"librarian", "skill_author"}
    # State ter-tulis walau belum pernah due (restart aman).
    assert read_state(settings) == {"librarian": T0, "skill_author": T0}


async def test_run_winddown_disabled_noop(settings, db, events) -> None:
    """(8b) enabled=False -> tidak ada job jalan, tidak ada event, tanpa state."""
    settings.maintenance.enabled = False
    lib = RecordingJob()
    auth = RecordingJob()
    sched = MaintenanceScheduler(settings, db, librarian=lib, skill_author=auth)
    report = await sched.run_winddown(now=T0)
    assert report.jobs_run == []
    assert report.results == {}
    assert lib.calls == []
    assert auth.calls == []
    assert events.recent(kind="maintenance_run") == []
    assert events.recent(kind="maintenance_noop") == []
    assert not settings.path("state/maintenance_state.json").exists()
    # due() juga nonaktif total saat maintenance disabled.
    assert sched.due(now=T0) == []


# ------------------------------------------------------------------ kegagalan & no-op


async def test_job_error_recorded_not_raised(settings, db, events) -> None:
    """(10) Stub raise -> exception tidak menyebar; hasil 'error: ...' + event tetap."""

    async def boom(max_tasks: int) -> str:
        raise RuntimeError("librarian meledak")

    auth = RecordingJob(result="auth-ok")
    sched = MaintenanceScheduler(settings, db, librarian=boom, skill_author=auth)
    sched.due(now=T0)
    now = T0 + settings.maintenance.skill_author_interval_s + 1
    report = await sched.run_due(now=now)  # tidak raise
    assert report.jobs_run == ["librarian", "skill_author"]
    assert report.results["librarian"].startswith("error: ")
    assert "RuntimeError" in report.results["librarian"]
    assert report.results["skill_author"] == "auth-ok"
    # Event maintenance_run tetap tertulis untuk job yang gagal.
    rows = payloads(events, "maintenance_run")
    by_job = {r["job"]: r for r in rows}
    assert set(by_job) == {"librarian", "skill_author"}
    assert by_job["librarian"]["result"].startswith("error: ")
    # Last-run tetap maju supaya job rusak tidak di-retry tiap tick.
    assert read_state(settings) == {"librarian": now, "skill_author": now}
    assert sched.due(now=now + 1) == []


async def test_default_none_jobs_write_maintenance_noop(settings, db, events) -> None:
    """Default (tanpa injeksi) -> stub no-op: hanya event maintenance_noop."""
    sched = MaintenanceScheduler(settings, db)  # librarian/skill_author None
    sched.due(now=T0)
    report = await sched.run_due(now=T0 + settings.maintenance.skill_author_interval_s + 1)
    assert report.jobs_run == ["librarian", "skill_author"]
    assert report.results == {"librarian": "noop", "skill_author": "noop"}
    noop_rows = payloads(events, "maintenance_noop")
    assert {r["job"] for r in noop_rows} == {"librarian", "skill_author"}
    # Tick tetap tercatat sebagai maintenance_run (hasil ringkas "noop").
    run_rows = payloads(events, "maintenance_run")
    assert all(r["result"] == "noop" for r in run_rows)


async def test_corrupt_state_file_recovers(settings, db) -> None:
    """State file rusak -> scheduler tetap hidup (kelahiran ulang, tidak crash)."""
    sched = MaintenanceScheduler(settings, db)
    sched.due(now=T0)
    state_path = settings.path("state/maintenance_state.json")
    state_path.write_text("{json rusak", encoding="utf-8")
    # Pembacaan toleran: dianggap belum ada -> kelahiran baru pada now berikut.
    assert sched.due(now=T0 + 10) == []
    assert read_state(settings) == {"librarian": T0 + 10, "skill_author": T0 + 10}
