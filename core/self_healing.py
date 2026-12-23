"""self_healing — protokol pemulihan otomatis node gagal (EDGE_CASES §1 & §8.1).

Kebijakan:
  - ACTION_LADDER (konstanta modul): urutan aksi pemulihan per kelas kode error
    E-XXX. Aksi ke-N dipilih dari attempt (1-based); indeks dijepit ke akhir
    ladder bila attempt melebihi panjang ladder.
  - Budget eskalasi: attempt >= settings.swarm.escalation.consecutive_failures
    ATAU aksi sudah out-of-ladder -> DEAD LETTER (node terminal; misi tetap
    berjalan lewat jalur lain, DLQ direview di milestone).
  - Re-queue: aksi selain dlq -> node kembali 'ready' (attempt+1) + baris
    antrean baru dengan prioritas bobot lane (idempoten per node_id) + event
    'requeue_failed' (warn) + baris retries (reason = kode E-XXX).
  - State node pemanggil HARUS 'failed' (transisi legal failed->ready /
    failed->dead_letter); transisi ilegal dari DagRepo.transition diteruskan
    sebagai IllegalTransition — itu bug kode pemanggil, bukan kondisi jaringan.
"""

from __future__ import annotations

import asyncio
from typing import Any

from core.config_loader import Settings
from core.contracts import (
    NODE_TYPE_TO_LANE,
    NODE_TYPE_TO_RUNNER,
    NodeState,
    NodeType,
    RetryAction,
)
from core.ids import new_id, now_iso
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo

# Panjang prefix kode error untuk prefix match kelas "E-XXX" (lihat _ladder_for).
ERROR_PREFIX_LEN = 6

# Urutan aksi pemulihan per kelas error (EDGE_CASES §2-§5; retries.reason).
ACTION_LADDER: dict[str, list[RetryAction]] = {
    # 429 storm: pindah key dulu, jeda, lalu ganti model.
    "E-API-01": [RetryAction.ROTATE_KEY, RetryAction.BACKOFF, RetryAction.FALLBACK_MODEL],
    # Silent hang: jeda + model lain (stream watchdog sudah jalan di adapter).
    "E-API-02": [RetryAction.BACKOFF, RetryAction.FALLBACK_MODEL],
    # JSON rusak: repair-pass dulu (structured output), model lain, worker lain.
    "E-API-03": [RetryAction.REPAIR_PASS, RetryAction.FALLBACK_MODEL, RetryAction.REASSIGN],
    # Model deprecated/hilang: langsung fallback chain.
    "E-API-06": [RetryAction.FALLBACK_MODEL],
    # Payload kebesaran: kecilkan/mutasi prompt.
    "E-API-08": [RetryAction.PROMPT_MUTATION],
    # Gangguan lokal (zombie/crash/disk/RAM): ubah prompt parameter + worker lain.
    "E-LOC-01": [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN],
    "E-LOC-02": [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN],
    "E-LOC-03": [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN],
    "E-LOC-04": [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN],
    # .glb korup: mutasi parameter geometri + worker lain.
    "E-MED-02": [RetryAction.PROMPT_MUTATION, RetryAction.REASSIGN],
    # Deadlock DAG: rework ke node baru via worker lain (cycle detector jalan terpisah).
    "E-SW-04": [RetryAction.REASSIGN],
}

# Ladder bawaan untuk kode yang tidak dikenal sama sekali (EDGE_CASES §8.1).
DEFAULT_LADDER: list[RetryAction] = [RetryAction.BACKOFF, RetryAction.REASSIGN]


class SelfHealing:
    """Pemulihan otomatis node gagal: pilih aksi ladder lalu re-queue atau DLQ."""

    # Alias kelas agar ladder mudah diakses tanpa memakai instance.
    ACTION_LADDER = ACTION_LADDER
    DEFAULT_LADDER = DEFAULT_LADDER

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        dag: DagRepo | None = None,
        queue: QueueRepo | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        # Repo bisa disuntik (berbagi instance dengan scheduler) atau dibuat sendiri.
        self.dag = dag if dag is not None else DagRepo(db)
        self.queue = queue if queue is not None else QueueRepo(db)

    async def handle_failure(
        self, node: dict[str, Any], error_code: str, *, attempt: int
    ) -> RetryAction:
        """Pulihkan node state 'failed' sesuai ladder error_code.

        - attempt >= consecutive_failures ATAU aksi out-of-ladder -> dead_letter:
          transisi terminal + event 'node_dead_letter' (error) + retries 'dlq'.
        - Selain itu -> re-queue: transisi 'ready' (bump_attempt), enqueue ulang
          (prioritas bobot lane, idempoten), event 'requeue_failed' (warn),
          baris retries, lalu return aksi ladder yang dipilih.
        """
        if attempt < 1:
            raise ValueError(f"attempt harus >= 1, dapat {attempt}")
        node_id = str(node["id"])
        ladder = self._ladder_for(error_code)
        action = ladder[min(attempt - 1, len(ladder) - 1)]
        out_of_ladder = attempt > len(ladder)
        budget = int(self.settings.swarm.escalation.consecutive_failures)

        if attempt >= budget or out_of_ladder:
            await asyncio.to_thread(
                self.dag.transition,
                node_id,
                NodeState.DEAD_LETTER,
                result_summary=f"exhausted: {error_code}",
            )
            # Bersihkan baris antrean basi bila ada — node sudah terminal.
            await asyncio.to_thread(self.queue.remove, node_id)
            await self.events.alog(
                "node_dead_letter",
                "error",
                {"node_id": node_id, "error_code": error_code, "attempt": attempt},
            )
            await asyncio.to_thread(
                self.record_retry, node_id, attempt, error_code, RetryAction.DLQ.value, "exhausted"
            )
            return RetryAction.DLQ

        # RE-QUEUE: node hidup lagi sebagai 'ready' + baris antrean baru.
        await asyncio.to_thread(self.dag.transition, node_id, NodeState.READY, bump_attempt=True)
        node_type = NodeType(str(node["node_type"]))
        lane = NODE_TYPE_TO_LANE[node_type]
        priority = float(self.settings.lane_weights()[lane.value])
        await asyncio.to_thread(
            self.queue.enqueue, node_id, lane, priority, NODE_TYPE_TO_RUNNER[node_type]
        )
        await self.events.alog(
            "requeue_failed",
            "warn",
            {"node_id": node_id, "error_code": error_code, "action": action.value},
        )
        await asyncio.to_thread(
            self.record_retry, node_id, attempt, error_code, action.value, "requeue"
        )
        return action

    def _ladder_for(self, error_code: str) -> list[RetryAction]:
        """Ladder untuk kode error: exact match dulu, lalu prefix 6 karakter kelas.

        Kode varian tak terdaftar (mis. 'E-SW-04:cycle') mewarisi ladder kelasnya
        via prefix "E-XXX"; kode yang tak dikenal jatuh ke DEFAULT_LADDER.
        """
        ladder = ACTION_LADDER.get(error_code)
        if ladder is not None:
            return ladder
        prefix = error_code[:ERROR_PREFIX_LEN]
        for key, candidate in ACTION_LADDER.items():
            if key[:ERROR_PREFIX_LEN] == prefix:
                return candidate
        return DEFAULT_LADDER

    def record_retry(
        self, task_id: str, attempt: int, reason: str, action: str, detail: str = ""
    ) -> None:
        """Catat satu baris tabel retries (id 'retry_<ULID>', created_at now_iso())."""
        self.db.execute(
            "INSERT INTO retries(id, task_id, attempt, reason, action, detail, created_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (new_id("retry"), task_id, attempt, reason, action, detail, now_iso()),
        )

    async def handle_success(self, node_id: str) -> None:
        """Tandai node pulih berhasil — event ringkas 'node_recovered' (info)."""
        await self.events.alog("node_recovered", "info", {"node_id": node_id})
