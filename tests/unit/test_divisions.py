"""Unit test core/swarm/divisions.py — routing DivisionHead worker/critic.

Murni tabel: tanpa DB/jaringan; hanya kontrak NodeType.
"""

from __future__ import annotations

import pytest

from core.contracts import NodeType
from core.swarm.divisions import DivisionHead


def test_worker_routing_all_node_types() -> None:
    """worker_for: setiap tipe node → (kind, agent_id default) sesuai spec W3-c."""
    head = DivisionHead()
    expected = {
        NodeType.RESEARCH: ("research", "worker_research_1"),
        NodeType.CODE: ("code", "worker_coder_1"),
        NodeType.ASSET_2D: ("asset_2d", "worker_asset_2d"),
        NodeType.ASSET_3D: ("asset_3d", "worker_asset_3d"),
        NodeType.ASSET_VIDEO: ("asset_video", "worker_asset_video"),
        NodeType.ASSET_AUDIO: ("asset_audio", "worker_asset_audio"),
        NodeType.QA: ("qa", "head_qa_sre"),
        NodeType.INTEGRATION: ("code", "worker_coder_2"),
    }
    for node_type, want in expected.items():
        assert head.worker_for(node_type) == want, node_type


def test_worker_kind_map_values() -> None:
    """WORKER_KIND: kind sejenis untuk research/code/asset_*; qa→'qa'; integration→'code'."""
    head = DivisionHead()
    assert head.WORKER_KIND[NodeType.QA] == "qa"
    assert head.WORKER_KIND[NodeType.INTEGRATION] == "code"
    for node_type in (NodeType.RESEARCH, NodeType.CODE, NodeType.ASSET_2D,
                      NodeType.ASSET_3D, NodeType.ASSET_VIDEO, NodeType.ASSET_AUDIO):
        assert head.WORKER_KIND[node_type] == node_type.value


def test_critic_vision_qa_for_media() -> None:
    """critic_for: node aset visual dikritik VisionQa (agent worker_vision_qa)."""
    head = DivisionHead()
    for node_type in (NodeType.ASSET_2D, NodeType.ASSET_3D,
                      NodeType.ASSET_VIDEO, NodeType.ASSET_AUDIO):
        assert head.critic_for(node_type) == ("vision_qa", "worker_vision_qa")


def test_critic_auditor_for_text_and_code() -> None:
    """critic_for: node teks/kode (code/research/qa/integration) dikritik Auditor."""
    head = DivisionHead()
    for node_type in (NodeType.CODE, NodeType.RESEARCH, NodeType.QA, NodeType.INTEGRATION):
        assert head.critic_for(node_type) == ("auditor", "head_qa_sre")


def test_needs_critic_all_except_qa() -> None:
    """needs_critic: semua tipe node dikritik KECUALI qa (critic-nya sendiri)."""
    head = DivisionHead()
    assert head.needs_critic(NodeType.QA) is False
    for node_type in NodeType:
        if node_type == NodeType.QA:
            continue
        assert head.needs_critic(node_type) is True, node_type


def test_unknown_node_type_rejected() -> None:
    """Tipe node asing ditolak eksplisit (bukan KeyError diam-diam)."""
    head = DivisionHead()
    with pytest.raises(ValueError):  # noqa: PT011 — pesan tidak dites ketat
        head.worker_for("tidak_ada")  # type: ignore[arg-type]
