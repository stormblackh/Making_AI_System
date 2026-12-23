"""tests/unit/test_dag_validate.py — test core.orchestrator.dag_validate.

Murni python tanpa LLM: seluruh kasus graph dibangun manual (dict ter-decode).
"""

from __future__ import annotations

from typing import Any

from core.config_loader import Settings
from core.orchestrator.dag_validate import (
    REASON_E_SW_04,
    REASON_E_SW_07,
    DagValidator,
    ValidationResult,
)


def _node(
    node_id: str,
    node_type: str = "research",
    title: str | None = None,
    acceptance: list[str] | None = None,
    tokens: int = 1000,
) -> dict[str, Any]:
    """Satu baris dag_nodes ter-decode (bentuk input validator)."""
    return {
        "id": node_id,
        "node_type": node_type,
        "title": title if title is not None else f"tugas {node_id}",
        "acceptance_criteria": (
            acceptance if acceptance is not None else ["kriteria terukur terpenuhi"]
        ),
        "est_cost": {"tokens": tokens, "rpm": 30},
    }


def _validate(
    settings: Settings,
    nodes: list[dict[str, Any]],
    edges: list[tuple[str, str]],
    budget_tokens: int = 10_000,
) -> ValidationResult:
    """Pintasan panggilan validator (keyword-only sesuai kontrak)."""
    return DagValidator(settings).validate(
        nodes=nodes, edges=edges, budget_tokens=budget_tokens
    )


# --------------------------------------------------------------------- test


def test_healthy_dag_four_nodes_ok(settings: Settings) -> None:
    """DAG sehat 4 node 3 edge -> ok, est_tokens_total = jumlah est tokens."""
    nodes = [
        _node("n_riset", "research", tokens=1_000),
        _node("n_kode", "code", tokens=2_000),
        _node("n_qa", "qa", tokens=500),
        _node("n_integrasi", "integration", tokens=100),
    ]
    edges = [("n_riset", "n_kode"), ("n_kode", "n_qa"), ("n_qa", "n_integrasi")]

    result = _validate(settings, nodes, edges)

    assert isinstance(result, ValidationResult)
    assert result.ok is True
    assert result.errors == []
    assert result.warnings == []
    assert result.est_tokens_total == 3_600


def test_single_node_without_edge_is_ok(settings: Settings) -> None:
    """Node tunggal tanpa edge BUKAN orphan (total node == 1)."""
    result = _validate(settings, [_node("n_solo", "code", tokens=500)], [])

    assert result.ok is True
    assert result.errors == []
    assert result.est_tokens_total == 500


def test_empty_dag_rejected(settings: Settings) -> None:
    """DAG tanpa node -> error minimal 1 node."""
    result = _validate(settings, [], [])

    assert result.ok is False
    assert any("minimal 1 node" in err for err in result.errors)


def test_cycle_two_nodes_detected(settings: Settings) -> None:
    """Cycle 2 node -> error E-SW-04 + find_cycle mengembalikan edge penyebab."""
    nodes = [_node("n_a", "code"), _node("n_b", "code")]
    edges = [("n_a", "n_b"), ("n_b", "n_a")]

    result = _validate(settings, nodes, edges)
    cycle = DagValidator(settings).find_cycle(nodes=nodes, edges=edges)

    assert result.ok is False
    assert any(
        err.startswith(f"{REASON_E_SW_04}: cycle terdeteksi") for err in result.errors
    )
    assert cycle  # back-edge non-kosong
    assert ("n_b", "n_a") in cycle or ("n_a", "n_b") in cycle


def test_self_loop_is_cycle(settings: Settings) -> None:
    """Self-loop (a, a) terdeteksi sebagai cycle oleh find_cycle."""
    nodes = [_node("n_a", "code")]
    edges = [("n_a", "n_a")]

    result = _validate(settings, nodes, edges)

    assert result.ok is False
    assert DagValidator(settings).find_cycle(nodes=nodes, edges=edges) == [("n_a", "n_a")]


def test_find_cycle_empty_on_healthy_dag(settings: Settings) -> None:
    """DAG sehat -> find_cycle kosong."""
    nodes = [_node("n_a"), _node("n_b"), _node("n_c")]
    edges = [("n_a", "n_b"), ("n_b", "n_c")]

    assert DagValidator(settings).find_cycle(nodes=nodes, edges=edges) == []


def test_orphan_node_detected(settings: Settings) -> None:
    """Node terisolasi total saat total node > 1 -> error orphan."""
    nodes = [_node("n_a", "research"), _node("n_b", "code"), _node("n_yatim", "qa")]
    edges = [("n_a", "n_b")]

    result = _validate(settings, nodes, edges)

    assert result.ok is False
    assert any(err.startswith("orphan") and "n_yatim" in err for err in result.errors)


def test_empty_acceptance_criteria_rejected(settings: Settings) -> None:
    """acceptance_criteria kosong / hanya blank -> error per node."""
    nodes = [
        _node("n_a", "code", acceptance=[]),
        _node("n_b", "code", acceptance=["   "]),
    ]
    edges = [("n_a", "n_b")]

    result = _validate(settings, nodes, edges)

    assert result.ok is False
    assert len([e for e in result.errors if "acceptance_criteria kosong" in e]) == 2


def test_missing_est_cost_on_network_node(settings: Settings) -> None:
    """Node runner network (research/code/asset_2d/qa) tanpa est tokens ->
    error; node lokal (asset_3d) tanpa est tidak error."""
    no_cost = _node("n_riset", "research", tokens=0)
    no_cost["est_cost"] = {}
    local_no_cost = _node("n_model3d", "asset_3d", tokens=0)
    local_no_cost["est_cost"] = {}

    result = _validate(settings, [no_cost, local_no_cost], [("n_riset", "n_model3d")])

    assert result.ok is False
    est_errors = [e for e in result.errors if e.startswith("est_cost kosong")]
    assert len(est_errors) == 1
    assert "n_riset" in est_errors[0]


def test_est_cost_completely_missing_on_qa_node(settings: Settings) -> None:
    """est_cost hilang total pada node qa -> error est_cost kosong."""
    node = _node("n_qa", "qa")
    del node["est_cost"]

    result = _validate(settings, [node], [])

    assert result.ok is False
    assert any(e.startswith("est_cost kosong") for e in result.errors)


def test_over_budget_rejected(settings: Settings) -> None:
    """SUM est tokens > budget_tokens -> error over budget (E-SW-07)."""
    nodes = [
        _node("n_a", "code", tokens=10_000),
        _node("n_b", "qa", tokens=10_000),
    ]

    result = _validate(settings, nodes, [("n_a", "n_b")], budget_tokens=15_000)

    assert result.ok is False
    assert any(
        err.startswith(f"{REASON_E_SW_07}: over budget") for err in result.errors
    )
    assert result.est_tokens_total == 20_000


def test_edge_to_missing_node_is_error(settings: Settings) -> None:
    """Edge merujuk node yang tidak ada -> error (bukan crash)."""
    nodes = [_node("n_a", "research")]
    edges = [("n_a", "n_hantu")]

    result = _validate(settings, nodes, edges)

    assert result.ok is False
    assert any("n_hantu" in err and "node tidak ada" in err for err in result.errors)


def test_warnings_duplicate_title_and_missing_integration(
    settings: Settings,
) -> None:
    """Judul duplikat & >1 node code tanpa integration -> warning, tetap ok."""
    nodes = [
        _node("n_a", "code", title="implementasi", tokens=100),
        _node("n_b", "code", title="implementasi", tokens=100),
        _node("n_c", "qa", tokens=100),
    ]
    edges = [("n_a", "n_c"), ("n_b", "n_c")]

    result = _validate(settings, nodes, edges)

    assert result.ok is True  # warning tidak membatalkan
    assert any("judul duplikat" in w for w in result.warnings)
    assert any("integration" in w for w in result.warnings)


def test_integration_node_present_suppresses_suggestion(
    settings: Settings,
) -> None:
    """Dengan node integration, saran tidak muncul walau code node > 1."""
    nodes = [
        _node("n_a", "code", tokens=100),
        _node("n_b", "code", tokens=100),
        _node("n_int", "integration", tokens=50),
    ]
    edges = [("n_a", "n_int"), ("n_b", "n_int")]

    result = _validate(settings, nodes, edges)

    assert result.ok is True
    assert not any("integration" in w for w in result.warnings)
