"""coder — CoderWorker: tulis kode + test pytest lalu verifikasi di sandbox
(W3-a, SCHEMAS §7, EDGE_CASES E-SW-03/E-LOC-02).

Alur run_task:
  1. output terstruktur ``CodePlan`` (files + test_files) via gerbang
     ``core.structured_output``, lane ``worker_chat`` — path file WAJIB relatif
     terhadap ``workspace/code/<node_id>/``;
  2. validasi path SEMUA file sebelum menulis apa pun: absolut / traversal '..'
     -> E-SW-03 + event ``path_violation`` (severity security);
  3. tulis file via PathJail (atomik);
  4. sandbox menjalankan pytest sungguhan: runner
     ``import pytest, sys\\nsys.exit(pytest.main(["-q", "../<test>", ...]))``
     (cwd anak sandbox adalah subdirektori sbx_<uid> di bawah workdir, sehingga
     file test dirujuk relatif satu tingkat ke atas). Plugin autoload pytest
     dimatikan di runner: plugin entry-point pihak-ketiga membuat thread yang
     langsung SIGABRT under RLIMIT_NPROC=max_procs (E-LOC-05) — sandbox
     verifikasi memang harus hermetik;
  5. exit != 0 -> E-LOC-02 (stdout+stderr tail dipotong 1500 char) — pool akan
     requeue dan worker berikutnya menerima stderr sebagai prior_verdicts;
  6. sukses -> artifact ``code_patch`` per file + memori episodik + TaskResult.

``task_id`` tidak pernah diset pada panggilan LLM (E-API-05); cukup mission_id.
"""

from __future__ import annotations

import json
import logging
import re

from pydantic import BaseModel

import core.paths as paths
from core.contracts import (
    ArtifactKind,
    CallMetrics,
    TaskAssign,
    TaskResult,
)
from core.nimmesh import AllModelsFailed
from core.structured_output import StructuredOutput, StructuredOutputError
from core.swarm.worker_base import BaseWorker, WorkerContext

logger = logging.getLogger("mais.worker")

# Batas teknis (bukan parameter bisnis): potongan output & konteks memori.
FAIL_OUTPUT_MAX_CHARS = 1500
EPISODIC_CONTENT_CHARS = 500
MAX_OUTPUT_TOKENS = 4096  # sama dengan default BaseWorker.llm
EPISODIC_SUCCESS = 80

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class CodeFile(BaseModel):
    """Satu file rencana: path relatif terhadap workspace/code/<node_id>/."""

    path: str
    content: str
    language: str = "python"


class CodePlan(BaseModel):
    """Model lokal hasil perencanaan kode (skema disuntik ke prompt)."""

    files: list[CodeFile]
    test_files: list[CodeFile]
    notes: str = ""


class PlanPathError(ValueError):
    """Path file hasil model tidak sah (absolut/traversal) — protokol E-SW-03."""


def _validate_rel_path(path: str) -> None:
    """Tolak path absolut / traversal SEBELUM ada file yang ditulis (E-SW-03)."""
    if not path:
        raise PlanPathError("path file kosong")
    norm = path.replace("\\", "/")
    if norm.startswith(("/", "~")) or _WINDOWS_DRIVE_RE.match(norm):
        raise PlanPathError(f"path absolut tidak diizinkan: {path!r}")
    if ".." in norm.split("/"):
        raise PlanPathError(f"traversal '..' tidak diizinkan: {path!r}")


def _pytest_runner(test_paths: list[str]) -> str:
    """Susun kode runner pytest untuk sandbox (pola sah W3-a, lolos gerbang statis).

    Anak sandbox ber-cwd di ``<workdir>/sbx_<uid>`` sedangkan file test berada
    satu tingkat di atasnya, sehingga tiap file dirujuk ``"../<path>"``.
    PYTEST_DISABLE_PLUGIN_AUTOLOAD wajib: plugin entry-point pihak-ketiga
    membuat thread dan langsung SIGABRT under RLIMIT_NPROC=max_procs
    (E-LOC-05); verifikasi hanya butuh pytest inti.
    """
    args = ", ".join(json.dumps(f"../{p}") for p in test_paths)
    return (
        "import os\n"
        'os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"\n'
        "import pytest, sys\n"
        f'sys.exit(pytest.main(["-q", {args}]))'
    )


def _fail(task: TaskAssign, code: str, message: str) -> TaskResult:
    """Susun TaskResult gagal: output diawali kode E-XXX (kolom retries.reason)."""
    return TaskResult(
        node_id=task.node_id,
        attempt=task.attempt,
        ok=False,
        output=f"{code} {message}"[:FAIL_OUTPUT_MAX_CHARS],
    )


class CoderWorker(BaseWorker):
    """Worker kode: menulis file + test pytest dan memverifikasinya di sandbox."""

    KIND = "code"

    def __init__(self, ctx: WorkerContext, agent_id: str = "worker_coder_1") -> None:
        super().__init__(ctx, agent_id)

    @classmethod
    def make(cls, ctx: WorkerContext, idx: int = 1) -> CoderWorker:
        """Factory kecil: agent_id ``worker_coder_<idx>`` (agent_model_map)."""
        return cls(ctx, f"worker_coder_{idx}")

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
        except (PlanPathError, paths.PathViolation) as exc:
            await self.ctx.events.alog(
                "path_violation",
                "security",
                {"node_id": task.node_id, "detail": str(exc)},
            )
            return _fail(task, "E-SW-03", f"path file tidak sah: {exc}")
        except Exception as exc:  # noqa: BLE001 — jangan pernah raise keluar run_task
            logger.exception("coder worker gagal node %s", task.node_id)
            return _fail(task, "E-LOC-01", f"galat eksekusi tak terduga: {exc!r}")

    async def _run(self, task: TaskAssign) -> TaskResult:
        mission_id = await self._mission_id(task.node_id)
        gate = StructuredOutput(self.ctx.engine, self.ctx.settings)
        result = await gate.generate(
            CodePlan,
            [
                {
                    "role": "system",
                    "content": (
                        "Kamu worker coder MAIS. Tulis kode implementasi DAN test "
                        "pytest sesuai acceptance. Semua path WAJIB relatif "
                        "terhadap direktori kerja node (tanpa leading '/' dan "
                        "tanpa '..'). Test wajib mengimpor modul yang diuji dan "
                        "assert deterministik; test_files tidak boleh kosong."
                    ),
                },
                {"role": "user", "content": self._task_prompt(task)},
            ],
            chain=self.chain(),
            lane="worker_chat",
            mission_id=mission_id,
            max_tokens=MAX_OUTPUT_TOKENS,
        )
        plan: CodePlan = result.value
        if not plan.test_files:
            return _fail(
                task, "E-API-03", "CodePlan tanpa test_files tidak dapat diverifikasi"
            )

        base_rel = f"{self.ctx.settings.paths.workspace}code/{task.node_id}"
        all_files = [*plan.files, *plan.test_files]
        for code_file in all_files:
            _validate_rel_path(code_file.path)

        written: list[str] = []
        for code_file in all_files:
            rel = f"{base_rel}/{code_file.path}"
            target = paths.resolve_write(rel)
            paths.atomic_write_text(target, code_file.content)
            written.append(rel)

        runner_code = _pytest_runner([f.path for f in plan.test_files])
        sbx = await self.ctx.sandbox.run_code(
            runner_code,
            workdir_rel=base_rel,
            cpu_s=int(self.ctx.settings.verification.sandbox.max_cpu_s),
        )
        if sbx.blocked_reason is not None or sbx.exit_code != 0:
            detail = sbx.blocked_reason or f"exit {sbx.exit_code}"
            tail = f"{sbx.stdout_tail}\n{sbx.stderr_tail}".strip()
            return _fail(task, "E-LOC-02", f"sandbox {detail}\n{tail}")

        refs = [
            self.artifact_ref(
                ArtifactKind.CODE_PATCH, rel, validation={"pytest": "exit 0"}
            )
            for rel in written
        ]
        # Idempoten per (task_id, kind): INSERT OR REPLACE menyimpan satu baris
        # code_patch terakhir; daftar ref lengkap tetap dibawa di TaskResult.
        await self.record_artifacts(task.node_id, mission_id or "", refs)

        await self.ctx.episodic.write(
            kind="episodic",
            title=f"kode: {task.title}",
            content=(plan.notes or f"{len(written)} file lulus pytest")[
                :EPISODIC_CONTENT_CHARS
            ],
            mission_id=mission_id,
            task_id=task.node_id,
            success=EPISODIC_SUCCESS,
        )
        output = (
            f"pytest lulus (exit 0); {len(plan.files)} file + "
            f"{len(plan.test_files)} test ditulis"
        )
        if plan.notes:
            output += f"; catatan: {plan.notes}"
        return TaskResult(
            node_id=task.node_id,
            attempt=task.attempt,
            ok=True,
            output=output,
            artifacts=refs,
            metrics=CallMetrics(
                prompt_tokens=int(result.chat_result.prompt_tokens),
                output_tokens=int(result.chat_result.output_tokens),
                latency_ms=int(result.chat_result.latency_ms),
                retries=max(0, result.attempts - 1),
            ),
        )

    def _task_prompt(self, task: TaskAssign) -> str:
        """Susun konteks tugas ringkas (anti context-overflow E-SW-02)."""
        pack = task.context_pack
        lines = [
            f"Judul tugas: {task.title}",
            f"Ringkasan misi: {pack.mission_summary}",
            f"Brief node: {pack.node_brief}",
        ]
        if task.acceptance_criteria:
            lines.append("Acceptance:\n- " + "\n- ".join(task.acceptance_criteria))
        if pack.prior_verdicts:
            lines.append(
                "Masukan percobaan sebelumnya (perbaiki daftar ini):\n"
                + "\n".join(pack.prior_verdicts)
            )
        if pack.memory_hits:
            lines.append("Memori relevan:\n" + "\n".join(pack.memory_hits))
        if pack.file_refs:
            lines.append("File tersedia: " + ", ".join(f.path for f in pack.file_refs))
        if task.skill_refs:
            lines.append("Skill relevan: " + ", ".join(task.skill_refs))
        return "\n\n".join(lines)
