"""vision_qa — critic media: penilaian rubrik visual aset via VLM (lane critic).

Alur run_task (ARCHITECTURE §6.6/§9.4 "Inspeksi visual 4 sudut", SCHEMAS §7):
  1. mission_id node dari dag_nodes (helper kecil, duplikat antar worker media);
  2. kumpulkan render PNG misi ini (maks jumlah sudut render dari
     ``settings.verification.asset_3d.render.angles``) -> path absolut via
     ``core.paths.resolve_read`` -> data URI base64;
  3. BILA ADA gambar: kirim sekali panggilan VLM multimodal — messages content
     list [{type:text, rubrik}, {type:image_url, data URI} per gambar] lewat
     ``StructuredOutput(ctx.engine, ctx.settings)`` dengan chain
     ``settings.models.vision`` + lane "critic". StructuredOutput memanggil
     engine.chat LANGSUNG (tanpa semantic cache — penilaian visual tidak
     boleh terkunci cache) lalu memvalidasi skema ``VisionScores``;
  4. BILA TIDAK ADA gambar (mis. hanya .glb): rubrik deterministik dari
     statistik validasi mesh — mesh_stats ok (vertices/faces > 0) -> skor
     penuh silhouette+artifacts, setengah bobot readability+texture; notes
     mencatat "rubrik statistik (tanpa render)";
  5. skor dijepit ke bobot rubrik per kriteria; total >= pass_threshold ->
     TaskResult ok; self_report_quality = total; event ``vision_rubric``
     (info, payload {node_id, scores, total}).

run_task TIDAK PERNAH raise: kegagalan -> TaskResult(ok=False, "E-XXX ...").
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

from pydantic import BaseModel

import core.paths as paths
from core.contracts import TaskAssign, TaskResult
from core.nimmesh import AllModelsFailed
from core.nimmesh.ensembles import self_consistency
from core.paths import PathViolation
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Chain VLM NIM untuk lane critic (self.chain() worker ini juga VLM, tapi
# rubrik visual wajib memakai chain role vision agar SSOT).
_VISION_CHAIN_ROLE = "vision"
# Kriteria rubrik yang diberi skor penuh pada jalur statistik tanpa render;
# kriteria lain (readability/texture) hanya setengah bobot.
_FULL_SCORE_KEYS = ("silhouette", "artifacts")
_NOTE_STATISTIK = "rubrik statistik (tanpa render)"


class VisionScores(BaseModel):
    """Hasil penilaian VLM: skor per kriteria rubrik + catatan singkat."""

    scores: dict[str, int]
    notes: str


def _fail(task: TaskAssign, output: str) -> TaskResult:
    """TaskResult gagal ringkas — run_task tidak pernah raise."""
    return TaskResult(node_id=task.node_id, attempt=task.attempt, ok=False, output=output)


class VisionQaWorker(BaseWorker):
    """Critic media lane critic untuk node qa (KIND node qa)."""

    KIND = "qa"
    DEFAULT_AGENT_ID = "worker_vision_qa"

    def __init__(self, ctx: WorkerContext, agent_id: str | None = None) -> None:
        super().__init__(ctx, agent_id or self.DEFAULT_AGENT_ID)

    async def run_task(self, task: TaskAssign) -> TaskResult:
        try:
            mission_id = await self._mission_id(task.node_id)
            if mission_id is None:
                return _fail(task, f"E-SW-04 node {task.node_id} tidak ada di dag_nodes")
            rubric = dict(self.ctx.settings.verification.asset_3d.vision_rubric)
            threshold = int(self.ctx.settings.verification.asset_3d.pass_threshold)
            b64_images = await self._mission_image_b64(mission_id)
            if b64_images:
                scores, notes = await self._score_via_vlm(task, mission_id, rubric, b64_images)
            else:
                scores, notes = await self._score_from_mesh_stats(mission_id, rubric)
            scores = self._clamp_scores(scores, rubric)
            total = sum(scores.values())
            await self.ctx.events.alog(
                "vision_rubric",
                "info",
                {"node_id": task.node_id, "scores": scores, "total": total},
            )
            max_score = sum(rubric.values())
            return TaskResult(
                node_id=task.node_id,
                attempt=task.attempt,
                ok=total >= threshold,
                output=f"total={total}/{max_score} {notes}",
                self_report_quality=total,
            )
        except StructuredOutputError as e:
            detail = "; ".join(e.errors)[-200:]
            return _fail(task, f"E-API-03 penilaian vision gagal: {detail}")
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
            logger.exception("vision_qa: kegagalan tak terduga node %s", task.node_id)
            return _fail(task, f"E-LOC-02 kegagalan tak terduga: {type(e).__name__}: {e}")

    # ------------------------------------------------------------------
    # Pengumpulan bahan penilaian
    # ------------------------------------------------------------------

    async def _mission_id(self, node_id: str) -> str | None:
        """mission_id node dari dag_nodes (helper kecil, duplikat antar worker)."""
        row = await self.ctx.db.aquery_one(
            "SELECT mission_id FROM dag_nodes WHERE id=?", (node_id,)
        )
        return None if row is None else str(row["mission_id"])

    async def _mission_image_b64(self, mission_id: str) -> list[str]:
        """Data URI base64 render PNG misi (maks sebanyak sudut render)."""
        max_images = len(self.ctx.settings.verification.asset_3d.render.angles)
        rows = await self.ctx.db.aquery_all(
            "SELECT path FROM artifacts WHERE mission_id=? AND kind='png'"
            " ORDER BY created_at ASC, id ASC LIMIT ?",
            (mission_id, max_images),
        )
        images: list[str] = []
        for row in rows:
            path = paths.resolve_read(str(row["path"]))
            try:
                data = await asyncio.to_thread(path.read_bytes)
            except OSError as e:
                # File hilang/korup: lewati, jangan gugurkan penilaian keseluruhan.
                logger.warning("vision_qa: gagal baca %s (%s) — dilewati", path, e)
                continue
            images.append(base64.b64encode(data).decode("ascii"))
        return images

    # ------------------------------------------------------------------
    # Jalur 1: penilaian VLM multimodal
    # ------------------------------------------------------------------

    async def _score_via_vlm(
        self,
        task: TaskAssign,
        mission_id: str,
        rubric: dict[str, int],
        b64_images: list[str],
    ) -> tuple[dict[str, int], str]:
        """Kirim rubrik + gambar ke VLM terstruktur (chain vision, lane critic)."""
        criteria = ", ".join(f"{k} (skor 0-{w})" for k, w in rubric.items())
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "Kamu critic visual QA aset game. Nilai kualitas visual "
                    f"gambar berikut dengan rubrik: {criteria}. "
                    "Beri skor integer per kriteria; notes = catatan singkat "
                    f"bahasa Indonesia.\nKonteks tugas: {task.context_pack.node_brief}"
                ),
            }
        ]
        for b64 in b64_images:
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}}
            )
        messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
        chain = list(getattr(self.ctx.settings.models, _VISION_CHAIN_ROLE))
        structured = StructuredOutput(self.ctx.engine, self.ctx.settings)
        # w6.2: misi hard/critical -> skor rubrik VLM via self-consistency
        # (mayoritas hash kanonik) — penilaian visual konsisten lintas sampel
        # jauh lebih tahan halusinasi VLM tunggal. Skema kecil: biaya terkendali.
        policy = await self.ensemble_policy(mission_id, task.attempt)
        n_raw = policy.get("n_samples", 1)
        n_samples = n_raw if isinstance(n_raw, int) else 1
        if n_samples > 1:
            value, votes, _valid = await self_consistency(
                structured,
                VisionScores,
                messages,
                chain=chain,
                n=n_samples,
                lane="critic",
                max_tokens=2048,
            )
            await self.ctx.events.alog(
                "vision_consensus",
                "info",
                {"node_id": task.node_id, "votes": votes, "n": n_samples},
            )
            return dict(value.scores), value.notes
        result = await structured.generate(
            VisionScores,
            messages,
            chain=chain,
            lane="critic",
            mission_id=mission_id,  # task_id tidak diset (aturan integrasi E-API-05)
        )
        return dict(result.value.scores), result.value.notes

    # ------------------------------------------------------------------
    # Jalur 2: rubrik deterministik dari statistik mesh (tanpa render)
    # ------------------------------------------------------------------

    async def _score_from_mesh_stats(
        self, mission_id: str, rubric: dict[str, int]
    ) -> tuple[dict[str, int], str]:
        """Skor rubrik dari validation mesh_stats artifact glb misi ini."""
        rows = await self.ctx.db.aquery_all(
            "SELECT validation FROM artifacts WHERE mission_id=? AND kind='glb'"
            " ORDER BY created_at DESC, id DESC",
            (mission_id,),
        )
        for row in rows:
            try:
                validation = json.loads(str(row["validation"] or "null"))
            except json.JSONDecodeError:
                continue
            stats = (validation or {}).get("mesh_stats") or {}
            vertices = int(stats.get("vertices") or 0)
            faces = int(stats.get("faces") or 0)
            if vertices > 0 and faces > 0:
                scores = {
                    key: weight if key in _FULL_SCORE_KEYS else weight // 2
                    for key, weight in rubric.items()
                }
                notes = f"{_NOTE_STATISTIK}: mesh ok vertices={vertices} faces={faces}"
                return scores, notes
        return {key: 0 for key in rubric}, f"{_NOTE_STATISTIK}: tidak ada mesh_stats valid"

    def _clamp_scores(self, raw: dict[str, int], rubric: dict[str, int]) -> dict[str, int]:
        """Jepit skor per kriteria rubrik ke [0, bobot]; kriteria hilang = 0."""
        clamped: dict[str, int] = {}
        for key, weight in rubric.items():
            try:
                value = int(raw.get(key, 0))
            except (TypeError, ValueError):
                value = 0
            clamped[key] = max(0, min(value, weight))
        return clamped
