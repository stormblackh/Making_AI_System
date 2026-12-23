"""debate — pipeline verdict node: kritik → debat → arbitrase → resolusi (W5-d).

Diekstrak dari core/swarm/pool.py APA ADANYA (CONVENTIONS §1 file < 400 baris;
README deviasi #13). DebateRunner memiliki seluruh siklus verdict SETELAH
worker menghasilkan output (spec W3-c / E-SW-01):
  a. critique: critic divisi menilai hasil worker (fail-open bila critic
     tidak terdaftar — wiring bug terekam sebagai event worker_missing);
  b. debate_or_arbitrate: ronde rework (debate) selama debate_depth <
     settings.swarm.debate.max_depth — verifying→failed→ready(attempt+1),
     debate_depth+1 di blackboard, node kembali ke antrean;
  c. arbitrate: debat habis → arbitrase LLM murah, StructuredOutput
     ``Arbitration {final, note}`` via chain router (lane control);
  d. resolusi: after_pass (rekam artefak/episodik/metrik/skill-helpful)
     atau heal_failure → self-healing requeue/DLQ (eskalasi DLQ setelah
     retry habis; entry yang sama dipakai pool untuk kegagalan worker).
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import (
    ArtifactRef,
    BlackboardDelta,
    ContextPack,
    Decision,
    Lane,
    NodeState,
    NodeType,
    Runner,
    TaskAssign,
    TaskResult,
)
from core.ids import new_id, now_iso
from core.memory import EpisodicMemory
from core.observability.metrics_hourly import MetricsHourly
from core.self_healing import SelfHealing
from core.state.blackboard import BlackboardKeeper
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.structured_output import StructuredOutput
from core.swarm.divisions import DivisionHead
from core.swarm.worker_base import WorkerContext

logger = logging.getLogger("mais.debate")

GENERIC_ERROR_CODE = "E-SW-00"  # kode bila output worker tanpa kode E-XXX
RE_ERROR_CODE = re.compile(r"^E-[A-Z]+-\d+")  # kode error E-XXX di awal output

# Callback antre-ulang node milik SwarmPool (bobot lane dari settings).
EnqueueFn = Callable[[str, NodeType], Awaitable[None]]


class Arbitration(BaseModel):
    """Keputusan arbiter murah setelah debat mencapai max_depth (E-SW-01)."""

    final: Decision
    note: str


class DebateRunner:
    """Mesin verdict node: kritik → ronde debat → arbitrase → resolusi.

    Dependensi disuntik utuh oleh SwarmPool (repo & layanan yang sama);
    ``enqueue`` adalah callback antre-ulang milik pool agar bobot lane
    tetap satu sumber kebenaran (dipakai juga jalur media-freeze pool).
    """

    def __init__(
        self,
        settings: Settings,
        db: Database,
        dag: DagRepo,
        events: EventsRepo,
        structured: StructuredOutput,
        ctx: WorkerContext,
        episodic: EpisodicMemory,
        metrics: MetricsHourly,
        divisions: DivisionHead,
        blackboard: BlackboardKeeper,
        critics: dict[str, Any],
        healing: SelfHealing,
        *,
        enqueue: EnqueueFn,
    ) -> None:
        self.settings = settings
        self.db = db
        self.dag = dag
        self.events = events
        self.structured = structured
        self.ctx = ctx
        self.episodic = episodic
        self.metrics = metrics
        self.divisions = divisions
        self.blackboard = blackboard
        self.critics = critics
        self.healing = healing
        self.enqueue = enqueue

    async def critique(self, node: dict[str, Any], mission: dict[str, Any],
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

    async def debate_or_arbitrate(self, node: dict[str, Any], mission: dict[str, Any],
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
            assert fresh is not None  # baru di-transition ke READY — node pasti ada
            await self.blackboard.apply(BlackboardDelta(
                node_id=node_id, version=int(fresh["version"]),
                fields={"debate_depth": depth + 1},
            ))
            await self.enqueue(node_id, node_type)
            await self.events.alog(
                "debate_round", "warn",
                {"node_id": node_id, "depth": depth + 1, "mission_id": mission["id"]},
            )
            return
        # Debat habis (E-SW-01): arbitrase LLM murah chain router, lane control.
        if await self.arbitrate(node, mission, result):
            await self.after_pass(node, mission, result, mission_task)
        else:
            await asyncio.to_thread(
                self.dag.transition, node_id, NodeState.FAILED,
                result_summary=(result.output or "")[:500],
            )
            await self.heal_failure(node, result, reason="E-SW-02-verdict-final")

    async def arbitrate(self, node: dict[str, Any], mission: dict[str, Any],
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

    async def after_pass(self, node: dict[str, Any], mission: dict[str, Any],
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

    async def heal_failure(self, node: dict[str, Any], result: TaskResult,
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
