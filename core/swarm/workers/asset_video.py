"""asset_video — worker specialist video: slideshow ffmpeg dari PNG misi.

Alur run_task (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-03):
  1. mission_id node dari dag_nodes (helper kecil, duplikat antar worker media);
  2. kumpulkan gambar sumber: baris artifacts kind='png' milik misi ini ->
     path absolut via ``core.paths.resolve_read`` (PathJail);
  3. ``async with ctx.guard.job("ffmpeg")`` mengelilingi ``VideoFactory.generate``
     — encode ffmpeg adalah job lokal berat (semaphore E-LOC-04). Tanpa model
     3D sumber, pabrik otomatis jatuh ke jalur fallback slideshow (blender
     camera-rig dilewati; brief ringkas = judul node, TANPA panggilan LLM);
  4. ``record_artifacts`` + TaskResult ok (output .mp4 + validation durasi).

Misi tanpa PNG sama sekali -> pabrik raise AssetError E-MED-02 -> TaskResult
ok=False (tidak ada sumber slideshow). run_task TIDAK PERNAH raise.
"""

from __future__ import annotations

import logging
from pathlib import Path

import core.paths as paths
from assets.validators import AssetError
from assets.video import VideoFactory
from core.blender_ctl import BlenderCtl
from core.contracts import TaskAssign, TaskResult
from core.ffmpeg_ctl import FFmpegCtl
from core.paths import PathViolation
from core.pollinations_client import PollinationsClient
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")


def _fail(task: TaskAssign, output: str) -> TaskResult:
    """TaskResult gagal ringkas — run_task tidak pernah raise."""
    return TaskResult(node_id=task.node_id, attempt=task.attempt, ok=False, output=output)


class AssetVideoWorker(BaseWorker):
    """Worker media lane worker_media untuk node asset_video (slideshow .mp4)."""

    KIND = "asset_video"
    DEFAULT_AGENT_ID = "worker_asset_video"

    def __init__(
        self,
        ctx: WorkerContext,
        agent_id: str | None = None,
        *,
        blender: BlenderCtl | None = None,
        ffmpeg: FFmpegCtl | None = None,
        client: PollinationsClient | None = None,
    ) -> None:
        super().__init__(ctx, agent_id or self.DEFAULT_AGENT_ID)
        # Komponen dapat di-inject supaya test 100% offline (pola assets/video).
        self._factory = VideoFactory(
            ctx.settings, ctx.events, blender=blender, ffmpeg=ffmpeg, client=client
        )

    async def run_task(self, task: TaskAssign) -> TaskResult:
        try:
            mission_id = await self._mission_id(task.node_id)
            if mission_id is None:
                return _fail(task, f"E-SW-04 node {task.node_id} tidak ada di dag_nodes")
            images = await self._mission_images(mission_id)
            rel_path = f"workspace/assets/video/{task.node_id}.mp4"
            # Encode ffmpeg = job lokal berat -> wajib guard (E-LOC-04).
            async with self.ctx.guard.job("ffmpeg", meta={"node_id": task.node_id}):
                ref = await self._factory.generate(
                    task.title, rel_path=rel_path, images=images
                )
            await self.record_artifacts(task.node_id, mission_id, [ref])
            return TaskResult(
                node_id=task.node_id,
                attempt=task.attempt,
                ok=True,
                output=f"video {rel_path}",
                artifacts=[ref],
            )
        except AssetError as e:
            return _fail(task, f"{e.reason} {e.detail}")
        except PathViolation as e:
            await self.ctx.events.alog(
                "path_violation",
                "security",
                {"node_id": task.node_id, "path": e.path, "reason": e.reason},
            )
            return _fail(task, f"E-SW-03 path ilegal: {e.path} ({e.reason})")
        except Exception as e:  # noqa: BLE001 — worker tidak boleh menggugurkan pool
            logger.exception("asset_video: kegagalan tak terduga node %s", task.node_id)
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

    async def _mission_images(self, mission_id: str) -> list[Path]:
        """Path absolut seluruh PNG milik misi (input slideshow, urut waktu)."""
        rows = await self.ctx.db.aquery_all(
            "SELECT path FROM artifacts WHERE mission_id=? AND kind='png'"
            " ORDER BY created_at ASC, id ASC",
            (mission_id,),
        )
        return [paths.resolve_read(str(row["path"])) for row in rows]
