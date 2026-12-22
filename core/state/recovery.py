"""recovery — crash-recovery boot 6 langkah (SCHEMAS §6, E-END-04).

Urutan (fungsi `recover`, idempoten — aman dipanggil berulang):
  1. PRAGMA integrity_check; bila gagal -> pulihkan backup mais-*.db TERBARU
     dari backup_dir (copyfile menimpa db_path; dalam praktik recover dipanggil
     saat boot sebelum koneksi writer dipakai penuh) + event integrity_failed.
  2. Baca checkpoint kind='session' terakhir (dilaporkan di hasil).
  3. Node running/verifying -> 'interrupted' (proses pasti sudah mati; langkah
     ini MENIMPA state machine atas perintah §6 karena verifying->interrupted
     bukan transisi legal — dicatat cekpoin 'node' alasan crash_recovery).
  4. Baris artifacts tanpa file / sha256 berbeda -> file dihapus bila ada,
     baris di-DELETE, dicatat (E-SW: hash via core.paths.sha256_file).
  5. Node 'interrupted' dengan semua dependensi 'passed' -> transisi legal ke
     'ready' (via DagRepo.transition) lalu requeue_fn(node_id) bila diberikan
     (enqueue QueueRepo bersifat idempoten).
  6. events.log('session_recovered', payload laporan) -> return laporan.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import core.paths as paths_mod
from core.contracts import NodeState
from core.ids import new_id, now_iso
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo

RequeueFn = Callable[[str], Any]


def _find_latest_backup(backup_dir: Path) -> Path | None:
    """Backup mais-*.db paling baru (mtime, tie-break nama)."""
    if not backup_dir.is_dir():
        return None
    candidates = sorted(
        backup_dir.glob("mais-*.db"),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    return candidates[-1] if candidates else None


def _restore_backup(db: Database, backup: Path) -> None:
    """Salin backup menimpa db_path + buang WAL/SHM lama (data backup sudah
    ter-checkpoint via Online Backup API, WAL sisa crash jangan diterapkan)."""
    shutil.copyfile(backup, db.db_path)
    for suffix in ("-wal", "-shm"):
        stale = db.db_path.with_name(db.db_path.name + suffix)
        try:
            stale.unlink()
        except FileNotFoundError:
            pass


def _artifact_abs(path_str: str) -> Path | None:
    """Resolve path artifact relatif lewat PathJail; None bila di luar jail
    (PathViolation -> baris dianggap tidak valid, file tidak disentuh)."""
    p = Path(path_str)
    if p.is_absolute():
        return p
    try:
        return paths_mod.resolve_read(path_str)
    except paths_mod.PathViolation:
        return None


def _interrupt_running_nodes(db: Database) -> list[str]:
    """Langkah 3: tandai node running/verifying sebagai interrupted."""
    rows = db.query_all(
        "SELECT id, state, mission_id FROM dag_nodes WHERE state IN ('running','verifying')"
        " ORDER BY created_at ASC, id ASC"
    )
    if not rows:
        return []
    ts = now_iso()
    statements: list[tuple[str, Any]] = []
    for r in rows:
        statements.append(
            ("UPDATE dag_nodes SET state='interrupted', version=version+1, updated_at=?"
             " WHERE id=?", (ts, r["id"])))
        )
        statements.append(
            ("INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json, wal_lsn,"
              " created_at) VALUES(?,?,?,?,?,?,?)",
             (new_id("ckpt"), "node", r["mission_id"], r["id"],
              json.dumps({"from": r["state"], "to": "interrupted", "reason": "crash_recovery"}),
              None, ts)),
        )
    db.transaction(statements)
    return [r["id"] for r in rows]


def _purge_orphan_artifacts(db: Database) -> list[dict[str, Any]]:
    """Langkah 4: hapus baris artifact yang file-nya hilang / hash berbeda."""
    purged: list[dict[str, Any]] = []
    for art in db.query_all("SELECT * FROM artifacts ORDER BY created_at ASC, id ASC"):
        abs_path = _artifact_abs(art["path"])
        reason: str | None = None
        if abs_path is None:
            reason = "path_violation"
        elif not abs_path.exists():
            reason = "file_missing"
        else:
            try:
                if paths_mod.sha256_file(abs_path) != art["sha256"]:
                    abs_path.unlink()  # file ada tapi isinya berubah -> hapus file
                    reason = "sha256_mismatch"
            except OSError:
                reason = "unreadable"
        if reason is not None:
            db.execute("DELETE FROM artifacts WHERE id=?", (art["id"],))
            purged.append({"id": art["id"], "path": art["path"], "reason": reason})
    return purged


def _reactivate_interrupted(db: Database, requeue_fn: RequeueFn | None) -> list[str]:
    """Langkah 5: interrupted dengan dependensi passed -> ready (+ requeue_fn)."""
    rows = db.query_all(
        """
        SELECT n.id FROM dag_nodes n
        WHERE n.state='interrupted'
          AND NOT EXISTS (
            SELECT 1 FROM dag_edges e JOIN dag_nodes d ON d.id = e.src_node
            WHERE e.dst_node = n.id AND d.state != 'passed'
          )
        ORDER BY n.created_at ASC, n.id ASC
        """
    )
    dag = DagRepo(db)
    requeued: list[str] = []
    for r in rows:
        dag.transition(r["id"], NodeState.READY)
        if requeue_fn is None:
            continue
        try:
            requeue_fn(r["id"])
            requeued.append(r["id"])
        except Exception as exc:  # requeue gagal tidak boleh membatalkan recovery
            db.execute(
                "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
                (new_id("event"), now_iso(), "requeue_failed", "warn",
                 json.dumps({"node_id": r["id"], "error": str(exc)}, ensure_ascii=False)),
            )
    return requeued


def recover(
    db: Database,
    backup_dir: Path,
    events: EventsRepo,
    *,
    requeue_fn: RequeueFn | None = None,
) -> dict[str, Any]:
    """Jalankan crash-recovery 6 langkah; return laporan (idempoten).

    Laporan: integrity_ok, restored_from, interrupted (node yang ditandai),
    purged_artifacts, requeued (node yang requeue_fn-nya dipanggil),
    session_checkpoint (cekpoin 'session' terakhir).
    """
    report: dict[str, Any] = {
        "integrity_ok": True,
        "restored_from": None,
        "interrupted": [],
        "purged_artifacts": [],
        "requeued": [],
        "session_checkpoint": None,
    }

    # (1) integritas + restore dari backup terbaru bila rusak
    if not db.integrity_ok():
        report["integrity_ok"] = False
        backup = _find_latest_backup(Path(backup_dir))
        if backup is not None:
            _restore_backup(db, backup)
            report["restored_from"] = str(backup)
        events.log(
            "integrity_failed",
            "error",
            {"restored_from": report["restored_from"], "backup_dir": str(backup_dir)},
        )

    # (2) checkpoint 'session' terakhir — konteks lanjut sesi
    sess = db.query_one(
        "SELECT * FROM checkpoints WHERE kind='session'"
        " ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    if sess is not None:
        report["session_checkpoint"] = {
            "id": sess["id"],
            "created_at": sess["created_at"],
            "state": json.loads(sess["state_json"]) if sess["state_json"] else {},
        }

    # (3)-(5) tandai interrupted, purge artifact, reaktivasi + requeue
    report["interrupted"] = _interrupt_running_nodes(db)
    report["purged_artifacts"] = _purge_orphan_artifacts(db)
    report["requeued"] = _reactivate_interrupted(db, requeue_fn)

    # (6) catat laporan recovery
    events.log("session_recovered", "info", report)
    return report
