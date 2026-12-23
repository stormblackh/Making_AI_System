"""maintenance — MaintenanceScheduler: dispatch berkala librarian & skill_author
(W5-F, IMPLEMENTATION_STATUS §3.7, config ``settings.maintenance``).

``core/swarm/pool.py`` sengaja TIDAK menginstansiasi LibrarianWorker /
SkillAuthorWorker (keduanya bukan kind node DAG — pool hanya membangun worker
per ``NodeType``). Pekerjaan perawatan (memory decay audit, audit cache, skill
auto-authoring) karenanya dijadwalkan komponen lain: scheduler ini dipanggil
Sentinel lewat ``maybe_spawn()`` pada tiap siklus ``evaluate()`` (pool memanggil
evaluate di awal misi + tiap 10 langkah), dan ``run_winddown()`` dipanggil
Sentinel saat sesi mencapai ``hard_max_hours`` (event ``wind_down``).

Desain injeksi dependensi (agar testable tanpa NIM):
  - Job = async callable ``(max_tasks: int) -> ringkasan str``. Worker nyata
    (``LibrarianWorker``/``SkillAuthorWorker``) membutuhkan ``WorkerContext``
    berisi engine NIM; scheduler TIDAK membangunnya (dilarang menyentuh NIM di
    konstruktor). Integrator pusat (wiring ``pool``/``main_entry``) menyuntik
    adapter, mis.::

        async def librarian_job(max_tasks: int) -> str:
            task = TaskAssign(... node sintetis ...)
            res = await librarian_worker.run_task(task)
            return res.output

  - ``librarian``/``skill_author`` = None (default) -> scheduler memakai stub
    no-op yang hanya menulis event ``maintenance_noop`` (observability: tick
    tetap tercatat walau worker belum di-wire).

Persistensi last-run: file state JSON ``state/maintenance_state.json`` berisi
``{"librarian": ts, "skill_author": ts}`` (epoch detik), ditulis atomik lewat
``core.paths.atomic_write_text``. File ini berada di luar PathJail agen
(``state/`` bukan artefak agen — pola yang sama dipakai EnduranceMonitor untuk
backup); scheduler menulisnya langsung terhadap ``settings.path``. File belum
ada -> "kelahiran" tercatat dengan last-run = now (sekali, langsung dipersist)
supaya proses baru tidak menjalankan job secara prematur.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

import core.paths as paths
from core.ids import new_id
from core.state.events_repo import EventsRepo

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.state.db import Database

logger = logging.getLogger("mais.swarm")

# Nama job yang dikelola (sekaligus urutan eksekusi — selalu berurutan).
JOB_LIBRARIAN = "librarian"
JOB_SKILL_AUTHOR = "skill_author"
JOBS: tuple[str, ...] = (JOB_LIBRARIAN, JOB_SKILL_AUTHOR)

# File state last-run, relatif terhadap root proyek (bukan PathJail agen).
STATE_RELPATH = "state/maintenance_state.json"

# Potongan ringkas hasil job di payload event (anti bloat).
RESULT_MAX_CHARS = 500


# Bentuk job yang disuntikkan pemanggil: async callable (max_tasks) -> ringkasan.
# (alias runtime, dipakai juga sebagai anotasi publik)
JobFn = Callable[[int], Awaitable[str]]


class MaintenanceReport(BaseModel):
    """Hasil satu putaran maintenance (kontrak data lintas modul)."""

    jobs_run: list[str] = []
    results: dict[str, str] = {}
    duration_s: float = 0.0


class MaintenanceScheduler:
    """Penjadwal berkala librarian & skill_author (lihat docstring modul)."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        librarian: JobFn | None = None,
        skill_author: JobFn | None = None,
    ) -> None:
        """Bangun scheduler; TIDAK menyentuh NIM dan tidak menjalankan job.

        ``librarian``/``skill_author`` = None -> stub no-op saat job tersebut
        dieksekusi (hanya event ``maintenance_noop``).
        """
        self.settings = settings
        self.db = db
        # EventsRepo ringan tanpa state — boleh satu instance per scheduler.
        self.events = EventsRepo(db)
        self._jobs: dict[str, JobFn | None] = {
            JOB_LIBRARIAN: librarian,
            JOB_SKILL_AUTHOR: skill_author,
        }
        cfg = settings.maintenance
        self._max_tasks = max(1, int(cfg.max_tasks_per_run))
        self._state_path = settings.path(STATE_RELPATH)
        # Flag anti tumpang tindih untuk maybe_spawn (W5-F spec #7).
        self._running = False

    # ------------------------------------------------------------------ jadwal

    def due(self, now: float | None = None) -> list[str]:
        """Job yang jatuh tempo pada ``now`` (urutan JOBS); [] bila disabled.

        Due bila ``now - last_run >= interval`` (interval per job dari
        ``settings.maintenance``). File state belum ada -> last-run = now
        ("kelahiran", langsung dipersist supaya konsisten antar-panggilan).
        """
        if not self.settings.maintenance.enabled:
            return []
        now_v = time.time() if now is None else float(now)
        last = self._last_runs(now_v)
        due_jobs: list[str] = []
        for job in JOBS:
            if now_v - last[job] >= self._interval(job):
                due_jobs.append(job)
        return due_jobs

    async def run_due(self, now: float | None = None) -> MaintenanceReport:
        """Jalankan job yang due secara BERURUTAN (bukan paralel).

        Tiap job: eksekusi (terbatas ``max_tasks_per_run`` aksi) -> last-run
        maju -> event ``maintenance_run`` (info; payload job/durasi/hasil).
        Galat job ditangkap: hasil dicatat ``"error: ..."`` di report dan event
        tetap tertulis; last-run tetap maju supaya job rusak tidak di-retry
        tiap tick.
        """
        started = time.perf_counter()
        now_v = time.time() if now is None else float(now)
        jobs = self.due(now=now_v)
        results: dict[str, str] = {}
        for job in jobs:
            results[job] = await self._run_job(job, now_v)
        return MaintenanceReport(
            jobs_run=jobs,
            results=results,
            duration_s=round(time.perf_counter() - started, 6),
        )

    async def run_winddown(self, now: float | None = None) -> MaintenanceReport:
        """Jalankan SEMUA job sekali saat wind-down sesi (di luar interval).

        No-op bila ``maintenance.enabled`` False atau ``run_on_winddown`` False:
        tidak ada job jalan dan tidak ada event yang ditulis.
        """
        started = time.perf_counter()
        now_v = time.time() if now is None else float(now)
        cfg = self.settings.maintenance
        jobs: list[str] = []
        results: dict[str, str] = {}
        if cfg.enabled and cfg.run_on_winddown:
            for job in JOBS:
                jobs.append(job)
                results[job] = await self._run_job(job, now_v)
        return MaintenanceReport(
            jobs_run=jobs,
            results=results,
            duration_s=round(time.perf_counter() - started, 6),
        )

    def maybe_spawn(self, now: float | None = None) -> asyncio.Task[MaintenanceReport] | None:
        """Non-blocking untuk Sentinel: spawn ``run_due`` bila ada yang due.

        Return ``asyncio.Task`` (sudah berjalan di background) atau None bila
        tidak due / sedang ada putaran lain berjalan (anti tumpang tindih via
        flag ``_running``). Wajib dipanggil dari event loop yang hidup.
        """
        if self._running:
            return None
        if not self.due(now=now):
            return None
        self._running = True
        return asyncio.create_task(self._spawned_run(now))

    # ------------------------------------------------------------------ internal

    async def _spawned_run(self, now: float | None) -> MaintenanceReport:
        """Wrapper task latar: reset ``_running`` dan telan galat apa pun."""
        try:
            return await self.run_due(now=now)
        except Exception as exc:  # noqa: BLE001 — task latar tak tertunggu
            logger.warning("maintenance run_due (latar) gagal: %r", exc)
            return MaintenanceReport(jobs_run=[], results={}, duration_s=0.0)
        finally:
            self._running = False

    async def _run_job(self, job: str, now: float) -> str:
        """Satu job: eksekusi -> update last-run (persist) -> event run."""
        started = time.perf_counter()
        job_fn = self._jobs.get(job)
        try:
            if job_fn is None:
                summary = await self._noop(job)
            else:
                summary = str(await job_fn(self._max_tasks))
        except Exception as exc:  # noqa: BLE001 — job gagal tidak menyebar (spec #10)
            summary = f"error: {exc!r}"
            logger.warning("maintenance job %s gagal: %r", job, exc)
        duration_s = round(time.perf_counter() - started, 6)
        # last-run maju untuk job ini; key lain dipertahankan (dilengkapi bila
        # belum ada) lalu dipersist atomik.
        last = await asyncio.to_thread(self._last_runs, now)
        last[job] = now
        await asyncio.to_thread(self._save_state, last)
        await self.events.alog(
            "maintenance_run",
            "info",
            {
                "job": job,
                "duration_s": duration_s,
                "result": summary[:RESULT_MAX_CHARS],
                "max_tasks": self._max_tasks,
            },
        )
        return summary

    async def _noop(self, job: str) -> str:
        """Stub no-op untuk job yang belum di-wire: hanya event ``maintenance_noop``."""
        await self.events.alog(
            "maintenance_noop",
            "info",
            {"job": job, "reason": "job belum di-wire integrator pusat (default no-op)"},
        )
        return "noop"

    def _interval(self, job: str) -> float:
        """Interval (detik) satu job dari ``settings.maintenance``."""
        cfg = self.settings.maintenance
        if job == JOB_LIBRARIAN:
            return float(cfg.librarian_interval_s)
        return float(cfg.skill_author_interval_s)

    # ------------------------------------------------------------------ state IO

    def _last_runs(self, now: float) -> dict[str, float]:
        """Last-run per job; key hilang/file absen -> now + persist sekali.

        Pemanggilan pertama pada state baru menulis "kelahiran" {job: now}
        sehingga panggilan ``due()`` berikutnya membaca timestamp yang sama
        (tanpa ini, tiap due() akan menganggap last-run = now-nya sendiri dan
        job tidak pernah due).
        """
        last = self._load_state()
        changed = False
        for job in JOBS:
            if job not in last:
                last[job] = now
                changed = True
        if changed:
            self._save_state(last)
        return last

    def _load_state(self) -> dict[str, float]:
        """Baca state JSON; file hilang/rusak/key tak valid -> dict parsial."""
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        last: dict[str, float] = {}
        for job in JOBS:
            val = data.get(job)
            if isinstance(val, int | float) and not isinstance(val, bool):
                last[job] = float(val)
        return last

    def _save_state(self, last: dict[str, float]) -> None:
        """Tulis state atomik (temp + os.replace); urutan key tetap JOBS."""
        payload = {job: float(last[job]) for job in JOBS if job in last}
        paths.atomic_write_text(
            self._state_path, json.dumps(payload, indent=2) + "\n"
        )


# ---------------------------------------------------------------------------
# Adapter job NYATA untuk pool (wiring integrator W5)
# ---------------------------------------------------------------------------


def pool_maintenance_jobs(ctx: Any) -> dict[str, JobFn]:
    """Bangun job maintenance nyata dari WorkerContext pool.

    - ``librarian``: decay arsip + audit cache + laporan (offline penuh);
    - ``skill_author``: usulan SKILL.md dari episode sukses (success >= 80)
      terbaru — dedup 0.90 + quality gate tetap berjalan di registry,
      sehingga usulan sampah otomatis ditolak/quarantine.

    Worker dibangun LAZY di dalam job (tidak menyentuh NIM saat konstruktor)
    supaya pembuatan pool tetap murah dan bisa jalan tanpa API key.
    """
    return {
        JOB_LIBRARIAN: _librarian_job(ctx),
        JOB_SKILL_AUTHOR: _skill_author_job(ctx),
    }


def _maint_task(ctx: Any, title: str, brief: str) -> Any:
    """TaskAssign sintetis untuk worker maintenance (node tidak di DAG)."""
    from core.contracts import (
        NODE_TYPE_TO_RUNNER,
        ContextPack,
        NodeType,
        TaskAssign,
    )

    return TaskAssign(
        node_id=new_id("maint_"),
        node_type=NodeType.RESEARCH,
        title=title[:80],
        acceptance_criteria=["maintenance berkala"],
        context_pack=ContextPack(mission_summary="maintenance berkala", node_brief=brief),
        runner=NODE_TYPE_TO_RUNNER[NodeType.RESEARCH],
    )


def _librarian_job(ctx: Any) -> JobFn:
    """Job decay + audit cache via LibrarianWorker (tiga langkah offline)."""

    async def run(max_tasks: int) -> str:
        from core.swarm.workers.librarian import LibrarianWorker

        worker = LibrarianWorker(ctx)
        res = await worker.run_task(
            _maint_task(ctx, "maintenance: decay arsip + audit cache", "")
        )
        return f"ok={res.ok} {(res.output or '')[:200]}"

    return run


def _skill_author_job(ctx: Any) -> JobFn:
    """Job auto-authoring: episode sukses terbaru -> usulan skill (max N)."""

    async def run(max_tasks: int) -> str:
        from core.swarm.workers.skill_author import SkillAuthorWorker

        rows = await ctx.db.aquery(
            "SELECT title, content FROM memory_episodes "
            "WHERE success >= 80 AND archived = 0 "
            "ORDER BY created_at DESC LIMIT ?",
            (max(1, max_tasks),),
        )
        if not rows:
            return "noop: tidak ada episode sukses baru"
        worker = SkillAuthorWorker(ctx)
        done = 0
        for row in rows:
            res = await worker.run_task(
                _maint_task(ctx, str(row["title"]), str(row["content"])[:4000])
            )
            done += 1
            if not res.ok:
                break
        return f"proposals={done}"

    return run
