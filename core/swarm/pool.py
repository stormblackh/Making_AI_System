"""pool — SwarmPool: worker pool + loop eksekusi misi end-to-end (W3-c).

Loop `run_mission`: cek sentinel (pause/safe-stop) → enqueue node ready → pop
antrean → eksekusi worker (span trace + hard timeout) → kritik critic → passed
| debat/arbitrasi | self-healing requeue/DLQ. SEMUA transisi state lewat
`DagRepo.transition` (legal menurut LEGAL_TRANSITIONS); kejadian penting →
EventsRepo. Worker asli di-import LAZY di `_default_workers()` (modul
core.swarm.workers.* dibangun agen paralel W3-a/W3-b); test menyuntik FAKE.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
from typing import Any

from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import (
    NODE_TYPE_TO_LANE,
    NODE_TYPE_TO_RUNNER,
    ArtifactRef,
    BlackboardDelta,
    ContextPack,
    Decision,
    IllegalTransition,
    Lane,
    MissionStatus,
    NodeState,
    NodeType,
    Runner,
    TaskAssign,
    TaskResult,
)
from core.ids import new_id, now_iso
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
from core.swarm.divisions import DivisionHead
from core.swarm.scheduler import Scheduler
from core.swarm.sentinel import Sentinel
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.pool")

WORKER_TIMEOUT_MARGIN_S = 120  # margin wait_for di atas hard timeout lokal terpanjang
PAUSE_POLL_INTERVAL_S = 0.05  # polling RESUME saat steering pause (spec W3-c)
PAUSE_POLL_MAX_ITERS = 50  # maks iterasi polling sebelum abort status "paused"
GENERIC_ERROR_CODE = "E-SW-00"  # kode bila output worker tanpa kode E-XXX
RE_ERROR_CODE = re.compile(r"^E-[A-Z]+-\d+")  # kode error E-XXX di awal output

# Tipe node media (lane worker_media); state node yang masih bisa maju
# (passed/dead_letter/blocked dianggap tidak bisa maju lagi di misi ini).
_MEDIA_TYPES = frozenset({NodeType.ASSET_2D, NodeType.ASSET_3D,
                          NodeType.ASSET_VIDEO, NodeType.ASSET_AUDIO})
_PROGRESSABLE_STATES = frozenset({NodeState.PENDING.value, NodeState.READY.value,
                                  NodeState.RUNNING.value, NodeState.VERIFYING.value,
                                  NodeState.FAILED.value})


class Arbitration(BaseModel):
    """Keputusan arbiter murah setelah debat mencapai max_depth (E-SW-01)."""

    final: Decision
    note: str


def _worker_class(module_path: str, kind: str) -> type[BaseWorker]:
    """Kelas worker dari modul core.swarm.workers.* — LAZY, tahan beda penamaan.

    Pilih kelas BaseWorker subclass yang KIND-nya cocok; bila tidak ada, kelas
    pertama modul itu (modul dibangun agen paralel, nama kelas belum dikunci).
    """
    module = importlib.import_module(module_path)
    classes = [obj for obj in vars(module).values()
               if inspect.isclass(obj) and issubclass(obj, BaseWorker)
               and obj is not BaseWorker and obj.__module__ == module.__name__]
    for cls in classes:
        if str(getattr(cls, "KIND", "")) == kind:
            return cls
    if classes:
        return classes[0]
    raise ImportError(f"tidak ada kelas BaseWorker di {module_path}")


class SwarmPool:
    """Worker pool: menjalankan DAG misi sampai completed/paused/failed."""

    # kind worker → modul core.swarm.workers.<modul> (node qa → auditor).
    _WORKER_MODULES: dict[str, str] = {
        "research": "research", "code": "coder", "qa": "auditor",
        "asset_2d": "asset_2d", "asset_3d": "asset_3d",
        "asset_video": "asset_video", "asset_audio": "asset_audio",
    }
    _CRITIC_MODULES: dict[str, str] = {"auditor": "auditor", "vision_qa": "vision_qa"}

    def __init__(self, settings: Settings, db: Database, events: EventsRepo,
                 engine: NimEngine, *, ctx: WorkerContext | None = None,
                 scheduler: Scheduler | None = None, healing: SelfHealing | None = None,
                 sentinel: Sentinel | None = None, divisions: DivisionHead | None = None,
                 workers: dict[str, Any] | None = None, critics: dict[str, Any] | None = None,
                 checkpoint: CheckpointRepo | None = None,
                 episodic: EpisodicMemory | None = None, metrics: MetricsHourly | None = None,
                 milestone: MilestoneReviewer | None = None,
                 trace: TraceRecorder | None = None) -> None:
        self.settings, self.db, self.events, self.engine = settings, db, events, engine
        self.ctx = ctx or WorkerContext(settings, db, events, engine)
        self.scheduler = scheduler or Scheduler(settings, db, events)
        self.dag: DagRepo = self.scheduler.dag
        self.queue: QueueRepo = self.scheduler.queue
        self.healing = healing or SelfHealing(settings, db, events,
                                              dag=self.dag, queue=self.queue)
        self.sentinel = sentinel or Sentinel(settings, db, events)
        self.divisions = divisions or DivisionHead()
        self.checkpoint = checkpoint or CheckpointRepo(db)
        self.episodic = episodic or self.ctx.episodic
        self.metrics = metrics or MetricsHourly(db)
        self.trace = trace or self.ctx.trace
        self.structured = StructuredOutput(engine, settings)
        self.milestone = milestone or MilestoneReviewer(settings, self.structured)
        # dict kosong tetap dipakai apa adanya (harus `is not None`, bukan `or`).
        self.workers = workers if workers is not None else self._default_workers()
        self.critics = critics if critics is not None else self._default_critics()
        self.blackboard = BlackboardKeeper(db, events)

    def _default_workers(self) -> dict[str, Any]:
        """Instans worker asli per kind (LAZY import core.swarm.workers.*)."""
        workers: dict[str, Any] = {}
        for node_type in NodeType:
            kind, agent_id = self.divisions.worker_for(node_type)
            if kind not in workers:
                module = self._WORKER_MODULES.get(kind, kind)
                workers[kind] = _worker_class(
                    f"core.swarm.workers.{module}", kind)(self.ctx, agent_id)
        return workers

    def _default_critics(self) -> dict[str, Any]:
        """Instans critic: vision_qa (aset visual) + auditor (teks/kode)."""
        anchor = {"auditor": NodeType.CODE, "vision_qa": NodeType.ASSET_2D}
        critics: dict[str, Any] = {}
        for kind, module in self._CRITIC_MODULES.items():
            _ckind, agent_id = self.divisions.critic_for(anchor[kind])
            critics[kind] = _worker_class(
                f"core.swarm.workers.{module}", kind)(self.ctx, agent_id)
        return critics

    async def run_mission(self, mission_id: str, *, max_steps: int = 100) -> dict[str, Any]:
        """Jalankan satu misi hingga selesai/pause; return ringkasan eksekusi."""
        mission = await asyncio.to_thread(self.dag.get_mission, mission_id)
        if mission is None:
            raise ValueError(f"misi {mission_id} tidak ditemukan")
        await self.sentinel.evaluate()
        await asyncio.to_thread(
            self.dag.update_mission_status, mission_id, MissionStatus.RUNNING.value
        )
        await asyncio.to_thread(
            self.checkpoint.write, "session", mission_id,
            state={"stage": "running", "started": now_iso(),
                   "raw_goal": str(mission.get("raw_input") or "")},
        )
        steps = frozen_defer = reviewed_passed = 0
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
                await asyncio.to_thread(
                    self.dag.transition, node_id, NodeState.RUNNING, assigned_worker=agent_id
                )
            except IllegalTransition:
                continue  # kalah race: node sudah tidak ready
            mission_task = await self._build_task(worker, node, mission)
            # (6) eksekusi worker dalam span trace + wait_for hard timeout.
            span = await asyncio.to_thread(
                self.trace.start_span, "worker", kind,
                attributes={"node_id": node_id, "mission_id": mission_id,
                            "agent_id": agent_id},
            )
            result = await self._run_worker(worker, mission_task, span)
            steps += 1
            # (7)/(8) verifying → kritik → passed/debat; worker gagal → healing.
            await asyncio.to_thread(self.dag.transition, node_id, NodeState.VERIFYING)
            if result.ok:
                verdict_ok = not self.divisions.needs_critic(node_type)
                if not verdict_ok:
                    verdict_ok = await self._critique(node, mission, result)
                if verdict_ok:
                    await self._after_pass(node, mission, result, mission_task)
                else:
                    await self._debate_or_arbitrate(node, mission, result, mission_task)
            else:
                await asyncio.to_thread(
                    self.dag.transition, node_id, NodeState.FAILED,
                    result_summary=(result.output or "")[:500],
                )
                await self._heal_failure(node, result)
            # (9) tiap 10 langkah: re-evaluasi sentinel + milestone review.
            if steps % 10 == 0:
                await self.sentinel.evaluate()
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

    async def _build_task(self, worker: Any, node: dict[str, Any],
                          mission: dict[str, Any]) -> TaskAssign:
        """Susun TaskAssign via worker.build_task; fallback duck-type minimal."""
        builder = getattr(worker, "build_task", None)
        if builder is not None:
            return await builder(node, mission)
        node_type = NodeType(str(node["node_type"]))
        return TaskAssign(
            node_id=str(node["id"]), node_type=node_type, title=str(node["title"]),
            acceptance_criteria=[str(a) for a in (node.get("acceptance_criteria") or [])],
            context_pack=ContextPack(
                mission_summary=str(mission.get("raw_input") or "")[:500],
                node_brief=str(node["title"]),
            ),
            skill_refs=[str(s) for s in (node.get("skill_refs") or [])],
            runner=NODE_TYPE_TO_RUNNER[node_type],
            attempt=int(node.get("attempt") or 0) + 1,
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

    async def _critique(self, node: dict[str, Any], mission: dict[str, Any],
                        result: TaskResult) -> bool:
        """Jalankan critic atas hasil worker; return True bila verdict lolos."""
        node_id = str(node["id"])
        ckind, cagent = self.divisions.critic_for(NodeType(str(node["node_type"])))
        critic = self.critics.get(ckind)
        if critic is None:
            # Wiring bug: fail-open agar misi tetap jalan, tapi event error terekam.
            await self.events.alog(
                "worker_missing", "error",
                {"node_id": node_id, "kind": ckind, "role": "critic", "agent": cagent},
            )
            return True
        ctask = TaskAssign(
            node_id=node_id, node_type=NodeType.QA, title=f"kritik: {node['title']}",
            acceptance_criteria=[str(a) for a in (node.get("acceptance_criteria") or [])],
            context_pack=ContextPack(
                mission_summary=str(mission.get("raw_input") or "")[:500],
                node_brief=(f"Hasil worker:\n{(result.output or '')[:1200]}\n"
                            f"Artifacts: {[a.path for a in result.artifacts]}"),
                file_refs=[],
            ),
            skill_refs=[], runner=Runner.NETWORK, attempt=1,
        )
        try:
            verdict = await critic.run_task(ctask)
        except Exception as exc:  # noqa: BLE001 — critic crash = verdict gagal
            await self.events.alog(
                "critic_error", "warn", {"node_id": node_id, "error": str(exc)[:200]}
            )
            return False
        return bool(verdict is not None and verdict.ok)

    async def _debate_or_arbitrate(self, node: dict[str, Any], mission: dict[str, Any],
                                   result: TaskResult, mission_task: TaskAssign) -> None:
        """Verdict critic gagal: ronde rework (debate) atau arbitrase murah."""
        node_id = str(node["id"])
        node_type = NodeType(str(node["node_type"]))
        depth = int(node.get("debate_depth") or 0)
        if depth < int(self.settings.swarm.debate.max_depth):
            # Ronde rework: verifying→failed→ready(attempt+1) + debate_depth+1.
            await asyncio.to_thread(self.dag.transition, node_id, NodeState.FAILED)
            await asyncio.to_thread(
                self.dag.transition, node_id, NodeState.READY, bump_attempt=True
            )
            fresh = await asyncio.to_thread(self.dag.get_node, node_id)
            await self.blackboard.apply(BlackboardDelta(
                node_id=node_id, version=int(fresh["version"]),
                fields={"debate_depth": depth + 1},
            ))
            await self._enqueue_node(node_id, node_type)
            await self.events.alog(
                "debate_round", "warn",
                {"node_id": node_id, "depth": depth + 1, "mission_id": mission["id"]},
            )
            return
        # Debat habis (E-SW-01): arbitrase LLM murah chain router, lane control.
        if await self._arbitrate(node, mission, result):
            await self._after_pass(node, mission, result, mission_task)
        else:
            await asyncio.to_thread(
                self.dag.transition, node_id, NodeState.FAILED,
                result_summary=(result.output or "")[:500],
            )
            await self._heal_failure(node, result, reason="E-SW-02-verdict-final")

    async def _arbitrate(self, node: dict[str, Any], mission: dict[str, Any],
                         result: TaskResult) -> bool:
        """Arbitrase JSON terstruktur {final: Decision, note}; True bila pass."""
        node_id = str(node["id"])
        prompt = (
            f"MISI: {str(mission.get('raw_input') or '')[:300]}\n"
            f"NODE: {node['title']} (tipe {node['node_type']},"
            f" debate_depth={int(node.get('debate_depth') or 0)})\n"
            f"ACCEPTANCE: {node.get('acceptance_criteria') or []}\n"
            f"HASIL WORKER: {(result.output or '')[:800]}\n"
            "Critic menolak hasil ini setelah ronde debat habis. Sebagai arbiter,"
            " putuskan final: pass (hasil layak dipakai) atau fail.\n"
        )
        try:
            # Catatan: task_id TIDAK dikirim ke engine — kolom llm_calls.task_id
            # punya FK ke task_queue(id) yang transien (baris sudah terpop).
            structured = await self.structured.generate(
                Arbitration, [{"role": "user", "content": prompt}],
                chain=list(self.settings.models.router), lane=Lane.CONTROL.value,
                mission_id=str(mission["id"]),
            )
        except Exception as exc:  # noqa: BLE001 — arbiter gagal → jalur healing
            await self.events.alog(
                "debate_arbitrated", "error", {"node_id": node_id, "error": str(exc)[:200]}
            )
            return False
        final = structured.value.final
        await self.events.alog(
            "debate_arbitrated", "info",
            {"node_id": node_id, "final": final.value, "note": structured.value.note[:200]},
        )
        return final == Decision.PASS

    async def _after_pass(self, node: dict[str, Any], mission: dict[str, Any],
                          result: TaskResult, mission_task: TaskAssign) -> None:
        """Verifying→passed + catat artefak/episodik/metrik/skill-helpful."""
        node_id = str(node["id"])
        mission_id = str(mission["id"])
        await asyncio.to_thread(
            self.dag.transition, node_id, NodeState.PASSED,
            result_summary=(result.output or "")[:500],
        )
        await self._record_artifacts(node_id, mission_id, result.artifacts)
        try:
            await self.episodic.write(
                kind="episodic", title=str(node["title"]),
                content=(result.output or "")[:500],
                mission_id=mission_id, task_id=node_id, success=90,
            )
        except Exception as exc:  # noqa: BLE001 — memori bantu, jangan gagalkan misi
            logger.warning("episodic.write gagal untuk node %s: %s", node_id, exc)
        await asyncio.to_thread(self.metrics.record, tasks_done=1)
        for name in mission_task.skill_refs or []:
            try:
                await asyncio.to_thread(self.ctx.registry.record_usage, name, node_id, True)
            except Exception as exc:  # noqa: BLE001 — skill tracking opsional
                logger.warning("record_usage skill %s gagal: %s", name, exc)

    async def _record_artifacts(self, task_id: str, mission_id: str,
                                artifacts: list[ArtifactRef]) -> None:
        """Rekam artefak worker (idempoten: INSERT OR REPLACE per task_id+kind)."""
        for art in artifacts:
            await self.db.aexecute(
                "INSERT OR REPLACE INTO artifacts"
                "(id, task_id, mission_id, kind, path, sha256, bytes_size,"
                " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (new_id("art"), task_id, mission_id, art.kind.value, art.path,
                 art.sha256, art.bytes_size, None, now_iso()),
            )

    async def _heal_failure(self, node: dict[str, Any], result: TaskResult,
                            *, reason: str | None = None) -> Any:
        """Self-healing node 'failed': kode E-XXX dari output → requeue/DLQ."""
        if reason is not None:
            error_code = reason
        else:
            match = RE_ERROR_CODE.match(result.output or "")
            error_code = match.group(0) if match else GENERIC_ERROR_CODE
        return await self.healing.handle_failure(
            node, error_code, attempt=int(node.get("attempt") or 0) + 1
        )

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
