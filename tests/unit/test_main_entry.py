"""tests/unit/test_main_entry.py — wiring CLI (W4-a): Runtime + cmd_* + main.

Semua komponen berat diganti FAKE ter-inject (orchestrator/pool/engine/health);
settings/db/events asli dari conftest (tmp_root) sehingga jalur repo/queue/
endurance/report tetap dieksekusi NYATA tanpa LLM.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import core.main_entry as main_entry
import core.paths as paths
from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeState,
    NodeType,
)
from core.endurance_monitor import EnduranceMonitor
from core.health_check import HealthReport
from core.ids import now_iso
from core.main_entry import (
    Runtime,
    cmd_plan,
    cmd_probe,
    cmd_report,
    cmd_resume,
    cmd_run,
    cmd_status,
    main,
)
from core.orchestrator.intake import PlanningError
from core.orchestrator.orchestrator import PlanOutcome
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo

# --------------------------------------------------------------- komponen fake


class FakeOrchestrator:
    """Orchestrator palsu: plan() mengembalikan PlanOutcome tanpa LLM."""

    def __init__(self, *, fail: Exception | None = None) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str | None]] = []

    async def plan(self, raw_goal: str, *, session_id: str | None = None) -> PlanOutcome:
        self.calls.append((raw_goal, session_id))
        if self.fail is not None:
            raise self.fail
        return PlanOutcome(
            mission_id="mission_fake_01",
            node_ids=["node_a", "node_b"],
            node_count=2,
            est_tokens=3500,
            candidates_considered=1,
            validation_ok=True,
            warnings=["peringatan palsu"],
            assumptions=["asumsi palsu"],
        )


class FakePool:
    """Pool palsu: run_mission mengembalikan laporan siap pakai."""

    def __init__(self, report: dict[str, Any] | None = None) -> None:
        self.report = report or {
            "mission_id": "mission_fake_01",
            "status": "completed",
            "counts": {"passed": 2},
            "steps": 2,
            "frozen_defer": 0,
        }
        self.calls: list[str] = []

    async def run_mission(self, mission_id: str, *, max_steps: int = 100) -> dict[str, Any]:
        self.calls.append(mission_id)
        return dict(self.report)


class FakeEngine:
    """Engine palsu tanpa atribut pool — cmd_status melewati snapshot key."""


class FakeHealth:
    """HealthCheck palsu: probe() mengembalikan laporan yang disuntik."""

    def __init__(self, report: HealthReport) -> None:
        self.report = report

    async def probe(self) -> HealthReport:
        return self.report


def make_runtime(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    *,
    orchestrator: Any | None = None,
    pool: Any | None = None,
    health: Any | None = None,
) -> Runtime:
    """Runtime berkomponen FAKE; endurance asli (tanpa reswatch) tetap jalan."""
    return Runtime(
        settings=settings,
        db=db,
        events=events,
        engine=FakeEngine(),
        orchestrator=orchestrator if orchestrator is not None else FakeOrchestrator(),
        pool=pool if pool is not None else FakePool(),
        endurance=EnduranceMonitor(settings, db, events),
        health=health,
    )


def make_mission(dag: DagRepo, raw: str = "misi uji CLI") -> str:
    """Misi minimal sebagai wadah pengujian status/run/resume."""
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim=raw,
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["lulus"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    return dag.create_mission(raw, spec, 10_000, "session_cli")


# ------------------------------------------------------------------- cmd_plan


async def test_cmd_plan_cetak_mission_id_dan_inisiasi_sesi(
    settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """cmd_plan: mission_id tercetak, memori sesi 4-file diinisialisasi."""
    rt = make_runtime(settings, db, events)

    outcome = await cmd_plan(rt, "goal uji CLI")

    assert outcome.mission_id == "mission_fake_01"
    assert outcome.node_count == 2
    assert rt.orchestrator.calls[0][0] == "goal uji CLI"
    assert rt.orchestrator.calls[0][1] is not None
    out = capsys.readouterr().out
    assert "mission_fake_01" in out
    assert "2 node" in out
    assert "asumsi palsu" in out
    assert "peringatan palsu" in out
    # Memori sesi dibuat cmd_plan (run_id = session_id baru) + 4 file tertulis.
    assert rt.session_memory is not None
    state_file = paths.resolve_read(f"{rt.session_memory.base}/session_state.md")
    content = state_file.read_text(encoding="utf-8")
    assert "goal uji CLI" in content
    assert "mission_fake_01" in content


# ------------------------------------------------------------------ cmd_status


async def test_cmd_status_teks_misi_dan_lane(
    settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """cmd_status: teks memuat id misi inflight, hitungan node, dan lane."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    dag.create_node(mission, NodeType.CODE, "kode", ["cukup"], EstCost(tokens=10))
    rt = make_runtime(settings, db, events)

    text = await cmd_status(rt)

    assert isinstance(text, str)
    assert mission in text  # "mission" hadir via id misi inflight
    assert "lane depth" in text
    assert "pending=1" in text
    assert "misi inflight: 1" in text
    assert capsys.readouterr().out.strip() == text.strip()  # dicetak juga


# --------------------------------------------------------------------- cmd_run


async def test_cmd_run_pool_fake_status_completed(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    tmp_root: Path,
    capsys: Any,
) -> None:
    """cmd_run 'latest': misi inflight tertua dijalankan pool fake; endurance
    tick + laporan harian nyata tertulis di tmp."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    pool = FakePool()
    rt = make_runtime(settings, db, events, pool=pool)

    report = await cmd_run(rt, "latest")

    assert pool.calls == [mission]
    assert report["status"] == "completed"
    assert report["mission_id"] == "mission_fake_01"
    out = capsys.readouterr().out
    assert "completed" in out
    assert mission in out
    # hour_tick menulis backup; DailyReport menulis laporan markdown (Run: <misi>).
    assert list((tmp_root / "state" / "backups").glob("mais-*.db"))
    reports = list((tmp_root / "logs" / "report").glob("report_*.md"))
    assert reports and f"Run: {mission}" in reports[0].read_text(encoding="utf-8")


async def test_cmd_run_tanpa_misi_inflight_error(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """cmd_run 'latest' tanpa misi inflight → ValueError jelas."""
    rt = make_runtime(settings, db, events)
    with pytest.raises(ValueError, match="tidak ada misi inflight"):
        await cmd_run(rt, "latest")


# ------------------------------------------------------------------- cmd_resume


async def test_cmd_resume_recovery_lalu_run(
    settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """cmd_resume: node running ditandai interrupted → ready + re-queue,
    lalu misi inflight dijalankan pool fake."""
    dag = DagRepo(db)
    mission = make_mission(dag)
    node_id = dag.create_node(mission, NodeType.CODE, "kode", ["cukup"], EstCost(tokens=10))
    dag.transition(node_id, NodeState.READY)
    dag.transition(node_id, NodeState.RUNNING)  # seolah crash saat eksekusi
    pool = FakePool()
    rt = make_runtime(settings, db, events, pool=pool)

    report = await cmd_resume(rt)

    assert dag.get_node(node_id)["state"] == "ready"
    assert QueueRepo(db).depth_by_lane().get("worker_chat") == 1
    assert pool.calls == [mission]
    assert report["status"] == "completed"
    out = capsys.readouterr().out
    assert "recovery" in out
    assert events.recent(kind="session_recovered")


# ------------------------------------------------------------------ cmd_report


async def test_cmd_report_menulis_file_laporan(
    settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """cmd_report: laporan harian nyata tertulis di logs/report milik tmp."""
    rt = make_runtime(settings, db, events)

    path = await cmd_report(rt)

    assert path.exists()
    assert path.parent == settings.path(settings.paths.reports)
    assert "Laporan Harian MAIS" in path.read_text(encoding="utf-8")
    assert str(path) in capsys.readouterr().out
    assert events.recent(kind="daily_report")


# ------------------------------------------------------------------- cmd_probe


async def test_cmd_probe_kode_exit_dari_health_report(
    settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """cmd_probe: 0 bila sehat, 1 bila ada model hilang / key dead."""
    sehat = HealthReport(ok=True, checked_at=now_iso())
    rt = make_runtime(settings, db, events, health=FakeHealth(sehat))
    assert await cmd_probe(rt) == 0

    sakit = HealthReport(
        ok=False,
        checked_at=now_iso(),
        models_missing=["contoh/model-hilang"],
        dead_keys=1,
        breaker_open=["contoh/model-open"],
    )
    rt2 = make_runtime(settings, db, events, health=FakeHealth(sakit))
    assert await cmd_probe(rt2) == 1
    out = capsys.readouterr().out
    assert "contoh/model-hilang" in out
    assert "key dead: 1" in out
    assert "contoh/model-open" in out


# ------------------------------------------------------------------------ main


def test_main_status_dengan_runtime_fake(
    monkeypatch: Any, settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """main(['status']) memakai builder modul-level → Runtime fake, exit 0."""
    dag = DagRepo(db)
    make_mission(dag)
    rt = make_runtime(settings, db, events)
    monkeypatch.setattr(main_entry, "_build_runtime", lambda: rt)

    assert main(["status"]) == 0
    assert "lane depth" in capsys.readouterr().out


def test_main_plan_dengan_runtime_fake(
    monkeypatch: Any, settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """main(['plan', ...]) → cmd_plan pada Runtime fake, exit 0."""
    rt = make_runtime(settings, db, events)
    monkeypatch.setattr(main_entry, "_build_runtime", lambda: rt)

    assert main(["plan", "goal dari cli"]) == 0
    out = capsys.readouterr().out
    assert "mission_fake_01" in out
    assert "2 node" in out
    # Goal mentah tercatat di memori sesi (bukan di ringkasan stdout).
    state = paths.resolve_read(f"{rt.session_memory.base}/session_state.md")
    assert "goal dari cli" in state.read_text(encoding="utf-8")


def test_main_planning_error_exit_2(
    monkeypatch: Any, settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """PlanningError dari orchestrator → pesan + exit 2."""
    rt = make_runtime(
        settings, db, events,
        orchestrator=FakeOrchestrator(fail=PlanningError("intake meledak")),
    )
    monkeypatch.setattr(main_entry, "_build_runtime", lambda: rt)

    assert main(["plan", "x"]) == 2
    assert "planning gagal" in capsys.readouterr().out


def test_main_runtime_error_exit_1(
    monkeypatch: Any, settings: Settings, db: Database, events: EventsRepo, capsys: Any
) -> None:
    """Galat runtime umum (ValueError) → pesan + exit 1, tanpa traceback."""
    rt = make_runtime(settings, db, events)
    monkeypatch.setattr(main_entry, "_build_runtime", lambda: rt)

    assert main(["run", "latest"]) == 1  # tidak ada misi inflight
    assert "tidak ada misi inflight" in capsys.readouterr().out


def test_main_subcommand_tidak_dikenal_exit_2(capsys: Any) -> None:
    """Argumen tak dikenal → argparse SystemExit kode 2."""
    with pytest.raises(SystemExit) as exc:
        main(["bogus"])
    assert exc.value.code == 2


def test_main_tanpa_argumen_exit_2(capsys: Any) -> None:
    """Tanpa subcommand → argparse SystemExit kode 2 (subparser required)."""
    with pytest.raises(SystemExit) as exc:
        main([])
    assert exc.value.code == 2
