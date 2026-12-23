"""dag_validate — validasi DAG hasil dekomposisi sebelum di-emit (murni python).

Tanpa LLM: memeriksa ke-sehat-an graph hasil GoT-decompose — node minimal,
acyclic (Kahn, E-SW-04), orphan, acceptance_criteria, est_cost node runner
network, dan total estimasi token vs budget (E-SW-07, preventif §4.7
"estimasi biaya pada saat planning"). ``find_cycle`` mengembalikan edge
penyebab cycle via DFS back-edge (untuk pesan error & break-cycle).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import NODE_TYPE_TO_RUNNER, NodeType, Runner

REASON_E_SW_04 = "E-SW-04"  # cycle DAG (EDGE_CASES §4.4)
REASON_E_SW_07 = "E-SW-07"  # budget runaway — preventif saat planning (§4.7)

# Tipe node yang berjalan di runner network: est_cost.tokens WAJIB terisi.
_NETWORK_NODE_TYPES: frozenset[NodeType] = frozenset(
    node_type
    for node_type, runner in NODE_TYPE_TO_RUNNER.items()
    if runner == Runner.NETWORK
)

# Warna DFS untuk find_cycle (iteratif, tanpa rekursi demi batas stack).
_WHITE, _GRAY, _BLACK = 0, 1, 2


class ValidationResult(BaseModel):
    """Hasil validasi DAG: ok = tidak ada error (warning tidak membatalkan)."""

    ok: bool
    errors: list[str] = []
    warnings: list[str] = []
    est_tokens_total: int = 0


class DagValidator:
    """Validator DAG murni-python (tahap validate sebelum emit DAG)."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def validate(
        self,
        *,
        nodes: list[dict[str, Any]],
        edges: list[tuple[str, str]],
        budget_tokens: int,
    ) -> ValidationResult:
        """Validasi kumpulan node/edge ter-decode terhadap budget misi.

        ``nodes``: baris dag_nodes ter-decode (id, node_type, title,
        acceptance_criteria, est_cost). ``edges``: pasangan (src, dst).
        Semua masalah dikumpulkan; ``ok`` False bila ada satu saja error.
        """
        if not nodes:
            return ValidationResult(ok=False, errors=["DAG kosong: minimal 1 node"])

        node_ids = [str(node.get("id") or "") for node in nodes]
        known = set(node_ids)
        errors: list[str] = []
        warnings: list[str] = []

        # Edge yang merujuk node tidak ada -> error (dipisah dari Kahn).
        valid_edges: list[tuple[str, str]] = []
        for src, dst in edges:
            if src in known and dst in known:
                valid_edges.append((src, dst))
            else:
                errors.append(f"edge merujuk node tidak ada: ({src}, {dst})")

        # (b) acyclic via Kahn — cycle mustahil masuk dari generator (E-SW-04).
        if not _is_acyclic_kahn(known, valid_edges):
            cycle_edges = self.find_cycle(nodes=nodes, edges=edges)
            errors.append(f"{REASON_E_SW_04}: cycle terdeteksi: {cycle_edges}")

        # (c) orphan: node tanpa edge masuk/keluar sama sekali (hanya relevan
        # saat total node > 1; node tunggal boleh berdiri sendiri).
        if len(nodes) > 1:
            connected = {src for src, _ in edges} | {dst for _, dst in edges}
            for node_id in node_ids:
                if node_id not in connected:
                    errors.append(
                        f"orphan: node '{node_id}' tidak memiliki edge masuk/keluar"
                    )

        est_total = 0
        title_counts: dict[str, int] = {}
        type_counts: dict[str, int] = {}
        for node in nodes:
            node_id = str(node.get("id") or "")
            node_type = str(node.get("node_type") or "")
            title = str(node.get("title") or "")
            title_counts[title] = title_counts.get(title, 0) + 1
            type_counts[node_type] = type_counts.get(node_type, 0) + 1
            # (d) acceptance_criteria wajib terisi dan tidak kosong.
            acceptance = node.get("acceptance_criteria") or []
            if not any(str(item).strip() for item in acceptance):
                errors.append(f"acceptance_criteria kosong: node '{node_id}'")
            # (e) est_cost.tokens wajib > 0 untuk node runner network.
            tokens = _est_tokens(node)
            if node_type in _NETWORK_NODE_TYPES and tokens <= 0:
                errors.append(
                    f"est_cost kosong: node '{node_id}' "
                    f"(tipe {node_type}, runner network)"
                )
            est_total += max(tokens, 0)

        # (f) total estimasi token melebihi budget misi.
        if est_total > budget_tokens:
            errors.append(
                f"{REASON_E_SW_07}: over budget: estimasi {est_total} token "
                f"> budget {budget_tokens}"
            )

        # Warning (tidak membatalkan emit): judul duplikat.
        for title, count in title_counts.items():
            if count > 1:
                warnings.append(f"judul duplikat: '{title}' muncul {count}x")
        # Warning saran: >1 node code tanpa node integration penyatu.
        if (
            type_counts.get(NodeType.CODE.value, 0) > 1
            and type_counts.get(NodeType.INTEGRATION.value, 0) == 0
        ):
            warnings.append(
                "saran: tambahkan node 'integration' untuk menyatukan "
                "lebih dari 1 deliverable code"
            )

        return ValidationResult(
            ok=not errors,
            errors=errors,
            warnings=warnings,
            est_tokens_total=est_total,
        )

    def find_cycle(
        self,
        *,
        nodes: list[dict[str, Any]],
        edges: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        """Kembalikan daftar edge yang menyebabkan cycle (DFS back-edge).

        Back-edge (u, v) ditemukan saat DFS bertemu tetangga v yang masih
        berwarna abu (masih di jalur penelusuran aktif) — termasuk self-loop.
        Edge yang merujuk node di luar ``nodes`` diabaikan.
        """
        known = [str(node.get("id") or "") for node in nodes]
        known_set = set(known)
        adjacency: dict[str, list[str]] = {}
        for src, dst in edges:
            if src in known_set and dst in known_set:
                adjacency.setdefault(src, []).append(dst)

        color = {node_id: _WHITE for node_id in known}
        back_edges: list[tuple[str, str]] = []
        for start in known:
            if color[start] != _WHITE:
                continue
            color[start] = _GRAY
            stack: list[tuple[str, int]] = [(start, 0)]
            while stack:
                node, next_idx = stack[-1]
                neighbors = adjacency.get(node, [])
                if next_idx < len(neighbors):
                    stack[-1] = (node, next_idx + 1)
                    neighbor = neighbors[next_idx]
                    state = color.get(neighbor, _BLACK)
                    if state == _WHITE:
                        color[neighbor] = _GRAY
                        stack.append((neighbor, 0))
                    elif state == _GRAY:
                        back_edges.append((node, neighbor))  # tutup cycle
                else:
                    color[node] = _BLACK
                    stack.pop()
        return back_edges


def _is_acyclic_kahn(
    node_ids: set[str], edges: list[tuple[str, str]]
) -> bool:
    """Deteksi acyclic via Kahn: jumlah node ter-proses == total node."""
    indegree = {node_id: 0 for node_id in node_ids}
    adjacency: dict[str, list[str]] = {}
    for src, dst in edges:
        adjacency.setdefault(src, []).append(dst)
        indegree[dst] += 1
    ready = [node_id for node_id, degree in indegree.items() if degree == 0]
    processed = 0
    while ready:
        current = ready.pop()
        processed += 1
        for neighbor in adjacency.get(current, []):
            indegree[neighbor] -= 1
            if indegree[neighbor] == 0:
                ready.append(neighbor)
    return processed == len(node_ids)


def _est_tokens(node: dict[str, Any]) -> int:
    """Ambil estimasi token dari est_cost (dict ter-decode; toleran objek)."""
    est_cost = node.get("est_cost") or {}
    if isinstance(est_cost, dict):
        return int(est_cost.get("tokens") or 0)
    return int(getattr(est_cost, "tokens", 0) or 0)
