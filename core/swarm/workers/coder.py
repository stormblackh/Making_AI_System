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
     ``import pytest, sys\\nsys.exit(pytest.main([\"-q\", \"../<test>\", ...]))``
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
from pathlib import Path
from shutil import rmtree
from typing import Any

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


def _clear_stale_pycache(base_dir: Path) -> None:
    """Hapus seluruh ``__pycache__`` di bawah direktori kerja node.

    Aman bila direktori belum ada (ronde pertama); kesalahan pembersihan
    (mis. izin) hanya di-log — tidak boleh menggugurkan penulisan kode.
    """
    if not base_dir.is_dir():
        return
    try:
        for cache_dir in base_dir.rglob("__pycache__"):
            if cache_dir.is_dir():
                rmtree(cache_dir, ignore_errors=True)  # noqa: PERF105
    except OSError as exc:  # pragma: no cover — best effort
        logger.warning("pembersihan __pycache__ gagal (diabaikan): %s", exc)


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
    satu tingkat di atasnya, sehingga tiap file dirujuk ``\"../<path>\"``.
    PYTEST_DISABLE_PLUGIN_AUTOLOAD wajib: plugin entry-point pihak-ketiga
    membuat thread dan langsung SIGABRT under RLIMIT_NPROC=max_procs
    (E-LOC-05); verifikasi hanya butuh pytest inti.
    sys.dont_write_bytecode wajib (w6): ronde reflexion menulis ulang file
    dengan ukuran sama dalam detik yang sama — __pycache__ basi membuat
    validator menjalankan bytecode LAMA (mtime+size identik = cache dianggap
    valid). Tanpa ini, reflexion bisa "gagal forever" padahal kode sudah benar.
    """
    args = ", ".join(json.dumps(f"../{p}") for p in test_paths)
    return (
        "import os\\n"
        'os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"\\n'
        "import sys\\n"
        "sys.dont_write_bytecode = True\\n"
        "import pytest\\n"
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

    def _candidate_chains(self, n_candidates: int) -> list[list[str]]:
        """Chain kandidat best-of-N: chain worker ini + chain role coder (dedup).

        n_candidates <= 1 -> hanya chain utama (perilaku pra-w6).
        """
        primary = self.chain()
        if n_candidates <= 1:
            return [primary]
        chains = [primary]
        for chain in (self.ctx.settings.models.coder, self.ctx.settings.models.worker):
            if chain and chain not in chains:
                chains.append(chain)
        return chains

    async def _generate_plan(
        self,
        task: TaskAssign,
        mission_id: str | None,
        gate: StructuredOutput,
        feedback: str | None,
        chain: list[str] | None = None,
    ) -> tuple[CodePlan, Any]:
        """Satu ronde perencanaan kode (awal atau reflexion w6 dengan feedback)."""
        user_prompt = self._task_prompt(task)
        if feedback:
            user_prompt = f"{feedback}\\n\\n{user_prompt}"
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
                {"role": "user", "content": user_prompt},
            ],
            chain=chain if chain is not None else self.chain(),
            lane="worker_chat",
            mission_id=mission_id,
            max_tokens=MAX_OUTPUT_TOKENS,
        )
        return result.value, result

    @staticmethod
    def _write_files(base_rel: str, all_files: list[CodeFile]) -> list[str]:
        """Tulis semua file rencana via PathJail (atomik); return daftar rel.

        w6: bersihkan ``__pycache__`` di bawah base_rel sebelum eksekusi —
        bytecode ronde sebelumnya tidak boleh dipakai ulang oleh validator
        saat file ditulis ulang dengan ukuran sama dalam detik yang sama
        (invalidasi pyc berbasis mtime+size; lihat _pytest_runner).
        """
        written: list[str] = []
        for code_file in all_files:
            rel = f"{base_rel}/{code_file.path}"
            target = paths.resolve_write(rel)
            paths.atomic_write_text(target, code_file.content)
            written.append(rel)
        _clear_stale_pycache(paths.resolve_read(base_rel))
        return written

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
        base_rel = f"{self.ctx.settings.paths.workspace}code/{task.node_id}"
        # w6 reflexion: ronde kritik-diri in-worker SEBELUM requeue pool
        # (hemat siklus scheduler; feedback loop E-LOC-02 -> prior_verdicts
        # pool tetap menjadi fallback terakhir bila reflexion habis).
        reflexion_budget = int(
            self.ctx.settings.ensembles.coder_reflexion_passes
            if self.ctx.settings.ensembles.enabled
            else 0
        )
        # w6.1 best-of-N: misi hard/critical -> tiap ronde menghasilkan
        # hingga n_samples rencana dari MODEL BERBEDA (berurutan, ramah RPM);
        # sandbox pytest adalah JURI NYATA (verifikasi gratis lokal) — rencana
        # pertama yang lulus menang.
        policy = await self.ensemble_policy(mission_id, task.attempt)
        n_raw = policy.get("n_samples", 1)
        n_candidates = n_raw if isinstance(n_raw, int) else 1
        feedback: str | None = None
        plan: CodePlan | None = None
        result: Any | None = None
        written: list[str] = []
        while True:
            details: list[str] = []
            passed = False
            for chain in self._candidate_chains(n_candidates)[:n_candidates]:
                plan, result = await self._generate_plan(task, mission_id, gate, feedback, chain)
                if not plan.test_files:
                    continue  # kandidat tanpa test -> coba kandidat berikutnya
                try:
                    all_files = [*plan.files, *plan.test_files]
                    for code_file in all_files:
                        _validate_rel_path(code_file.path)
                except PlanPathError:
                    raise  # E-SW-03: tangkap wrapper run_task (serius)
                written = self._write_files(base_rel, all_files)
                runner_code = _pytest_runner([f.path for f in plan.test_files])
                sbx = await self.ctx.sandbox.run_code(
                    runner_code,
                    workdir_rel=base_rel,
                    cpu_s=int(self.ctx.settings.verification.sandbox.max_cpu_s),
                )
                if sbx.blocked_reason is None and sbx.exit_code == 0:
                    passed = True
                    break  # kandidat ini lulus -> jadikan hasil ronde
                detail = sbx.blocked_reason or f"exit {sbx.exit_code}"
                tail = (
                    f"{sbx.stdout_tail}\\n{sbx.stderr_tail}".strip()
                   [:FAIL_OUTPUT_MAX_CHARS]
                )
                details.append(f"sandbox {detail}\\n{tail}")
            if passed:
                break  # lulus -> lanjut artefak
            if not details:
                # seluruh kandidat tanpa test_files -> E-API-03 (tidak terverifikasi)
                return _fail(
                    task, "E-API-03", "CodePlan tanpa test_files tidak dapat diverifikasi"
                )
            # semua kandidat gagal -> reflexion dengan gabungan kegagalan
            if reflexion_budget <= 0:
                return _fail(task, "E-LOC-02", "\\n---\\n".join(details))
            reflexion_budget -= 1
            await self.ctx.events.alog(
                "coder_reflexion",
                "info",
                {"node_id": task.node_id, "detail": details[-1][:200]},
            )
            feedback = (
                "PERCOBAAN SEBELUMNYA GAGAL di sandbox pytest.\\n"
                f"Hasil terakhir: {details[-1]}\\n\\n"
                "Kritik diri dulu: temukan akar masalahnya (bug logika? import "
                "salah? asumsi test salah?), lalu tulis versi KORREKSI lengkap — "
                "file yang sama ditulis ulang utuh, jangan patch parsial."
            )
        assert plan is not None and result is not None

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
            lines.append("Acceptance:\\n- " + "\\n- ".join(task.acceptance_criteria))
        if pack.prior_verdicts:
            lines.append(
                "Masukan percobaan sebelumnya (perbaiki daftar ini):\\n"
                + "\\n".join(pack.prior_verdicts)
            )
        if pack.memory_hits:
            lines.append("Memori relevan:\\n" + "\\n".join(pack.memory_hits))
        if pack.file_refs:
            lines.append("File tersedia: " + ", ".join(f.path for f in pack.file_refs))
        if task.skill_refs:
            lines.append("Skill relevan: " + ", ".join(task.skill_refs))
        return "\\n\\n".join(lines)
