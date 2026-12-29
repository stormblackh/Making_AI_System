"""auditor — AuditorWorker: critic audit hasil node menjadi Verdict (W3-a,
SCHEMAS §7 verdict, ARCHITECTURE §6.2 Division Heads/Critics).

TaskAssign-nya disusun pool: hasil worker (kode/artefak/stderr) dibungkus di
``context_pack.node_brief``; percakapan debat sebelumnya ada di
``prior_verdicts`` (debate_depth = jumlah prior — cap milik pool/orchestrator).

Alur run_task:
  1. output terstruktur ``AuditVerdict`` (decision + rubric + critique +
     evidence) via gerbang ``core.structured_output``, lane ``critic``;
  2. map ke kontrak ``core.contracts.Verdict`` (bentuk sama, dipakai pool);
  3. TaskResult(ok=(decision == pass), output=JSON verdict,
     self_report_quality=total rubric) — TIDAK menulis file/artefak.

``task_id`` tidak pernah diset pada panggilan LLM (E-API-05); cukup mission_id.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel

from core.contracts import (
    CallMetrics,
    Decision,
    TaskAssign,
    TaskResult,
    Verdict,
)
from core.nimmesh import AllModelsFailed
from core.nimmesh.ensembles import self_consistency
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Batas teknis (bukan parameter bisnis): potongan konten memori & output gagal.
EPISODIC_CONTENT_CHARS = 500
FAIL_OUTPUT_MAX_CHARS = 1500
MAX_OUTPUT_TOKENS = 4096  # sama dengan default BaseWorker.llm
EPISODIC_SUCCESS = 80


class AuditVerdict(BaseModel):
    """Model lokal hasil audit (skema disuntik StructuredOutput ke prompt)."""

    decision: Decision
    rubric: dict[str, int]
    critique: str = ""
    evidence: list[str] = []


def _fail(task: TaskAssign, code: str, message: str) -> TaskResult:
    """Susun TaskResult gagal: output diawali kode E-XXX (kolom retries.reason)."""
    return TaskResult(
        node_id=task.node_id,
        attempt=task.attempt,
        ok=False,
        output=f"{code} {message}"[:FAIL_OUTPUT_MAX_CHARS],
    )


class AuditorWorker(BaseWorker):
    """Critic kode: menilai hasil worker dengan rubrik dan bukti eksekusi."""

    KIND = "qa"

    def __init__(self, ctx: WorkerContext, agent_id: str = "head_qa_sre") -> None:
        super().__init__(ctx, agent_id)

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
        except Exception as exc:  # noqa: BLE001 — jangan pernah raise keluar run_task
            logger.exception("auditor worker gagal node %s", task.node_id)
            return _fail(task, "E-LOC-01", f"galat eksekusi tak terduga: {exc!r}")

    async def _run(self, task: TaskAssign) -> TaskResult:
        mission_id = await self._mission_id(task.node_id)
        gate = StructuredOutput(self.ctx.engine, self.ctx.settings)
        messages = [
            {
                "role": "system",
                "content": (
                    "Kamu critic QA/SRE MAIS. Audit hasil worker berdasar "
                    "BUKTI EKSEKUSI (kode, test, log), bukan asumsi. Nilai "
                    "rubric dengan bilangan bulat: correctness 0-3, tests "
                    "0-3, style 0-2, docs 0-2. decision salah satu dari: "
                    "pass | fail | needs_rework | escalate. critique wajib "
                    "actionable dan ringkas; evidence berisi path/log yang "
                    "menjadi dasar penilaian."
                ),
            },
            {"role": "user", "content": self._task_prompt(task)},
        ]
        # w6.1: misi hard/critical -> self-consistency voting atas verdict
        # (critic yang konsisten lintas sampah jauh lebih andal; mayoritas
        # hash kanonik — persis kasus pakai Self-Consistency, output kecil).
        votes = 1
        policy = await self.ensemble_policy(mission_id, task.attempt)
        n_samples_raw = policy.get("n_samples", 1)
        n_samples = n_samples_raw if isinstance(n_samples_raw, int) else 1
        if n_samples > 1:
            value, votes, _valid = await self_consistency(
                gate,
                AuditVerdict,
                messages,
                chain=self.chain(),
                n=n_samples,
                lane="critic",
                max_tokens=MAX_OUTPUT_TOKENS,
            )
            await self.ctx.events.alog(
                "auditor_consensus",
                "info",
                {"node_id": task.node_id, "votes": votes, "n": n_samples},
            )
            audit, result = value, None
        else:
            result = await gate.generate(
                AuditVerdict,
                messages,
                chain=self.chain(),
                lane="critic",
                mission_id=mission_id,
                max_tokens=MAX_OUTPUT_TOKENS,
            )
            audit = result.value
        verdict = Verdict(
            node_id=task.node_id,
            decision=audit.decision,
            rubric=audit.rubric,
            critique=audit.critique,
            debate_depth=len(task.context_pack.prior_verdicts),
            evidence=audit.evidence,
        )
        ok = verdict.decision == Decision.PASS
        if ok:
            await self.ctx.episodic.write(
                kind="episodic",
                title=f"audit pass: {task.title}",
                content=(audit.critique or verdict.decision.value)[
                    :EPISODIC_CONTENT_CHARS
                ],
                mission_id=mission_id,
                task_id=task.node_id,
                success=EPISODIC_SUCCESS,
            )
        if result is not None:
            metrics = CallMetrics(
                prompt_tokens=int(result.chat_result.prompt_tokens),
                output_tokens=int(result.chat_result.output_tokens),
                latency_ms=int(result.chat_result.latency_ms),
                retries=max(0, result.attempts - 1),
            )
        else:
            # mode konsensus w6.1: n sampel divote; retries = suara pemenang
            metrics = CallMetrics(retries=votes)
        return TaskResult(
            node_id=task.node_id,
            attempt=task.attempt,
            ok=ok,
            output=verdict.model_dump_json(),
            metrics=metrics,
            self_report_quality=sum(audit.rubric.values()),
        )

    def _task_prompt(self, task: TaskAssign) -> str:
        """Susun konteks audit ringkas (node_brief berisi hasil worker)."""
        pack = task.context_pack
        lines = [
            f"Judul node: {task.title}",
            f"Ringkasan misi: {pack.mission_summary}",
            f"Hasil worker yang diaudit:\n{pack.node_brief}",
        ]
        if task.acceptance_criteria:
            lines.append("Acceptance:\n- " + "\n- ".join(task.acceptance_criteria))
        if pack.prior_verdicts:
            lines.append(
                "Verdict/percakapan debat sebelumnya:\n"
                + "\n".join(pack.prior_verdicts)
            )
        if pack.file_refs:
            lines.append("File tersedia: " + ", ".join(f.path for f in pack.file_refs))
        if pack.memory_hits:
            lines.append("Memori relevan:\n" + "\n".join(pack.memory_hits))
        return "\n\n".join(lines)
