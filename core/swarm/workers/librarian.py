"""librarian — LibrarianWorker: perawatan berkala memori & cache semantik
(W3-a, SCHEMAS §9/§10, EDGE_CASES E-MEM-01/E-MEM-02).

Alur run_task (tiga langkah, masing-masing dijalankan terpisah):
  1. decay job arsip episode skor rendah — ``episodic.archive_low_score``
     (blok-sinkron -> ``asyncio.to_thread``, CONVENTIONS §1);
  2. audit sampling semantic cache — ``cache.audit_sample``;
  3. laporan ringkas ``workspace/temp/librarian_<node_id>.md`` via PathJail.

Exception per langkah ditangkap dan dikumpulkan; TaskResult tetap ``ok=True``
bila MAYORITAS langkah sukses (>= 2 dari 3) — tugas perawatan tidak boleh
menggugurkan misi hanya karena satu langkah gagal. Output ringkas
``archived=<n> audit=<dict>`` (+ daftar galat bila ada) untuk observability pool.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import core.paths as paths
from core.contracts import TaskAssign, TaskResult
from core.ids import now_iso
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Mayoritas langkah yang wajib sukses agar tugas perawatan dianggap ok.
MAJORITY_STEPS = 2
EPISODIC_CONTENT_CHARS = 500
EPISODIC_SUCCESS = 80


class LibrarianWorker(BaseWorker):
    """Worker perawatan memori: decay arsip + audit cache + laporan ringkas."""

    KIND = "librarian"

    def __init__(self, ctx: WorkerContext, agent_id: str = "worker_librarian") -> None:
        super().__init__(ctx, agent_id)

    async def _mission_id(self, node_id: str) -> str | None:
        """mission_id milik node (query satu baris; node sintetis -> None)."""
        row = await self.ctx.db.aquery_one(
            "SELECT mission_id FROM dag_nodes WHERE id=?", (node_id,)
        )
        return str(row["mission_id"]) if row is not None else None

    async def run_task(self, task: TaskAssign) -> TaskResult:
        """Tiga langkah perawatan; mayoritas sukses -> ok (tanpa raise)."""
        errors: list[str] = []
        archived: int | None = None
        audit: dict[str, Any] | None = None
        report_written = False

        try:
            archived = await asyncio.to_thread(self.ctx.episodic.archive_low_score)
        except Exception as exc:  # noqa: BLE001 — per langkah, jangan gagalkan sisanya
            errors.append(f"archive: {exc!r}")
            logger.warning("librarian: decay job gagal node %s: %r", task.node_id, exc)

        try:
            audit = await self.ctx.cache.audit_sample()
        except Exception as exc:  # noqa: BLE001 — per langkah, jangan gagalkan sisanya
            errors.append(f"audit: {exc!r}")
            logger.warning("librarian: audit cache gagal node %s: %r", task.node_id, exc)

        try:
            rel = (
                f"{self.ctx.settings.paths.workspace}temp/librarian_{task.node_id}.md"
            )
            target = paths.resolve_write(rel)
            paths.atomic_write_text(target, self._report_md(task, archived, audit, errors))
            report_written = True
        except Exception as exc:  # noqa: BLE001 — laporan opsional, catat galatnya
            errors.append(f"report: {exc!r}")
            logger.warning("librarian: laporan gagal node %s: %r", task.node_id, exc)

        succeeded = sum(
            1
            for ok in (archived is not None, audit is not None, report_written)
            if ok
        )
        ok = succeeded >= MAJORITY_STEPS
        output = f"archived={archived} audit={audit}"
        if errors:
            output += "; errors=" + "; ".join(errors)
        if ok:
            mission_id = await self._mission_id(task.node_id)
            await self.ctx.episodic.write(
                kind="episodic",
                title=f"librarian: {task.title}",
                content=output[:EPISODIC_CONTENT_CHARS],
                mission_id=mission_id,
                task_id=task.node_id,
                success=EPISODIC_SUCCESS,
            )
        return TaskResult(
            node_id=task.node_id,
            attempt=task.attempt,
            ok=ok,
            output=output,
        )

    def _report_md(
        self,
        task: TaskAssign,
        archived: int | None,
        audit: dict[str, Any] | None,
        errors: list[str],
    ) -> str:
        """Susun laporan markdown ringkas perawatan (dipotong alami oleh file)."""
        lines = [
            f"# Laporan Librarian — {task.title}",
            "",
            f"- node: `{task.node_id}`",
            f"- waktu: {now_iso()}",
            f"- episode diarsipkan (E-MEM-01): {archived}",
            f"- audit cache (E-MEM-02): {json.dumps(audit, ensure_ascii=False, default=str)}",
        ]
        if errors:
            lines.append("- galat: " + "; ".join(errors))
        return "\n".join(lines) + "\n"
