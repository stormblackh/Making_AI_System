"""main_entry — CLI MAIS: wiring Runtime + subcommand (CONVENTIONS §6).

Titik masuk paket ``mais`` (pyproject ``[project.scripts]``). Modul ini HANYA
wiring: membangun Runtime dari komponen inti, menerjemahkan argv menjadi
panggilan ``cmd_*``, dan mencetak ringkasan. TIDAK ada logika bisnis baru —
semua pekerjaan ada di modul inti (orchestrator, swarm, state, observability).

Subcommand: ``plan | run | resume | status | report | probe | ui``.
Kode exit: 0 sukses; 1 galat runtime; 2 kegagalan planning/argumen; 130 Ctrl-C.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
from pathlib import Path
from typing import Any

from core.config_loader import Settings, load_config
from core.contracts import NODE_TYPE_TO_LANE, NODE_TYPE_TO_RUNNER, NodeType
from core.endurance_monitor import EnduranceMonitor
from core.health_check import HealthCheck
from core.ids import new_id
from core.localguard.reswatch import ResourceWatch
from core.nimmesh import NimEngine
from core.observability.report import DailyReport
from core.orchestrator.intake import PlanningError
from core.orchestrator.orchestrator import Orchestrator, PlanOutcome
from core.session_memory import SessionMemory
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo
from core.state.recovery import recover
from core.swarm.pool import SwarmPool
from core.watchdog import Watchdog


class Runtime:
    """Wadah dependensi satu proses CLI; komponen ``None`` dibangun default.

    Default produksi: settings dari ``load_config()`` (SSOT swarm_config.yaml),
    DB WAL di ``paths.state_db`` dengan migrasi repo, engine NIM (key dibaca
    dari env/keys_file — tanpa key engine tetap terbangun, panggilan chat akan
    gagal saat dipakai), lalu orchestrator/pool/watchdog/endurance/health.
    Test menyuntikkan komponen FAKE supaya jalur default tak pernah dieksekusi.
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        db: Database | None = None,
        events: EventsRepo | None = None,
        engine: NimEngine | None = None,
        orchestrator: Orchestrator | None = None,
        pool: SwarmPool | None = None,
        watchdog: Watchdog | None = None,
        endurance: EnduranceMonitor | None = None,
        health: HealthCheck | None = None,
        session_memory: SessionMemory | None = None,
    ) -> None:
        self.settings = settings if settings is not None else load_config()
        self.db = db if db is not None else Database(
            self.settings.path(self.settings.paths.state_db),
            migrations_dir=self.settings.root / "core" / "state" / "migrations",
        )
        self.events = events if events is not None else EventsRepo(self.db)
        self.engine = engine if engine is not None else NimEngine(self.settings, self.db)
        self.orchestrator = orchestrator if orchestrator is not None else Orchestrator(
            self.settings, self.db, self.events, self.engine
        )
        self.pool = pool if pool is not None else SwarmPool(
            self.settings, self.db, self.events, self.engine
        )
        self.watchdog = watchdog if watchdog is not None else Watchdog(
            self.settings, self.db, self.events,
            reswatch=ResourceWatch(self.settings, self.events),
        )
        self.endurance = endurance if endurance is not None else EnduranceMonitor(
            self.settings, self.db, self.events,
            reswatch=ResourceWatch(self.settings, self.events),
        )
        self.health = health if health is not None else HealthCheck(
            self.settings, self.db, self.events, self.engine
        )
        # Memori sesi 4-file; dibuat cmd_plan bila masih None (butuh run_id).
        self.session_memory = session_memory
        # Repo baca ringan untuk cmd_status/cmd_run/cmd_resume.
        self.dag = DagRepo(self.db)
        self.queue = QueueRepo(self.db)
        self.checkpoint = CheckpointRepo(self.db)
        # Observability eksternal Fase 8 (default off di SSOT): exporter
        # Prometheus (/metrics) + OTLP/HTTP (Jaeger). Dibangun HANYA bila
        # flag aktif — jalur default (test) tidak pernah menyentuh jaringan.
        self._prometheus: Any = None
        self._otel: Any = None
        if self.settings.observability.prometheus.enabled:
            from core.observability.prometheus_client import PrometheusExporter

            self._prometheus = PrometheusExporter(self.settings, self.db)
        if self.settings.observability.otel.enabled:
            from core.observability.opentelemetry_tracer import OtlpExporter

            self._otel = OtlpExporter(self.settings, self.db)
        self._otel_stop: asyncio.Event | None = None
        self._otel_task: asyncio.Task[None] | None = None

    async def start_observability(self) -> None:
        """Nyalakan exporter aktif (idempoten; dipanggil cmd_run/cmd_resume)."""
        if self._prometheus is not None:
            await self._prometheus.start()
        if self._otel is not None and self._otel_task is None:
            self._otel_stop = asyncio.Event()
            self._otel_task = asyncio.create_task(
                self._otel.run(stop=self._otel_stop)
            )

    async def stop_observability(self) -> None:
        """Matikan exporter bersih (best-effort; jangan menelan hasil misi)."""
        if self._prometheus is not None:
            await self._prometheus.stop()
        if self._otel_task is not None:
            if self._otel_stop is not None:
                self._otel_stop.set()
            try:
                await self._otel_task
            except Exception:  # noqa: BLE001 — best-effort saat shutdown
                pass
            self._otel_task = None

    def close(self) -> None:
        """Tutup resource sinkron (koneksi DB WAL).

        Klien httpx engine hanya bisa ditutup di event loop — ditangani
        ``_shutdown_engine`` di dalam ``asyncio.run`` sebelum ``close()``.
        """
        self.db.close()


# ----------------------------------------------------------------- perintah


async def cmd_plan(rt: Runtime, raw_goal: str) -> PlanOutcome:
    """Rencanakan misi baru: orchestrator.plan + init memori sesi + ringkasan.

    Dua gerbang sebelum planning (Fase 8): (a) guardrail input E-OBS-01 —
    input terdeteksi prompt injection ditolak (exit 2); (b) backpressure
    E-OBS-03 — antrean total di atas ``queue_reject_at`` menolak misi baru.
    """
    from core.guardrails import GuardPipeline, NemoGuardClient

    guard = GuardPipeline(
        rt.settings,
        rt.db,
        nemoguard=NemoGuardClient(rt.settings, rt.engine),  # SSOT: default OFF
    )
    decision = await guard.check_input(
        raw_goal, mission_id="planning", agent_id="orchestrator", source="cli"
    )
    if not decision.allowed:
        reason = decision.blocked_reason or "guardrail"
        print(f"input ditolak guardrail: {reason}")
        raise PlanningError(f"guardrail: {reason}")
    if rt.settings.backpressure.enabled:
        row = await asyncio.to_thread(
            rt.db.query_one, "SELECT COUNT(*) AS n FROM task_queue"
        )
        depth = int(row["n"]) if row is not None else 0
        if depth >= int(rt.settings.backpressure.queue_reject_at):
            print(
                f"misi baru ditolak: antrean penuh ({depth} >= "
                f"{rt.settings.backpressure.queue_reject_at}) — backpressure E-OBS-03"
            )
            raise PlanningError("backpressure: antrean penuh")
    session_id = new_id("sess_")
    outcome = await rt.orchestrator.plan(raw_goal, session_id=session_id)
    memory = rt.session_memory
    if memory is None:
        memory = SessionMemory(rt.settings, run_id=session_id)
        rt.session_memory = memory
    await asyncio.to_thread(memory.init, goal=raw_goal, mission_id=outcome.mission_id)
    print(
        f"misi {outcome.mission_id} direncanakan: {outcome.node_count} node,"
        f" estimasi {outcome.est_tokens} token"
        f" ({outcome.candidates_considered} kandidat dipertimbangkan)"
    )
    if outcome.assumptions:
        print("asumsi:")
        for item in outcome.assumptions:
            print(f"  - {item}")
    for warning in outcome.warnings:
        print(f"peringatan: {warning}")
    return outcome


async def _resolve_mission(rt: Runtime, mission_ref: str) -> str:
    """``latest`` → misi inflight tertua; selain itu dipakai sebagai id apa adanya."""
    if mission_ref != "latest":
        return mission_ref
    inflight = await asyncio.to_thread(rt.dag.missions_inflight)
    if not inflight:
        raise ValueError("tidak ada misi inflight untuk 'latest'")
    return str(inflight[0]["id"])


async def _session_started(rt: Runtime) -> str | None:
    """Waktu mulai sesi dari cekpoin ``session`` terakhir (state['started'])."""
    ckpt = await asyncio.to_thread(rt.checkpoint.latest, "session")
    if ckpt is None:
        return None
    state = ckpt.get("state_json") or {}
    started = state.get("started") if isinstance(state, dict) else None
    return str(started) if started else None


async def cmd_run(rt: Runtime, mission_ref: str) -> dict[str, Any]:
    """Jalankan misi sampai selesai + detak endurance + laporan harian."""
    mission_id = await _resolve_mission(rt, mission_ref)
    report = await rt.pool.run_mission(mission_id)
    await rt.endurance.hour_tick(session_started_iso=await _session_started(rt))
    report_path = await DailyReport(rt.settings, rt.db, rt.events).write(
        run_id=mission_id
    )
    counts = report.get("counts") or {}
    detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "-"
    print(
        f"misi {mission_id} berakhir '{report.get('status')}'"
        f" ({report.get('steps', 0)} langkah; node: {detail})"
    )
    print(f"laporan harian: {report_path}")
    return report


async def cmd_resume(rt: Runtime) -> dict[str, Any]:
    """Crash-recovery 6 langkah lalu jalankan misi inflight teratas."""

    def requeue(node_id: str) -> None:
        """Enqueue ulang node (lane dari tipe node + bobot lane, idempoten)."""
        node = rt.dag.get_node(node_id)
        if node is None:
            raise ValueError(f"node {node_id} tidak ditemukan")
        node_type = NodeType(str(node["node_type"]))
        lane = NODE_TYPE_TO_LANE[node_type]
        rt.queue.enqueue(
            node_id,
            lane,
            float(rt.settings.lane_weights()[lane.value]),
            NODE_TYPE_TO_RUNNER[node_type],
        )

    recovery_report = await asyncio.to_thread(
        recover,
        rt.db,
        rt.settings.path(rt.settings.paths.backups_dir),
        rt.events,
        requeue_fn=requeue,
    )
    print(
        f"recovery: integritas {'ok' if recovery_report['integrity_ok'] else 'GAGAL'};"
        f" {len(recovery_report['interrupted'])} node interrupted;"
        f" {len(recovery_report['purged_artifacts'])} artifact dibersihkan;"
        f" {len(recovery_report['requeued'])} node re-queue"
    )
    if recovery_report["restored_from"]:
        print(f"  dipulihkan dari backup: {recovery_report['restored_from']}")
    return await cmd_run(rt, "latest")


async def cmd_status(rt: Runtime) -> str:
    """Kumpulkan status swarm sekali pandang; return teks (juga dicetak)."""
    lines: list[str] = []
    inflight = await asyncio.to_thread(rt.dag.missions_inflight)
    lines.append(f"misi inflight: {len(inflight)}")
    for mission in inflight:
        mission_id = str(mission["id"])
        counts = await asyncio.to_thread(rt.dag.count_by_state, mission_id)
        detail = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "-"
        lines.append(f"  - {mission_id} [{mission['status']}] node: {detail}")
    depth = await asyncio.to_thread(rt.queue.depth_by_lane)
    lanes = ", ".join(f"{k}={v}" for k, v in sorted(depth.items())) or "kosong"
    lines.append(f"lane depth: {lanes}")
    key_pool = getattr(rt.engine, "pool", None)
    if key_pool is not None and hasattr(key_pool, "snapshot"):
        for key in await asyncio.to_thread(key_pool.snapshot):
            lines.append(
                f"  key {key.get('key_idx')}: {key.get('status')}"
                f" (rpm {key.get('capacity_rpm')})"
            )
    recent = await asyncio.to_thread(rt.events.recent, 10)
    lines.append(f"event terakhir ({len(recent)}):")
    for event in recent:
        lines.append(f"  - {event['ts']} {event['kind']}")
    sentinel = getattr(rt.pool, "sentinel", None)
    if sentinel is not None and hasattr(sentinel, "level"):
        lines.append(f"sentinel level: {sentinel.level()}")
    text = "\n".join(lines)
    print(text)
    return text


async def cmd_report(rt: Runtime) -> Path:
    """Tulis laporan harian markdown ke logs/report/; return path file."""
    path = await DailyReport(rt.settings, rt.db, rt.events).write()
    print(f"laporan harian tertulis: {path}")
    return path


async def cmd_probe(rt: Runtime) -> int:
    """Probe kesehatan manifest model + key pool + breaker; 0 bila sehat."""
    report = await rt.health.probe()
    print(f"probe {report.checked_at}: model hadir {len(report.models_present)}")
    for model in report.models_missing:
        print(f"  hilang dari manifest: {model}")
    print(f"key dead: {report.dead_keys}")
    print(f"breaker open: {', '.join(report.breaker_open) or '-'}")
    if report.probe_error:
        print(f"galat probe: {report.probe_error}")
    return 0 if report.ok else 1


async def cmd_ui(rt: Runtime) -> int:
    """Jalankan Control Center (w7): server UI lokal + jendela app desktop.

    Server stdlib asyncio (ui/control_center.py) membaca state DB read-only;
    misi baru dari form tetap lewat subprocess ``plan``+``run`` (guardrail +
    backpressure jalur produksi). ``open_on_start`` meluncurkan jendela app
    (chromium --app) — terasa aplikasi native, fallback browser biasa.
    """
    from ui.app_window import open_app_window
    from ui.control_center import ControlCenter

    if not rt.settings.ui.enabled:
        print("control center dinonaktifkan (SSOT ui.enabled=false)")
        return 1
    cc = ControlCenter(rt.settings, rt.db, rt.events)
    await cc.start()
    url = f"http://{rt.settings.ui.host}:{cc.port}/"
    if rt.settings.ui.open_on_start:
        opened = await asyncio.to_thread(open_app_window, url)
        print(f"control center dibuka ({'jendela app' if opened else 'browser'}): {url}")
    else:
        print(f"control center: {url}")
    print("Ctrl-C untuk berhenti")
    try:
        await cc.wait()
    finally:
        await cc.stop()
    return 0


# ------------------------------------------------------------------ parser


def _build_parser() -> argparse.ArgumentParser:
    """Susun parser argparse subcommand (CONVENTIONS §6)."""
    parser = argparse.ArgumentParser(
        prog="mais", description="MAIS — AI Multi-Agent Swarm lokal"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="rencanakan misi baru dari goal mentah")
    plan.add_argument("goal", help="goal mentah misi (teks bebas)")
    run = sub.add_parser("run", help="jalankan misi (id atau 'latest')")
    run.add_argument(
        "mission", nargs="?", default="latest", help="id misi atau 'latest'"
    )
    sub.add_parser("resume", help="crash-recovery lalu lanjutkan misi inflight")
    sub.add_parser("status", help="status swarm sekali pandang")
    sub.add_parser("report", help="tulis laporan harian ke logs/report/")
    sub.add_parser("probe", help="probe kesehatan model & key pool")
    sub.add_parser(
        "ui", help="jalankan Control Center (server UI lokal + jendela app)"
    )
    return parser


def _build_runtime() -> Runtime:
    """Builder Runtime default — pengait monkeypatch test (injeksi fake)."""
    return Runtime()


async def _shutdown_engine(rt: Runtime) -> None:
    """Tutup klien httpx engine bila ada (harus di dalam event loop)."""
    close = getattr(rt.engine, "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result


async def _dispatch(rt: Runtime, args: argparse.Namespace) -> int:
    """Jalankan satu subcommand di event loop; engine ditutup di akhir."""
    long_running = args.command in ("run", "resume", "ui")
    try:
        if long_running:
            await rt.start_observability()
        if args.command == "plan":
            await cmd_plan(rt, args.goal)
        elif args.command == "run":
            await cmd_run(rt, args.mission)
        elif args.command == "resume":
            await cmd_resume(rt)
        elif args.command == "status":
            await cmd_status(rt)
        elif args.command == "report":
            await cmd_report(rt)
        elif args.command == "ui":
            return await cmd_ui(rt)
        else:  # probe — satu-satunya subcommand tersisa
            return await cmd_probe(rt)
        return 0
    finally:
        if long_running:
            await rt.stop_observability()
        await _shutdown_engine(rt)


def main(argv: list[str] | None = None) -> int:
    """Entry point CLI; return kode exit proses (0/1/2/130)."""
    args = _build_parser().parse_args(argv)
    rt = _build_runtime()
    try:
        return asyncio.run(_dispatch(rt, args))
    except PlanningError as exc:
        print(f"planning gagal: {exc}")
        return 2
    except KeyboardInterrupt:
        print("dihentikan pengguna (Ctrl-C)")
        return 130
    except Exception as exc:  # noqa: BLE001 — CLI jangan mati dengan traceback
        print(f"galat: {type(exc).__name__}: {exc}")
        return 1
    finally:
        rt.close()


if __name__ == "__main__":
    raise SystemExit(main())
