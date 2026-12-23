"""skill_author — SkillAuthorWorker: auto-authoring SKILL.md dari proposal
(W3-a, SCHEMAS §11, ARCHITECTURE §6.9 Pilar 9).

TaskAssign-nya membawa ``SkillProposal`` (JSON) di ``context_pack.node_brief``;
bila teks bebas, dibungkus jadi proposal (trigger prompt_pattern, draft_name =
judul node di-slugify kebab-case).

Alur run_task:
  1. parse proposal (fallback: bungkus teks bebas);
  2. ``SkillAuthor.author`` — validasi nama, quality gate, dedup embedding,
     tulis ``skills/_auto/<name>/SKILL.md`` + sinkron registry;
  3. status draft -> mini-regress (simulasi smoke LLM lane control; jawab
     'PASS') -> lulus -> ``mark_active``; gagal/error smoke tidak menggugurkan
     tugas (draft tetap deliverable sah);
  4. TaskResult ok=True berisi JSON hasil (status draft|active|rejected).

Proposal duplikat/invalid -> status ``rejected`` TETAP ok=True (authoring
idempoten; pool tidak perlu requeue). ``task_id`` tidak pernah diset pada
panggilan LLM (E-API-05); cukup mission_id.
"""

from __future__ import annotations

import json
import logging
import re

from pydantic import ValidationError

from core.contracts import (
    SkillProposal,
    SkillProposalTrigger,
    TaskAssign,
    TaskResult,
)
from core.nimmesh import AllModelsFailed
from core.skills.author import SkillAuthor
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

_KEBAB_MAX = 64  # SCHEMAS §11: draft_name kebab-case <= 64 char
EPISODIC_CONTENT_CHARS = 500
FAIL_OUTPUT_MAX_CHARS = 1500

# Skor self-report per hasil authoring (skor LLM tetap milik auditor).
_QUALITY_BY_STATUS = {"active": 5, "draft": 3, "rejected": 1}


def _slugify_kebab(text: str) -> str:
    """Judul node -> slug kebab-case sah (fallback draft_name bila teks bebas)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    slug = slug[:_KEBAB_MAX].rstrip("-")
    return slug or "auto-skill"


def _fail(task: TaskAssign, code: str, message: str) -> TaskResult:
    """Susun TaskResult gagal: output diawali kode E-XXX (kolom retries.reason)."""
    return TaskResult(
        node_id=task.node_id,
        attempt=task.attempt,
        ok=False,
        output=f"{code} {message}"[:FAIL_OUTPUT_MAX_CHARS],
    )


class SkillAuthorWorker(BaseWorker):
    """Worker auto-authoring: proposal terbukti -> SKILL.md draft -> active."""

    KIND = "skill_author"

    def __init__(
        self, ctx: WorkerContext, agent_id: str = "worker_skill_author"
    ) -> None:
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
        except AllModelsFailed as exc:
            return _fail(task, "E-API-01", f"seluruh model rantai gagal: {exc.models}")
        except Exception as exc:  # noqa: BLE001 — jangan pernah raise keluar run_task
            logger.exception("skill_author worker gagal node %s", task.node_id)
            return _fail(task, "E-LOC-01", f"galat eksekusi tak terduga: {exc!r}")

    async def _run(self, task: TaskAssign) -> TaskResult:
        mission_id = await self._mission_id(task.node_id)
        proposal = self._parse_proposal(task)
        author = SkillAuthor(
            self.ctx.settings, self.ctx.registry, self.ctx.matcher, self.ctx.events
        )
        res = await author.author(proposal)

        if res.get("status") == "draft":
            smoke = await self._smoke(str(res["name"]), mission_id)
            res["smoke"] = smoke
            if smoke == "pass":
                try:
                    author.mark_active(str(res["name"]))
                except ValueError as exc:
                    # Baris registry hilang (mis. scan ulang paralel) — draft
                    # tetap sah; catat galatnya untuk pool.
                    res["activation_error"] = str(exc)
                else:
                    res["status"] = "active"

        await self.ctx.episodic.write(
            kind="episodic",
            title=f"skill_author: {proposal.draft_name}",
            content=json.dumps(res, ensure_ascii=False, default=str)[
                :EPISODIC_CONTENT_CHARS
            ],
            mission_id=mission_id,
            task_id=task.node_id,
            success=80 if res.get("status") == "active" else 50,
        )
        return TaskResult(
            node_id=task.node_id,
            attempt=task.attempt,
            ok=True,
            output=json.dumps(res, ensure_ascii=False, default=str),
            self_report_quality=_QUALITY_BY_STATUS.get(str(res.get("status")), 3),
        )

    def _parse_proposal(self, task: TaskAssign) -> SkillProposal:
        """Parse JSON SkillProposal dari node_brief; teks bebas -> dibungkus."""
        brief = task.context_pack.node_brief.strip()
        try:
            return SkillProposal.model_validate_json(brief)
        except ValidationError as exc:
            logger.info(
                "node_brief bukan JSON SkillProposal (%s) — bungkus teks jadi "
                "proposal prompt_pattern",
                exc.errors()[:1],
            )
            return SkillProposal(
                trigger=SkillProposalTrigger.PROMPT_PATTERN,
                draft_name=_slugify_kebab(task.title),
                draft_body_md=brief,
            )

    async def _smoke(self, name: str, mission_id: str | None) -> str:
        """Mini-regress simulasi (SCHEMAS §11 regress_test): minta LLM jawab PASS.

        Return "pass" | "fail" | "error: ..." — kegagalan smoke tidak
        menggugurkan tugas (skill tetap draft, tinggal dipromosi ulang).
        """
        try:
            answer = await self.llm(
                [
                    {
                        "role": "user",
                        "content": f"Jalankan smoke test skill {name}: jawab 'PASS'",
                    }
                ],
                lane="control",
                mission_id=mission_id,
            )
        except Exception as exc:  # noqa: BLE001 — smoke opsional terhadap outcome
            return f"error: {exc!r}"
        return "pass" if "PASS" in answer else "fail"
