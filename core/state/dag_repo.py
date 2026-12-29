"""dag_repo — CRUD misi + node/edge DAG + jurnal transisi state (SCHEMAS §5-6, ROADMAP Fase 2).

Disiplin (CONVENTIONS §4):
  - Transisi state node WAJIB lewat `transition()` di repo ini: satu transaksi
    atomik berisi UPDATE dag_nodes + INSERT checkpoints(kind='node') +
    INSERT events(kind='node_transition') — granular-commit (SCHEMAS §6).
  - Legal-transition guard memakai `core.contracts.assert_transition`
    (IllegalTransition = bug kode, diteruskan ke pemanggil).
  - Kolom JSON (acceptance_criteria, est_cost, skill_refs) di-decode saat baca.

Asumsi single-writer: pembacaan pra-transaksi memakai koneksi reader (WAL),
lalu batch tulis lewat `Database.transaction` yang memegang lock writer.
"""

from __future__ import annotations

import json
from typing import Any

from core.contracts import (
    EstCost,
    MissionSpec,
    MissionStatus,
    NodeState,
    NodeType,
    assert_transition,
)
from core.ids import new_id, now_iso
from core.state.db import Database

# Kolom JSON dag_nodes yang harus di-decode saat baca.
_JSON_NODE_FIELDS = ("acceptance_criteria", "est_cost", "skill_refs")

# Status misi yang dianggap "masih hidup" (belum selesai).
INFLIGHT_STATUSES = ("planning", "running", "paused")


def decode_node_row(row: dict[str, Any]) -> dict[str, Any]:
    """Decode kolom JSON sebuah baris dag_nodes (acceptance/est_cost/skill_refs).

    skill_refs NULL dibiarkan None (absensi berbeda dari list kosong);
    acceptance_criteria & est_cost NOT NULL sehingga selalu ter-decode.
    """
    out = dict(row)
    for field in _JSON_NODE_FIELDS:
        raw = out.get(field)
        if raw is not None:
            out[field] = json.loads(raw)
    return out


class DagRepo:
    """Repo tunggal untuk missions, dag_nodes, dag_edges + transisi state node."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------- missions

    def create_mission(
        self,
        raw_input: str,
        spec: MissionSpec,
        budget_tokens: int,
        session_id: str,
        status: str = "planning",
        complexity: str | None = None,
    ) -> str:
        """Buat baris missions; return mission_id (ULID baru).

        `mission_id` di dalam spec disinkronkan dengan PK baris supaya JSON
        tersimpan selalu konsisten dengan identitas misi di DB.
        `complexity` (w6.1): easy|medium|hard|critical dari classify_complexity
        (migrasi 003); None -> NULL (pra-w6 / gate off, worker baca medium).
        """
        mission_id = new_id("mission")
        stored = spec.model_copy(update={"mission_id": mission_id})
        status_val = MissionStatus(str(status)).value
        self.db.execute(
            "INSERT INTO missions(id, raw_input, mission_spec, status, budget_tokens,"
            " spent_tokens, created_at, session_id, complexity) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                mission_id,
                raw_input,
                stored.model_dump_json(),
                status_val,
                budget_tokens,
                0,
                now_iso(),
                session_id,
                complexity,
            ),
        )
        return mission_id

    def update_mission_status(
        self,
        mission_id: str,
        status: str,
        *,
        spent_tokens: int | None = None,
        ended: bool = False,
    ) -> None:
        """Ubah status misi; opsional akumulasi spent_tokens dan set ended_at."""
        status_val = MissionStatus(str(status)).value
        sets = ["status=?"]
        params: list[Any] = [status_val]
        if spent_tokens is not None:
            sets.append("spent_tokens=spent_tokens+?")
            params.append(spent_tokens)
        if ended:
            sets.append("ended_at=?")
            params.append(now_iso())
        params.append(mission_id)
        self.db.execute(f"UPDATE missions SET {', '.join(sets)} WHERE id=?", params)

    def get_mission(self, mission_id: str) -> dict[str, Any] | None:
        """Satu baris missions; mission_spec/assumptions/alternates di-decode."""
        row = self.db.query_one("SELECT * FROM missions WHERE id=?", (mission_id,))
        if row is None:
            return None
        for field in ("mission_spec", "assumptions", "alternates"):
            raw = row.get(field)
            if raw is not None:
                row[field] = json.loads(raw)
        return row

    def missions_inflight(self) -> list[dict[str, Any]]:
        """Misi berstatus planning|running|paused, terlama dulu."""
        ph = ",".join("?" for _ in INFLIGHT_STATUSES)
        return self.db.query_all(
            f"SELECT * FROM missions WHERE status IN ({ph}) ORDER BY created_at ASC, id ASC",
            INFLIGHT_STATUSES,
        )

    # ------------------------------------------------------------- nodes/edges

    def create_node(
        self,
        mission_id: str,
        node_type: NodeType,
        title: str,
        acceptance: list[str],
        est_cost: EstCost,
        skill_refs: list[str] | None = None,
    ) -> str:
        """Buat node baru: state 'pending', attempt 0, version 1 (optimistic lock)."""
        node_id = new_id("node")
        ts = now_iso()
        self.db.execute(
            "INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,"
            " state, attempt, est_cost, skill_refs, version, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                node_id,
                mission_id,
                str(node_type),
                title,
                json.dumps(acceptance, ensure_ascii=False),
                NodeState.PENDING.value,
                0,
                est_cost.model_dump_json(),
                json.dumps(skill_refs) if skill_refs is not None else None,
                1,
                ts,
                ts,
            ),
        )
        return node_id

    def add_edge(
        self, mission_id: str, src_node: str, dst_node: str, edge_type: str = "dependency"
    ) -> str:
        """Tambah edge src→dst (dst bergantung pada src); UNIQUE(src,dst) dijaga DB."""
        edge_id = new_id("edge")
        self.db.execute(
            "INSERT INTO dag_edges(id, mission_id, src_node, dst_node, edge_type, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (edge_id, mission_id, src_node, dst_node, edge_type, now_iso()),
        )
        return edge_id

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        """Satu node (kolom JSON ter-decode) atau None."""
        row = self.db.query_one("SELECT * FROM dag_nodes WHERE id=?", (node_id,))
        return decode_node_row(row) if row else None

    def nodes_by_mission(self, mission_id: str) -> list[dict[str, Any]]:
        """Semua node misi (kolom JSON ter-decode), urut created_at."""
        rows = self.db.query_all(
            "SELECT * FROM dag_nodes WHERE mission_id=? ORDER BY created_at ASC, id ASC",
            (mission_id,),
        )
        return [decode_node_row(r) for r in rows]

    def dependencies(self, node_id: str) -> list[str]:
        """ID node yang menjadi prasyarat node ini (edge masuk, semua edge_type)."""
        rows = self.db.query_all(
            "SELECT src_node FROM dag_edges WHERE dst_node=? ORDER BY created_at ASC", (node_id,)
        )
        return [r["src_node"] for r in rows]

    def dependents(self, node_id: str) -> list[str]:
        """ID node yang bergantung pada node ini (edge keluar, semua edge_type)."""
        rows = self.db.query_all(
            "SELECT dst_node FROM dag_edges WHERE src_node=? ORDER BY created_at ASC", (node_id,)
        )
        return [r["dst_node"] for r in rows]

    # ------------------------------------------------------------- transisi

    def transition(
        self,
        node_id: str,
        to: NodeState | str,
        *,
        bump_attempt: bool = False,
        result_summary: str | None = None,
        assigned_worker: str | None = None,
        model_used: str | None = None,
        check: bool = True,
    ) -> None:
        """Transisi state node ATOMIK: UPDATE + checkpoint + event dalam 1 transaksi.

        raise IllegalTransition (diteruskan) bila transisi ilegal dan check=True.
        Setiap transisi menaikkan `version` (optimistic lock E-SW-06).
        """
        to_state = NodeState(str(to))
        node = self.get_node(node_id)
        if node is None:
            raise ValueError(f"node {node_id} tidak ditemukan")
        frm_state = NodeState(str(node["state"]))
        if check:
            assert_transition(node_id, frm_state, to_state)

        ts = now_iso()
        sets = ["state=?", "attempt=attempt+?", "version=version+1", "updated_at=?"]
        params: list[Any] = [to_state.value, 1 if bump_attempt else 0, ts]
        if result_summary is not None:
            sets.append("result_summary=?")
            params.append(result_summary)
        if assigned_worker is not None:
            sets.append("assigned_worker=?")
            params.append(assigned_worker)
        if model_used is not None:
            sets.append("model_used=?")
            params.append(model_used)

        new_attempt = int(node["attempt"]) + (1 if bump_attempt else 0)
        new_version = int(node["version"]) + 1
        journal = {
            "from": frm_state.value,
            "to": to_state.value,
            "attempt": new_attempt,
            "version": new_version,
        }
        statements: list[tuple[str, Any]] = [
            (
                f"UPDATE dag_nodes SET {', '.join(sets)} WHERE id=? AND state=?",
                (*params, node_id, frm_state.value),
            ),
            (
                "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json,"
                " wal_lsn, created_at) VALUES(?,?,?,?,?,?,?)",
                (
                    new_id("ckpt"),
                    "node",
                    node["mission_id"],
                    node_id,
                    json.dumps(journal, ensure_ascii=False),
                    None,
                    ts,
                ),
            ),
            (
                "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
                (
                    new_id("event"),
                    ts,
                    "node_transition",
                    "info",
                    json.dumps(
                        {"node_id": node_id, "from": frm_state.value, "to": to_state.value},
                        ensure_ascii=False,
                    ),
                ),
            ),
        ]
        self.db.transaction(statements)

    # ------------------------------------------------------------- agregat DAG

    def recalc_ready(self, mission_id: str) -> list[str]:
        """Node 'pending' dengan SEMUA dependensi 'passed' → transisi ke 'ready'.

        Node tanpa dependensi (akar DAG) otomatis ready (kondisi kosong = benar).
        Return daftar node_id yang berhasil ditransisikan.
        """
        rows = self.db.query_all(
            """
            SELECT n.id FROM dag_nodes n
            WHERE n.mission_id=? AND n.state='pending'
              AND NOT EXISTS (
                SELECT 1 FROM dag_edges e JOIN dag_nodes d ON d.id = e.src_node
                WHERE e.dst_node = n.id AND d.state != 'passed'
              )
            ORDER BY n.created_at ASC, n.id ASC
            """,
            (mission_id,),
        )
        ready: list[str] = []
        for r in rows:
            self.transition(r["id"], NodeState.READY)
            ready.append(r["id"])
        return ready

    def mark_blocked(self, mission_id: str) -> list[str]:
        """Node 'pending' dengan dependensi failed/dead_letter → transisi ke 'blocked'."""
        rows = self.db.query_all(
            """
            SELECT DISTINCT n.id FROM dag_nodes n
            JOIN dag_edges e ON e.dst_node = n.id
            JOIN dag_nodes d ON d.id = e.src_node
            WHERE n.mission_id=? AND n.state='pending' AND d.state IN ('failed','dead_letter')
            ORDER BY n.id ASC
            """,
            (mission_id,),
        )
        blocked: list[str] = []
        for r in rows:
            self.transition(r["id"], NodeState.BLOCKED)
            blocked.append(r["id"])
        return blocked

    def is_acyclic(self, mission_id: str) -> bool:
        """Deteksi siklus pada dag_edges misi via algoritma Kahn (topological sort)."""
        edges = self.db.query_all(
            "SELECT src_node, dst_node FROM dag_edges WHERE mission_id=?", (mission_id,)
        )
        nodes: set[str] = set()
        indeg: dict[str, int] = {}
        adj: dict[str, list[str]] = {}
        for e in edges:
            src, dst = e["src_node"], e["dst_node"]
            nodes.update((src, dst))
            indeg.setdefault(src, 0)
            indeg[dst] = indeg.get(dst, 0) + 1
            adj.setdefault(src, []).append(dst)
        if not nodes:
            return True  # tanpa edge sama sekali -> pasti asiklik
        frontier = [n for n in nodes if indeg[n] == 0]
        visited = 0
        while frontier:
            cur = frontier.pop()
            visited += 1
            for nxt in adj.get(cur, ()):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    frontier.append(nxt)
        return visited == len(nodes)

    def count_by_state(self, mission_id: str) -> dict[str, int]:
        """Hitungan node per state untuk satu misi (hanya state yang ada)."""
        rows = self.db.query_all(
            "SELECT state, COUNT(*) AS n FROM dag_nodes WHERE mission_id=? GROUP BY state",
            (mission_id,),
        )
        return {r["state"]: int(r["n"]) for r in rows}

    def all_passed(self, mission_id: str) -> bool:
        """True bila misi punya >= 1 node dan semuanya 'passed'."""
        row = self.db.query_one(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN state='passed' THEN 1 ELSE 0 END) AS p"
            " FROM dag_nodes WHERE mission_id=?",
            (mission_id,),
        )
        return bool(row and row["n"] > 0 and row["n"] == row["p"])
