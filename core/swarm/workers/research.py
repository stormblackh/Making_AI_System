"""research — ResearchWorker: riset teknis ringkas menjadi report.md + claims
(W3-a, SCHEMAS §7, ARCHITECTURE §6.9 worker riset).

Alur run_task:
  1. output terstruktur ``ResearchReport`` (summary_md + claims) via gerbang
     ``core.structured_output`` (repair-pass E-API-03), lane ``worker_chat``;
  2. tulis ``workspace/code/<node_id>/report.md`` melalui PathJail (atomik);
  3. artifact ``md_report`` -> ``record_artifacts`` (idempoten per task+kind);
  4. memori episodik sukses (kind episodic, SCHEMAS §9);
  5. ``TaskResult(ok=True, output=summary_md dipotong 2000 char)``.

Kegagalan pabrik/eksekusi TIDAK pernah dilempar keluar ``run_task``: dikembalikan
sebagai ``TaskResult(ok=False, output="E-XXX ...")`` supaya pool yang memutuskan
pemulihan (ladder SelfHealing). ``task_id`` TIDAK PERNAH diset pada panggilan LLM
(E-API-05 — baris task_queue transien, FK llm_calls->task_queue); cukup mission_id.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

import core.paths as paths
from core.contracts import (
    ArtifactKind,
    CallMetrics,
    Claim,
    TaskAssign,
    TaskResult,
)
from core.nimmesh import AllModelsFailed
from core.nimmesh.ensembles import mixture_of_agents_structured
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Batas teknis (bukan parameter bisnis): potongan output TaskResult, potongan
# konten memori episodik, skor self-report riset (penilaian mutlak milik auditor,
# worker hanya memberi netral), dan batas output kegagalan.
OUTPUT_MAX_CHARS = 2000
EPISODIC_CONTENT_CHARS = 500
SELF_REPORT_QUALITY = 3
FAIL_OUTPUT_MAX_CHARS = 1500
MAX_OUTPUT_TOKENS = 4096  # sama dengan default BaseWorker.llm
EPISODIC_SUCCESS = 80


class ResearchReport(BaseModel):
    """Model lokal hasil riset (skema disuntik StructuredOutput ke prompt)."""

    summary_md: str
    claims: list[Claim]


def _fail(task: TaskAssign, code: str, message: str) -> TaskResult:
    """Susun TaskResult gagal: output diawali kode E-XXX (kolom retries.reason)."""
    return TaskResult(
        node_id=task.node_id,
        attempt=task.attempt,
        ok=False,
        output=f"{code} {message}"[:FAIL_OUTPUT_MAX_CHARS],
    )


class ResearchWorker(BaseWorker):
    """Worker riset: laporan markdown ringkas + klaim dengan tautan/verifikasi."""

    KIND = "research"

    def __init__(self, ctx: WorkerContext, agent_id: str = "worker_research_1") -> None:
        super().__init__(ctx, agent_id)

    @classmethod
    def make(cls, ctx: WorkerContext, idx: int = 1) -> ResearchWorker:
        """Factory kecil: agent_id ``worker_research_<idx>`` (agent_model_map)."""
        return cls(ctx, f"worker_research_{idx}")

    async def _mission_id(self, node_id: str) -> str | None:
        """mission_id milik node (query satu baris; node sintetis -> None)."""
        row = await self.ctx.db.aquery_one(
            "SELECT mission_id FROM dag_nodes WHERE id=?", (node_id,)
        )
        return str(row["mission_id"]) if row is not None else None

    async def run_task(self, task: TaskAssign) -> TaskResult:
        """Bungkus eksekusi: exception apa pun -> TaskResult(ok=False) E-XXX."""
        try:
            return await self._run(task)
        except StructuredOutputError as exc:
            return _fail(task, "E-API-03", f"output terstruktur gagal: {exc.errors[-1:]}")
        except AllModelsFailed as exc:
            return _fail(task, "E-API-01", f"seluruh model rantai gagal: {exc.models}")
        except paths.PathViolation as exc:
            await self.ctx.events.alog(
                "path_violation", "security", {"node_id": task.node_id, "path": exc.path}
            )
            return _fail(task, "E-SW-03", f"path ilegal: {exc}")
        except Exception as exc:  # noqa: BLE001 — jangan pernah raise keluar run_task
            logger.exception("research worker gagal node %s", task.node_id)
            return _fail(task, "E-LOC-01", f"galat eksekusi tak terduga: {exc!r}")

    async def _run(self, task: TaskAssign) -> TaskResult:
        mission_id = await self._mission_id(task.node_id)
        gate = StructuredOutput(self.ctx.engine, self.ctx.settings)
        messages = [
            {
                "role": "system",
                "content": (
                    "Kamu worker riset teknis MAIS. Tulis laporan riset ringkas "
                    "dalam markdown, langsung ke inti, tanpa basa-basi. Setiap "
                    "klaim penting WAJIB masuk daftar claims dengan format "
                    '{"text": str, "url": str|null, "verified": bool} '
                    "(url boleh null bila tidak ada sumber)."
                ),
            },
            {"role": "user", "content": self._task_prompt(task)},
        ]
        # w6.1: misi hard/critical + moa aktif -> Mixture-of-Agents TERSTRUKTUR:
        # layer-1 beberapa model menulis laporan paralel -> layer-2 synthesizer
        # menggabungkan yang terbaik (skema sama, falloff ke draf pertama).
        policy = await self.ensemble_policy(mission_id, task.attempt)
        if bool(policy.get("moa")) and self.ctx.settings.ensembles.moa_enabled:
            layer1: list[list[str]] = []
            for chain in (self.chain(), self.ctx.settings.models.coder,
                          self.ctx.settings.models.worker):
                if chain and chain not in layer1:
                    layer1.append(chain)
            report, result = await mixture_of_agents_structured(
                gate,
                ResearchReport,
                messages,
                layer1[:3],
                self.ctx.settings.models.summarizer,
                lane="worker_chat",
                max_tokens=MAX_OUTPUT_TOKENS,
            )
            await self.ctx.events.alog(
                "research_moa",
                "info",
                {"node_id": task.node_id, "models": len(layer1[:3])},
            )
        else:
            result = await gate.generate(
                ResearchReport,
                messages,
                chain=self.chain(),
                lane="worker_chat",
                mission_id=mission_id,
                max_tokens=MAX_OUTPUT_TOKENS,
            )
            report = result.value

        rel = f"{self.ctx.settings.paths.workspace}code/{task.node_id}/report.md"
        target = paths.resolve_write(rel)
        paths.atomic_write_text(target, report.summary_md)

        ref = self.artifact_ref(
            ArtifactKind.MD_REPORT, rel, validation={"claims": len(report.claims)}
        )
        await self.record_artifacts(task.node_id, mission_id or "", [ref])

        await self.ctx.episodic.write(
            kind="episodic",
            title=f"riset: {task.title}",
            content=report.summary_md[:EPISODIC_CONTENT_CHARS],
            mission_id=mission_id,
            task_id=task.node_id,
            success=EPISODIC_SUCCESS,
        )
        return TaskResult(
            node_id=task.node_id,
            attempt=task.attempt,
            ok=True,
            output=report.summary_md[:OUTPUT_MAX_CHARS],
            artifacts=[ref],
            claims=report.claims,
            metrics=CallMetrics(
                prompt_tokens=int(result.chat_result.prompt_tokens),
                output_tokens=int(result.chat_result.output_tokens),
                latency_ms=int(result.chat_result.latency_ms),
                retries=max(0, result.attempts - 1),
            ),
            self_report_quality=SELF_REPORT_QUALITY,
        )

    def _task_prompt(self, task: TaskAssign) -> str:
        """Susun konteks tugas ringkas (anti context-overflow E-SW-02)."""
        pack = task.context_pack
        lines = [
            f"Judul tugas: {task.title}",
            f"Ringkasan misi: {pack.mission_summary}",
            f"Brief node: {pack.node_brief}",
        ]
        if pack.prior_verdicts:
            lines.append(
                "Masukan percobaan sebelumnya:\n" + "\n".join(pack.prior_verdicts)
            )
        if pack.memory_hits:
            lines.append("Memori relevan:\n" + "\n".join(pack.memory_hits))
        if pack.file_refs:
            lines.append("File tersedia: " + ", ".join(f.path for f in pack.file_refs))
        if task.skill_refs:
            lines.append("Skill relevan: " + ", ".join(task.skill_refs))
        return "\n\n".join(lines)
