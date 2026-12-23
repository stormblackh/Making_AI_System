"""asset_2d — worker specialist aset 2D: prompt-refine LLM -> pabrik Art2D.

Alur run_task (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-01/03):
  1. mission_id node dari tabel dag_nodes (helper kecil, duplikat antar
     worker media sesuai spesifikasi integrasi);
  2. prompt-refine LLM ringan TERSTRUKTUR (``ImagePrompt``) via StructuredOutput
     — chain diambil dari role generik ``settings.models.worker``
     (``_PROMPT_CHAIN_ROLE``), BUKAN ``self.chain()``: agent worker_asset_2d
     terpetakan ke slug ``pollinations:*`` yang tidak valid untuk chat;
  3. ``Art2D.generate`` (chain FLUX + validasi konten + regen bermutasi).
     Pollinations adalah NETWORK call, bukan job lokal berat -> TANPA
     ``ctx.guard.job`` (semaphore hanya untuk blender/ffmpeg/tts lokal);
  4. ``record_artifacts`` (idempoten per task_id+kind) + TaskResult ok.

run_task TIDAK PERNAH raise: semua kegagalan dikembalikan sebagai
``TaskResult(ok=False, output="E-XXX ...")`` supaya pool bisa menangani
pemulihan (SelfHealing ladder) tanpa try/except tambahan.
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel

from assets.art2d import Art2D
from assets.validators import AssetError
from core.contracts import TaskAssign, TaskResult
from core.nimmesh import AllModelsFailed
from core.paths import PathViolation
from core.pollinations_client import PollinationsClient
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Role chain untuk panggilan LLM chat ringan. self.chain() worker asset_2d
# berisi slug pollinations:* (image runner) sehingga prompt-refine wajib
# memakai chain role generik worker NIM.
_PROMPT_CHAIN_ROLE = "worker"


class ImagePrompt(BaseModel):
    """Hasil prompt-refine LLM: prompt positif + hal yang harus dihindari."""

    prompt: str
    negative: str = ""


def _fail(task: TaskAssign, output: str) -> TaskResult:
    """TaskResult gagal ringkas — run_task tidak pernah raise."""
    return TaskResult(node_id=task.node_id, attempt=task.attempt, ok=False, output=output)


class Asset2DWorker(BaseWorker):
    """Worker media lane worker_media untuk node asset_2d (gambar PNG)."""

    KIND = "asset_2d"
    DEFAULT_AGENT_ID = "worker_asset_2d"

    def __init__(
        self,
        ctx: WorkerContext,
        agent_id: str | None = None,
        *,
        client: PollinationsClient | None = None,
    ) -> None:
        super().__init__(ctx, agent_id or self.DEFAULT_AGENT_ID)
        # Klien dapat di-inject supaya test 100% offline (pola assets/art2d).
        self._art = Art2D(ctx.settings, ctx.events, client=client)

    async def run_task(self, task: TaskAssign) -> TaskResult:
        try:
            mission_id = await self._mission_id(task.node_id)
            if mission_id is None:
                return _fail(task, f"E-SW-04 node {task.node_id} tidak ada di dag_nodes")
            refined = await self._refine_prompt(task, mission_id)
            prompt = refined.prompt
            if refined.negative:
                prompt = f"{prompt}. Hindari: {refined.negative}"
            rel_path = f"workspace/assets/images/{task.node_id}.png"
            # Network call (bukan job lokal berat) -> tanpa ResourceGuard.
            ref = await self._art.generate(
                prompt, rel_path=rel_path, seed=hash(task.node_id) % 2**31
            )
            await self.record_artifacts(task.node_id, mission_id, [ref])
            return TaskResult(
                node_id=task.node_id,
                attempt=task.attempt,
                ok=True,
                output=f"image {rel_path}",
                artifacts=[ref],
            )
        except AssetError as e:
            return _fail(task, f"{e.reason} {e.detail}")
        except StructuredOutputError as e:
            detail = "; ".join(e.errors)[-200:]
            return _fail(task, f"E-API-03 prompt-refine gagal: {detail}")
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
            logger.exception("asset_2d: kegagalan tak terduga node %s", task.node_id)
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

    async def _refine_prompt(self, task: TaskAssign, mission_id: str) -> ImagePrompt:
        """Prompt-refine terstruktur; chain role generik worker (lihat modul doc)."""
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    "Rumuskan prompt generasi gambar 2D untuk aset game dari "
                    f"tugas berikut.\nJudul: {task.title}\n"
                    f"Brief: {task.context_pack.node_brief}\n"
                    "prompt = deskripsi visual padat (bahasa Inggris); "
                    "negative = hal yang harus dihindari."
                ),
            }
        ]
        chain = list(getattr(self.ctx.settings.models, _PROMPT_CHAIN_ROLE))
        structured = StructuredOutput(self.ctx.engine, self.ctx.settings)
        result = await structured.generate(
            ImagePrompt,
            messages,
            chain=chain,
            lane="worker_media",
            mission_id=mission_id,  # task_id tidak diset (aturan integrasi E-API-05)
        )
        return result.value
