"""pool — SwarmPool: worker pool + loop eksekusi misi end-to-end (W3-c).

Loop `run_mission`: cek sentinel (pause/safe-stop) → enqueue node ready → pop
antrean → eksekusi worker (span trace + hard timeout) → verdict pipeline
(kritik/debat/arbitrase/resolusi via `DebateRunner` di core/swarm/debate.py,
diekstrak W5-d). SEMUA transisi state lewat `DagRepo.transition` (legal
menurut LEGAL_TRANSITIONS); kejadian penting → EventsRepo. Worker asli
di-import LAZY di `_default_workers()` (modul core.swarm.workers.* dibangun
agen paralel W3-a/W3-b); test menyuntik FAKE.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from core.bulkhead import BulkheadError
from core.config_loader import Settings
from core.contracts import (
    NODE_TYPE_TO_LANE,
    NODE_TYPE_TO_RUNNER,
    IllegalTransition,
    Lane,
    MissionStatus,
    NodeState,
    NodeType,
    TaskAssign,
    TaskResult,
)
from core.ids import now_iso
from core.memory import EpisodicMemory
from core.nimmesh import NimEngine
from core.observability.metrics_hourly import MetricsHourly
from core.observability.trace_recorder import TraceRecorder
from core.orchestrator.milestone import MilestoneReviewer
from core.self_healing import SelfHealing
from core.state.blackboard import BlackboardKeeper
from core.state.checkpoint import CheckpointRepo
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo
from core.structured_output import StructuredOutput
from core.swarm.debate import GENERIC_ERROR_CODE, DebateRunner
from core.swarm.divisions import (
    DivisionHead,
    default_critics,
    default_workers,
)
from core.swarm.guards import LaneGuards
from core.swarm.maintenance import MaintenanceScheduler, pool_maintenance_jobs
from core.swarm.scheduler import Scheduler
from core.swarm.sentinel import Sentinel
from core.swarm.worker_base import WorkerContext, build_task

logger = logging.getLogger("mais.pool")

WORKER_TIMEOUT_MARGIN_S = 120  # margin wait_for di atas hard timeout lokal terpanjang
PAUSE_POLL_INTERVAL_S = 0.05  # polling RESUME saat steering pause (spec W3-c)
PAUSE_POLL_MAX_ITERS = 50  # maks iterasi polling sebelum abort status "paused"
BP_DEFER_SPIN_LIMIT = 20  # defer admission beruntun → paused_backpressure

# Tipe node media (lane worker_media); state node yang masih bisa maju
# (passed/dead_letter/blocked dianggap tidak bisa maju lagi di misi ini).
_MEDIA_TYPES = frozenset({NodeType.ASSET_2D, NodeType.ASSET_3D,
                          NodeType.ASSET_VIDEO, NodeType.ASSET_AUDIO})
_PROGRESSABLE_STATES = frozenset({NodeState.PENDING.value, NodeState.READY.value,
                                  NodeState.RUNNING.value, NodeState.VERIFYING.value,
                                  NodeState.FAILED.value})


class SwarmPool:
    """Worker pool: menjalankan DAG misi sampai completed/paused/failed."""

    def __init__(self, settings: Settings, db: Database, events: EventsRepo,
                 engine: NimEngine, *, ctx: WorkerContext | None = None,
                 scheduler: Scheduler | None = None, healing: SelfHealing | None = None,
                 sentinel: Sentinel | None = None, divisions: DivisionHead | None = None,
                 workers: dict[str, Any] | None = None, critics: dict[str, Any] | None = None,
                 checkpoint: CheckpointRepo | None = None,
                 episodic: EpisodicMemory | None = None, metrics: MetricsHourly | None = None,
                 milestone: MilestoneReviewer | None = None,
                 trace: TraceRecorder | None = None,
                 guards: LaneGuards | None = None) -> None:
        self.settings, self.db, self.events, self.engine = settings, db, events, engine
        self.ctx = ctx or WorkerContext(settings, db, events, engine)
        self.scheduler = scheduler or Scheduler(settings, db, events)
        self.dag: DagRepo = self.scheduler.dag
        self.queue: QueueRepo = self.scheduler.queue
        self.healing = healing or SelfHealing(settings, db, events,
                                              dag=self.dag, queue=self.queue)
        self.sentinel = sentinel or Sentinel(
            settings, db, events,
            maintenance=MaintenanceScheduler(
                settings, db, **pool_maintenance_jobs(self.ctx)
            ),
        )
        self.divisions = divisions or DivisionHead()
        self.checkpoint = checkpoint or CheckpointRepo(db)
        self.episodic = episodic or self.ctx.episodic
        self.metrics = metrics or MetricsHourly(db)
        self.trace = trace or self.ctx.trace
        self.structured = StructuredOutput(engine, settings)
        self.milestone = milestone or MilestoneReviewer(settings, self.structured)
        # dict kosong tetap dipakai apa adanya (harus `is not None`, bukan `or`).
        self.workers = workers if workers is not None else default_workers(self.ctx, self.divisions)
        self.blackboard = BlackboardKeeper(db, events)
        # Pipeline verdict (kritik/debat/arbitrase/resolusi) — core/swarm/debate.py.
        self.debate = DebateRunner(
            settings, db, self.dag, events, self.structured, self.ctx,
            self.episodic, self.metrics, self.divisions, self.blackboard,
            critics if critics is not None else default_critics(self.ctx, self.divisions),
            self.healing, enqueue=self._enqueue_node,
        )
        # Proteksi lane Fase 8 (backpressure/bulkhead/output-guard, guards.py).
        self.guards = guards if guards is not None else LaneGuards(
            settings, db, events, enqueue=self._enqueue_node
        )

    async def run_mission(self, mission_id: str, *, max_steps: int = 100) -> dict[str, Any]:
        """Jalankan satu misi hingga selesai/pause; return ringkasan eksekusi."""
        mission = await asyncio.to_thread(self.dag.get_mission, mission_id)
        if mission is None:
            raise ValueError(f"misi {mission_id} tidak ditemukan")
        await self.sentinel.evaluate()
        self.guards.apply_level(self.sentinel.level())
        await asyncio.to_thread(
            self.dag.update_mission_status, mission_id, MissionStatus.RUNNING.value
        )
        await asyncio.to_thread(
            self.checkpoint.write, "session", mission_id,
            state={"stage": "running", "started": now_iso(),
                   "raw_goal": str(mission.get("raw_input") or "")},
        )
        steps = frozen_defer = reviewed_passed = 0
        bp_defers = 0  # defer admission backpressure beruntun (anti spin)
        status: str | None = None

        while steps < max_steps:
            # (1) sentinel: tunggu RESUME bila paused; safe_stop → stop misi.
            if self.sentinel.should_stop():
                if not self.sentinel.paused or not await self._wait_for_resume():
                    status = "paused"
                    break
            # (2) enqueue node ready + pop baris prioritas tertinggi.
            await asyncio.to_thread(self.scheduler.enqueue_ready, mission_id)
            task = await self.scheduler.pop()
            if task is None:
                nodes = await asyncio.to_thread(self.dag.nodes_by_mission, mission_id)
                active = [n for n in nodes if str(n["state"]) in _PROGRESSABLE_STATES]
                if not active:
                    break  # semua node terminal/blocked: tidak ada lagi kerja
                if any(str(n["state"]) == NodeState.RUNNING.value for n in active):
                    await asyncio.sleep(0.02)  # node lain masih dieksekusi
                    continue
                break  # antrean kosong & tidak ada yang running: macet
            node = await asyncio.to_thread(self.dag.get_node, str(task["node_id"]))
            # (3) baris antrean basi: state node sudah berpindah sejak enqueue.
            if node is None or str(node["state"]) != NodeState.READY.value:
                continue
            node_id, node_type = str(node["id"]), NodeType(str(node["node_type"]))
            # (4) ladder membekukan media: tunda node asset_* tanpa eksekusi.
            if self.sentinel.media_frozen() and node_type in _MEDIA_TYPES:
                frozen_defer += 1
                await self._enqueue_node(node_id, node_type)
                await self.events.alog("media_deferred", "warn", {"node_id": node_id})
                depth = await asyncio.to_thread(self.scheduler.depth)
                busy = [lane for lane, n in depth.items() if n > 0]
                if not busy or all(lane == Lane.WORKER_MEDIA.value for lane in busy):
                    status = "paused_media"
                    break
                continue
            # (4b) admission backpressure (E-OBS-03): REJECT/SHED → defer.
            # Anti-spin: 20 defer beruntun tanpa eksekusi → pause misi
            # (tekanan turun saat misi lain selesai; resume menjalankan lagi).
            lane = NODE_TYPE_TO_LANE[node_type]
            depth = await asyncio.to_thread(self.scheduler.depth)
            if not await self.guards.admit(node_id, node_type, depth):
                bp_defers += 1
                if bp_defers >= BP_DEFER_SPIN_LIMIT:
                    status = "paused_backpressure"
                    break
                continue
            bp_defers = 0
            # (5) routing divisi + klaim node (running) + susun penugasan.
            kind, agent_id = self.divisions.worker_for(node_type)
            worker = self.workers.get(kind)
            if worker is None:
                await self.events.alog(
                    "worker_missing", "error",
                    {"node_id": node_id, "kind": kind, "mission_id": mission_id},
                )
                await self._to_dead_letter(node_id, f"worker kind {kind!r} tidak terdaftar")
                continue
            try:
                lease = await self.guards.slot(lane)
            except BulkheadError as exc:
                # Lane jenuh penuh (8 attempt defer habis) — node belum diklaim:
                # kembalikan ke antrean, hitung sebagai defer (anti spin).
                await self.events.alog(
                    "bulkhead_deferred", "warn",
                    {"node_id": node_id, "lane": lane.value, "error": str(exc)},
                )
                await self._enqueue_node(node_id, node_type)
                bp_defers += 1
                if bp_defers >= BP_DEFER_SPIN_LIMIT:
                    status = "paused_backpressure"
                    break
                continue
            try:
                async with lease:
                    await asyncio.to_thread(
                        self.dag.transition, node_id, NodeState.RUNNING,
                        assigned_worker=agent_id,
                    )
                    mission_task = await build_task(worker, node, mission)
                    # (6) eksekusi worker dalam span trace + wait_for hard timeout.
                    span = await asyncio.to_thread(
                        self.trace.start_span, "worker", kind,
                        attributes={"node_id": node_id, "mission_id": mission_id,
                                    "agent_id": agent_id},
                    )
                    result = await self._run_worker(worker, mission_task, span)
            except IllegalTransition:
                continue  # kalah race: node sudah tidak ready
            # (6b) output guard E-OBS-02: blokir → jalur healing yang retry.
            steps += 1
            result = await self.guards.guard_output(
                result, node_type=node_type, agent_id=agent_id, mission_id=mission_id
            )
            # (7)/(8) verifying → kritik → passed/debat; worker gagal → healing.
            await asyncio.to_thread(self.dag.transition, node_id, NodeState.VERIFYING)
            if result.ok:
                verdict_ok = not self.divisions.needs_critic(node_type)
                if not verdict_ok:
                    verdict_ok = await self.debate.critique(node, mission, result)
                if verdict_ok:
                    await self.debate.after_pass(node, mission, result, mission_task)
                else:
                    await self.debate.debate_or_arbitrate(node, mission, result, mission_task)
            else:
                await asyncio.to_thread(
                    self.dag.transition, node_id, NodeState.FAILED,
                    result_summary=(result.output or "")[:500],
                )
                await self.debate.heal_failure(node, result)
            # (9) tiap 10 langkah: re-evaluasi sentinel + milestone review.
            if steps % 10 == 0:
                await self.sentinel.evaluate()
                self.guards.apply_level(self.sentinel.level())
                hold, reviewed_passed = await self._milestone_check(mission, reviewed_passed)
                if hold:
                    status = "paused"
                    break

        # (10) akhir misi: klasifikasi status + checkpoint final + metrik DLQ.
        counts = await asyncio.to_thread(self.dag.count_by_state, mission_id)
        if await asyncio.to_thread(self.dag.all_passed, mission_id):
            status = "completed"
            await self._finish_mission(mission_id, MissionStatus.COMPLETED, counts, steps)
        elif not any(s in _PROGRESSABLE_STATES for s in counts):
            status = "failed"
            await self._finish_mission(mission_id, MissionStatus.FAILED, counts, steps)
        else:
            if status is None:
                status = "paused"  # langkah habis / macet dengan node masih aktif
            await asyncio.to_thread(
                self.dag.update_mission_status, mission_id, MissionStatus.PAUSED.value
            )
        await asyncio.to_thread(
            self.metrics.record, tasks_dlq=int(counts.get(NodeState.DEAD_LETTER.value, 0))
        )
        return {"mission_id": mission_id, "status": status, "counts": counts,
                "steps": steps, "frozen_defer": frozen_defer}

    async def run_all(self) -> list[dict[str, Any]]:
        """Jalankan semua misi inflight (planning/running/paused) berurutan."""
        rows = await asyncio.to_thread(self.dag.missions_inflight)
        return [await self.run_mission(str(row["id"])) for row in rows]

    async def _wait_for_resume(self) -> bool:
        """Tunggu steering RESUME; False bila 50 iterasi polling habis."""
        for _ in range(PAUSE_POLL_MAX_ITERS):
            await asyncio.sleep(PAUSE_POLL_INTERVAL_S)
            await self.sentinel.evaluate()
            if not self.sentinel.should_stop():
                return True
        return False

    async def _enqueue_node(self, node_id: str, node_type: NodeType) -> None:
        """Enqueue node dengan bobot lane dari settings (idempoten per node)."""
        lane = NODE_TYPE_TO_LANE[node_type]
        await asyncio.to_thread(
            self.queue.enqueue, node_id, lane,
            float(self.settings.lane_weights()[lane.value]),
            NODE_TYPE_TO_RUNNER[node_type],
        )

    async def _run_worker(self, worker: Any, task: TaskAssign, span: str) -> TaskResult:
        """Eksekusi run_task dengan hard timeout; tutup span sesuai hasil."""
        hard = self.settings.local_resources.hard_timeouts.model_dump()
        budget_s = max(hard.values()) + WORKER_TIMEOUT_MARGIN_S
        try:
            result = await asyncio.wait_for(worker.run_task(task), timeout=budget_s)
        except TimeoutError:  # E-LOC-02: worker menggantung melebihi budget
            result = TaskResult(node_id=task.node_id, attempt=task.attempt,
                                ok=False, output="E-LOC-02 worker timeout")
        except Exception as exc:  # noqa: BLE001 — worker crash jadi hasil gagal
            result = TaskResult(
                node_id=task.node_id, attempt=task.attempt, ok=False,
                output=f"{GENERIC_ERROR_CODE} {type(exc).__name__}: {exc}",
            )
        await asyncio.to_thread(
            self.trace.end_span, span, status="ok" if result.ok else "error",
            error_message=None if result.ok else (result.output or "")[:500],
        )
        return result

    async def _to_dead_letter(self, node_id: str, summary: str) -> None:
        """Jalur LEGAL menuju dead_letter: ready→running→verifying→failed→DLQ."""
        try:
            for state in (NodeState.RUNNING, NodeState.VERIFYING, NodeState.FAILED):
                await asyncio.to_thread(self.dag.transition, node_id, state)
            await asyncio.to_thread(
                self.dag.transition, node_id, NodeState.DEAD_LETTER, result_summary=summary
            )
        except IllegalTransition:
            logger.warning("_to_dead_letter: transisi ilegal untuk %s", node_id)

    async def _milestone_check(self, mission: dict[str, Any],
                               last_passed: int) -> tuple[bool, int]:
        """Milestone review bila >= 2 node passed baru; return (hold, passed_now)."""
        mission_id = str(mission["id"])
        nodes = await asyncio.to_thread(self.dag.nodes_by_mission, mission_id)
        done = [n for n in nodes if str(n["state"]) == NodeState.PASSED.value]
        if len(done) - last_passed < 2 or self.milestone is None:
            return False, len(done)
        pending = [n for n in nodes if str(n["state"]) in _PROGRESSABLE_STATES]
        try:
            outcome = await self.milestone.review(
                str(mission.get("raw_input") or ""), done, pending
            )
        except Exception as exc:  # noqa: BLE001 — review gagal → misi lanjut
            await self.events.alog(
                "milestone_skipped", "warn",
                {"mission_id": mission_id, "error": str(exc)[:200]},
            )
            return False, len(done)
        if outcome.proceed:
            return False, len(done)
        await asyncio.to_thread(
            self.dag.update_mission_status, mission_id, MissionStatus.PAUSED.value
        )
        await self.events.alog(
            "milestone_hold", "warn",
            {"mission_id": mission_id, "summary": outcome.summary[:200],
             "blockers": list(outcome.blockers)},
        )
        return True, len(done)

    async def _finish_mission(self, mission_id: str, status: MissionStatus,
                              counts: dict[str, int], steps: int) -> None:
        """Status misi terminal (completed/failed) + checkpoint final + event."""
        ended = status in (MissionStatus.COMPLETED, MissionStatus.FAILED)
        await asyncio.to_thread(
            self.dag.update_mission_status, mission_id, status.value, ended=ended
        )
        await asyncio.to_thread(
            self.checkpoint.write, "final", mission_id,
            state={"stage": "final", "status": status.value, "counts": counts,
                   "steps": steps},
        )
        kind = "mission_completed" if status == MissionStatus.COMPLETED else "mission_failed"
        severity = "info" if status == MissionStatus.COMPLETED else "error"
        await self.events.alog(
            kind, severity, {"mission_id": mission_id, "counts": counts, "steps": steps}
        )
