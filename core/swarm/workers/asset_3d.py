"""asset_3d — worker specialist aset 3D: brief LLM -> pabrik ThreeD (guard blender).

Alur run_task (ARCHITECTURE §6.6, EDGE_CASES §3.2 E-MED-02):
  1. mission_id node dari dag_nodes (helper kecil, duplikat antar worker media);
  2. brief LLM ringan TERSTRUKTUR (``ThreeDBrief``: primitive + description)
     via StructuredOutput — chain dari role generik ``settings.models.worker``
     (``_PROMPT_CHAIN_ROLE``) karena self.chain() worker_asset_3d berisi slug
     ``local:*`` (runner lokal, bukan model chat);
  3. ``async with ctx.guard.job("blender")`` mengelilingi panggilan pabrik —
     blender headless adalah job lokal berat (semaphore E-LOC-04), dan jalur
     fallback primitive_mesh dijalankan di dalam slot yang sama;
  4. ``record_artifacts`` + TaskResult ok (output .glb + validation mesh_stats).

run_task TIDAK PERNAH raise: kegagalan -> TaskResult(ok=False, "E-XXX ...").
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel

from assets.three_d import ThreeD
from assets.validators import AssetError
from core.blender_ctl import BlenderCtl
from core.contracts import TaskAssign, TaskResult
from core.nimmesh import AllModelsFailed
from core.paths import PathViolation
from core.pollinations_client import PollinationsClient
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext
from core.trimesh_validator import TrimeshValidator

logger = logging.getLogger("mais.worker")

# Role chain LLM chat ringan (self.chain() worker ini = slug local:*).
_PROMPT_CHAIN_ROLE = "worker"
# Primitive yang dikenal pipeline 3D (Blender bpy + fallback trimesh).
_PRIMITIVES = ("cube", "cylinder", "sphere", "icosphere")
_DEFAULT_PRIMITIVE = "cube"


class ThreeDBrief(BaseModel):
    """Brief 3D hasil LLM: pilihan primitive + deskripsi bentuk aset."""

    primitive: str
    description: str


def _fail(task: TaskAssign, output: str) -> TaskResult:
    """TaskResult gagal ringkas — run_task tidak pernah raise."""
    return TaskResult(node_id=task.node_id, attempt=task.attempt, ok=False, output=output)


class Asset3DWorker(BaseWorker):
    """Worker media lane worker_media untuk node asset_3d (mesh .glb)."""

    KIND = "asset_3d"
    DEFAULT_AGENT_ID = "worker_asset_3d"

    def __init__(
        self,
        ctx: WorkerContext,
        agent_id: str | None = None,
        *,
        blender: BlenderCtl | None = None,
        mesh_validator: TrimeshValidator | None = None,
        client: PollinationsClient | None = None,
    ) -> None:
        super().__init__(ctx, agent_id or self.DEFAULT_AGENT_ID)
        # Komponen dapat di-inject supaya test 100% offline (pola assets/three_d).
        self._factory = ThreeD(
            ctx.settings, ctx.events, blender=blender, mesh_validator=mesh_validator, client=client
        )

    async def run_task(self, task: TaskAssign) -> TaskResult:
        try:
            mission_id = await self._mission_id(task.node_id)
            if mission_id is None:
                return _fail(task, f"E-SW-04 node {task.node_id} tidak ada di dag_nodes")
            brief = await self._brief_3d(task, mission_id)
            primitive = self._normalize_primitive(brief.primitive)
            rel_path = f"workspace/assets/models/{task.node_id}.glb"
            # Job lokal berat (blender render / ekspor mesh) -> wajib guard.
            async with self.ctx.guard.job("blender", meta={"node_id": task.node_id}):
                ref = await self._factory.generate(
                    f"{brief.description} primitive {primitive}",
                    rel_path=rel_path,
                    primitive=primitive,
                )
            await self.record_artifacts(task.node_id, mission_id, [ref])
            return TaskResult(
                node_id=task.node_id,
                attempt=task.attempt,
                ok=True,
                output=f"model {rel_path}",
                artifacts=[ref],
            )
        except AssetError as e:
            return _fail(task, f"{e.reason} {e.detail}")
        except StructuredOutputError as e:
            detail = "; ".join(e.errors)[-200:]
            return _fail(task, f"E-API-03 brief 3D gagal: {detail}")
        except AllModelsFailed as e:
            return _fail(task, f"E-API-04 seluruh model chain gagal: {e.models}")
        except PathViolation as e:
            await self.ctx.events.alog(
                "path_violation",
                "security",
                {"node_id": task.node_id, "path": e.path, "reason": e.reason},
            )
            return _fail(task, f"E-SW-03 path ilegal: {e.path} ({e.reason})")
        except Exception as e:  # noqa: BLE001 — worker tidak boleh menggugurkan pool
            logger.exception("asset_3d: kegagalan tak terduga node %s", task.node_id)
            return _fail(task, f"E-LOC-02 kegagalan tak terduga: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _mission_id(self, node_id: str) -> str | None:
        """mission_id node dari dag_nodes (helper kecil, duplikat antar worker)."""
        row = await self.ctx.db.aquery_one(
            "SELECT mission_id FROM dag_nodes WHERE id=?", (node_id,)
        )
        return None if row is None else str(row["mission_id"])

    async def _brief_3d(self, task: TaskAssign, mission_id: str) -> ThreeDBrief:
        """Brief 3D terstruktur; chain role generik worker (lihat modul doc)."""
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    "Pilih primitive dan deskripsikan bentuk aset 3D game dari "
                    f"tugas berikut.\nJudul: {task.title}\n"
                    f"Brief: {task.context_pack.node_brief}\n"
                    f"primitive = salah satu dari {', '.join(_PRIMITIVES)}; "
                    "description = 1-2 kalimat bentuk/proporsi aset."
                ),
            }
        ]
        chain = list(getattr(self.ctx.settings.models, _PROMPT_CHAIN_ROLE))
        structured = StructuredOutput(self.ctx.engine, self.ctx.settings)
        result = await structured.generate(
            ThreeDBrief,
            messages,
            chain=chain,
            lane="worker_media",
            mission_id=mission_id,  # task_id tidak diset (aturan integrasi E-API-05)
        )
        return result.value

    def _normalize_primitive(self, primitive: str) -> str:
        """Cek primitive hasil LLM; nilai asing jatuh ke default (bukan gagal)."""
        value = primitive.strip().lower()
        if value in _PRIMITIVES:
            return value
        logger.warning(
            "asset_3d: primitive %r tidak dikenal -> pakai %r", primitive, _DEFAULT_PRIMITIVE
        )
        return _DEFAULT_PRIMITIVE
