"""asset_audio — worker specialist audio: naskah LLM -> TTS (guard local_tts).

Alur run_task (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-03):
  1. mission_id node dari dag_nodes (helper kecil, duplikat antar worker media);
  2. naskah voiceover LLM ringan TERSTRUKTUR (``NarrationText``: 2-4 kalimat
     + bahasa) via StructuredOutput — chain dari role generik
     ``settings.models.worker`` (``_PROMPT_CHAIN_ROLE``) karena self.chain()
     worker_asset_audio berisi slug ``local:*`` (runner lokal, bukan chat);
  3. ``async with ctx.guard.job("local_tts")`` mengelilingi
     ``AudioFactory.generate`` — sintesis edge-tts + normalize ffmpeg adalah
     job lokal berat (semaphore E-LOC-04); gate RMS silent ada di pabrik;
  4. ``record_artifacts`` + TaskResult ok (output .wav + validation rms_db).

run_task TIDAK PERNAH raise: kegagalan -> TaskResult(ok=False, "E-XXX ...").
"""

from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel

from assets.audio import AudioFactory
from assets.validators import AssetError
from core.contracts import TaskAssign, TaskResult
from core.edge_tts_client import EdgeTts
from core.ffmpeg_ctl import FFmpegCtl
from core.nimmesh import AllModelsFailed
from core.paths import PathViolation
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Role chain LLM chat ringan (self.chain() worker ini = slug local:*).
_PROMPT_CHAIN_ROLE = "worker"


class NarrationText(BaseModel):
    """Naskah voiceover hasil LLM: teks 2-4 kalimat + kode bahasa."""

    text: str
    lang: str = "id"


def _fail(task: TaskAssign, output: str) -> TaskResult:
    """TaskResult gagal ringkas — run_task tidak pernah raise."""
    return TaskResult(node_id=task.node_id, attempt=task.attempt, ok=False, output=output)


class AssetAudioWorker(BaseWorker):
    """Worker media lane worker_media untuk node asset_audio (narasi .wav)."""

    KIND = "asset_audio"
    DEFAULT_AGENT_ID = "worker_asset_audio"

    def __init__(
        self,
        ctx: WorkerContext,
        agent_id: str | None = None,
        *,
        tts: EdgeTts | None = None,
        ffmpeg: FFmpegCtl | None = None,
    ) -> None:
        super().__init__(ctx, agent_id or self.DEFAULT_AGENT_ID)
        # Komponen dapat di-inject supaya test 100% offline (pola assets/audio).
        self._factory = AudioFactory(ctx.settings, ctx.events, tts=tts, ffmpeg=ffmpeg)

    async def run_task(self, task: TaskAssign) -> TaskResult:
        try:
            mission_id = await self._mission_id(task.node_id)
            if mission_id is None:
                return _fail(task, f"E-SW-04 node {task.node_id} tidak ada di dag_nodes")
            narration = await self._narration(task, mission_id)
            rel_path = f"workspace/assets/audio/{task.node_id}.wav"
            # TTS + normalize = job lokal berat -> wajib guard (E-LOC-04).
            async with self.ctx.guard.job("local_tts", meta={"node_id": task.node_id}):
                ref = await self._factory.generate(
                    narration.text, rel_path=rel_path, lang=narration.lang
                )
            await self.record_artifacts(task.node_id, mission_id, [ref])
            return TaskResult(
                node_id=task.node_id,
                attempt=task.attempt,
                ok=True,
                output=f"audio {rel_path}",
                artifacts=[ref],
            )
        except AssetError as e:
            return _fail(task, f"{e.reason} {e.detail}")
        except StructuredOutputError as e:
            detail = "; ".join(e.errors)[-200:]
            return _fail(task, f"E-API-03 naskah narasi gagal: {detail}")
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
            logger.exception("asset_audio: kegagalan tak terduga node %s", task.node_id)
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

    async def _narration(self, task: TaskAssign, mission_id: str) -> NarrationText:
        """Naskah voiceover terstruktur; chain role generik worker (modul doc)."""
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": (
                    "Tulis naskah voiceover 2-4 kalimat untuk aset game dari "
                    f"tugas berikut.\nJudul: {task.title}\n"
                    f"Brief: {task.context_pack.node_brief}\n"
                    "text = naskah siap dibacakan; lang = kode bahasa (id/en)."
                ),
            }
        ]
        chain = list(getattr(self.ctx.settings.models, _PROMPT_CHAIN_ROLE))
        structured = StructuredOutput(self.ctx.engine, self.ctx.settings)
        result = await structured.generate(
            NarrationText,
            messages,
            chain=chain,
            lane="worker_media",
            mission_id=mission_id,  # task_id tidak diset (aturan integrasi E-API-05)
        )
        return result.value
