"""Unit test core/orchestrator/got_decompose.py — GoT 3 cabang + voting.

100% offline: NimEngine via fixture ``make_nim`` (httpx.MockTransport);
gap jitter dinol-kan agar test cepat. Tidak menyentuh modul W2-a1.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from core.config_loader import Settings
from core.contracts import (
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
)
from core.orchestrator.got_decompose import (
    DEFAULT_CRITIQUE,
    GOT_CANDIDATES,
    GotDecompose,
    GotPlan,
    NodeDraft,
    _sanitize_candidate,
)
from core.structured_output import StructuredOutput, StructuredOutputError
from tests.conftest import build_sse

# ------------------------------------------------------------------ fixture


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan gap jitter antar-panggilan agar test cepat."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def seq_handler(
    responses: list[str],
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler MockTransport berurutan: panggilan ke-n membalas responses[n-1]
    (elemen terakhir diulang). state['calls'] = jumlah panggilan,
    state['requests'] = daftar payload request."""
    state: dict[str, Any] = {"calls": 0, "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["requests"].append(json.loads(request.content))
        idx = min(state["calls"], len(responses)) - 1
        return httpx.Response(
            200,
            text=build_sse(responses[idx]),
            headers={"content-type": "text/event-stream"},
        )

    return handler, state


def make_spec() -> MissionSpec:
    """MissionSpec kecil untuk prompt dekomposisi."""
    return MissionSpec(
        mission_id="mission_got",
        goal_verbatim="buat tower-defense mini",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["6 menara"])],
        budget=Budget(tokens=50_000, wall_clock_s=3600, disk_mb=512),
    )


def got_plan_json() -> dict[str, Any]:
    """Payload GotPlan: 2 node + edge valid + edge merujuk key hantu 'ghost'."""
    return {
        "nodes": [
            {
                "key": "n1",
                "node_type": "research",
                "title": "Riset desain",
                "acceptance": ["ringkasan siap"],
                "est": {"tokens": 100},
            },
            {
                "key": "n2",
                "node_type": "code",
                "title": "Implementasi",
                "acceptance": ["lolos test"],
                "est": {"tokens": 200},
            },
        ],
        "edges": [["n1", "n2"], ["n1", "ghost"]],
        "rationale": "alur berurutan",
    }


def fenced(payload: Any) -> str:
    """Bungkus payload JSON dalam fenced block ala jawaban model."""
    return f"```json\n{json.dumps(payload)}\n```"


def _user_content(state: dict[str, Any], call: int) -> str:
    """Konten pesan user panggilan ke-`call` (indeks 0-based)."""
    return str(state["requests"][call]["messages"][-1]["content"])


# ------------------------------------------------------- sanitasi (murni)


def test_sanitize_candidate_drops_invalid_edges() -> None:
    """Edge merujuk key yang tidak ada dibuang; self-edge valid-key dipertahankan."""
    plan = GotPlan(
        nodes=[
            NodeDraft(
                key="a",
                node_type=NodeType.CODE,
                title="t",
                acceptance=["cukup"],
                est=EstCost(),
            )
        ],
        edges=[("a", "a"), ("a", "z"), ("z", "a")],
        rationale="r",
    )
    candidate = _sanitize_candidate(plan)
    assert candidate is not None
    assert candidate.edges == [("a", "a")]


def test_sanitize_candidate_empty_nodes_skipped() -> None:
    """Kandidat tanpa node sama sekali -> None (dilewati decompose)."""
    assert _sanitize_candidate(GotPlan(nodes=[], edges=[], rationale="")) is None


def test_node_draft_acceptance_min_one() -> None:
    """acceptance wajib minimal 1 (validator Pydantic menolak list kosong)."""

    class _Probe(BaseModel):
        draft: NodeDraft

    with pytest.raises(ValueError):  # ValidationError: acceptance minimal 1 item
        _Probe(
            draft=NodeDraft(
                key="a", node_type=NodeType.QA, title="t", acceptance=[], est=EstCost()
            )
        )


# ------------------------------------------------------------- decompose


async def test_decompose_three_branches_three_candidates(make_nim, fast_gap) -> None:
    """3 cabang GoT -> 3 kandidat (3 panggilan LLM); edge invalid dibuang;
    sudut pandang berbeda + konteks tambahan terkirim dalam prompt."""
    body = fenced(got_plan_json())
    handler, state = seq_handler([body] * GOT_CANDIDATES)
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec(), context="konteks uji")

    assert state["calls"] == 3
    assert len(candidates) == 3
    for candidate in candidates:
        assert [n.key for n in candidate.nodes] == ["n1", "n2"]
        assert [n.node_type for n in candidate.nodes] == [
            NodeType.RESEARCH,
            NodeType.CODE,
        ]
        assert candidate.edges == [("n1", "n2")]  # edge -> 'ghost' dibuang
        assert candidate.rationale == "alur berurutan"

    # Tiga sudut pandang berbeda masing-masing terkirim tepat satu kali.
    contents = [_user_content(state, i) for i in range(3)]
    for marker in ("SEKUENSIAL AMAN", "PARALEL-AGRESIF", "RISIKO-MINIMAL"):
        assert sum(marker in c for c in contents) == 1
    # Brief spec + konteks tambahan ikut dalam tiap prompt.
    assert all("tower-defense" in c for c in contents)
    assert all("konteks uji" in c for c in contents)


async def test_decompose_skips_empty_candidate(make_nim, fast_gap) -> None:
    """Satu cabang balas kandidat kosong -> hanya 2 kandidat yang kembali."""
    good = fenced(got_plan_json())
    empty = fenced({"nodes": [], "edges": [], "rationale": ""})
    handler, state = seq_handler([good, good, empty])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())

    assert state["calls"] == 3
    assert len(candidates) == 2


async def test_decompose_all_branches_fail_raises(make_nim, fast_gap) -> None:
    """Semua cabang gagal diparse (setelah repair-pass) -> StructuredOutputError."""
    handler, state = seq_handler(["bukan json sama sekali"])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    with pytest.raises(StructuredOutputError):
        await got.decompose(make_spec())

    per_branch = fast_gap.nim.limits.structured_repair_attempts + 1
    assert state["calls"] == GOT_CANDIDATES * per_branch


# ----------------------------------------------------------------- vote


async def test_vote_picks_chosen_index(make_nim, fast_gap) -> None:
    """Vote mengembalikan kandidat pada chosen_index + critique model."""
    plan = fenced(got_plan_json())
    vote = fenced({"chosen_index": 1, "critique": "paling seimbang", "merge_notes": ""})
    handler, state = seq_handler([plan, plan, plan, vote])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())

    assert picked is candidates[1]
    assert critique == "paling seimbang"
    # Prompt voting memuat ringkasan kandidat: judul node + jumlah edge + alasan.
    content = _user_content(state, 3)
    assert "[KANDIDAT 1]" in content
    assert "Riset desain" in content
    assert "alur berurutan" in content


async def test_vote_out_of_range_falls_back_to_first(make_nim, fast_gap) -> None:
    """chosen_index di luar jangkauan -> fallback kandidat pertama + critique default."""
    plan = fenced(got_plan_json())
    vote = fenced({"chosen_index": 9, "critique": "aneh"})
    handler, _state = seq_handler([plan, plan, plan, vote])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())

    assert picked is candidates[0]
    assert critique == DEFAULT_CRITIQUE


async def test_vote_llm_failure_falls_back_to_first(make_nim, fast_gap) -> None:
    """Vote gagal diparse total -> fallback kandidat pertama + critique default."""
    plan = fenced(got_plan_json())
    handler, state = seq_handler([plan, plan, plan, "bukan json"])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())

    assert picked is candidates[0]
    assert critique == DEFAULT_CRITIQUE
    per_call = fast_gap.nim.limits.structured_repair_attempts + 1
    # w6: multi-judge — tiap hakim menguras per_call panggilan repair yang sama.
    judges = fast_gap.ensembles.vote_judges if fast_gap.ensembles.enabled else 1
    assert state["calls"] == 3 + judges * per_call


async def test_vote_empty_candidates_raises(settings: Settings) -> None:
    """Vote tanpa kandidat -> ValueError (structured tak tersentuh di jalur ini)."""
    got = GotDecompose(settings, None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tidak ada kandidat"):
        await got.vote([], make_spec())


# ---------------------------------------------------------------- w6 ensembles
# Cross-model GoT: cabang memakai model BERBEDA; multi-judge vote: mayoritas.


async def test_decompose_cross_model_pakai_chain_berbeda(make_nim, fast_gap) -> None:
    """w6: tiap cabang GoT mengirim ke model chain BERBEDA (diversitas model)."""
    fast_gap.ensembles.enabled = True
    fast_gap.ensembles.got_cross_model = True
    fast_gap.ensembles.vote_judges = 1  # vote tetap single di test ini
    plan = fenced(got_plan_json())
    handler, state = seq_handler([plan, plan, plan])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    assert len(candidates) == 3
    # Model request per cabang: orchestrator -> coder -> worker (SSOT chains).
    models = [req["model"] for req in state["requests"]]
    assert models == [
        fast_gap.models.orchestrator[0],
        fast_gap.models.coder[0],
        fast_gap.models.worker[0],
    ]


async def test_vote_multi_judge_mayoritas(make_nim, fast_gap) -> None:
    """w6: 3 hakim (chain beda) memilih berbeda -> mayoritas menang, seri -> terkecil."""
    fast_gap.ensembles.enabled = True
    fast_gap.ensembles.got_cross_model = False  # decompose seragam agar seq mudah
    fast_gap.ensembles.vote_judges = 3
    plan = fenced(got_plan_json())
    votes = [
        fenced({"chosen_index": 2, "critique": "hakim A"}),
        fenced({"chosen_index": 2, "critique": "hakim B"}),
        fenced({"chosen_index": 0, "critique": "hakim C (minoritas)"}),
    ]
    handler, state = seq_handler([plan, plan, plan, *votes])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())
    assert picked is candidates[2]  # mayoritas 2-1
    assert critique == "hakim A"  # critique hakim pertama yang memilih pemenang
    # 3 hakim memakai chain beda: orchestrator, critic_code, summarizer.
    vote_models = [req["model"] for req in state["requests"][3:]]
    assert vote_models == [
        fast_gap.models.orchestrator[0],
        fast_gap.models.critic_code[0],
        fast_gap.models.summarizer[0],
    ]


async def test_vote_multi_judge_seri_index_terkecil(make_nim, fast_gap) -> None:
    """w6: seri suara antara hakim -> kandidat index terkecil (deterministik)."""
    fast_gap.ensembles.enabled = True
    fast_gap.ensembles.got_cross_model = False
    fast_gap.ensembles.vote_judges = 2
    plan = fenced(got_plan_json())
    votes = [
        fenced({"chosen_index": 1, "critique": "hakim A pilih 1"}),
        fenced({"chosen_index": 2, "critique": "hakim B pilih 2"}),
    ]
    handler, _state = seq_handler([plan, plan, plan, *votes])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())
    assert picked is candidates[1]  # seri 1-1 -> index terkecil
    assert critique == "hakim A pilih 1"


async def test_ensembles_off_perilaku_klasik(make_nim, fast_gap) -> None:
    """Gate OFF: seluruh cabang + vote memakai chain orchestrator tunggal."""
    fast_gap.ensembles.enabled = False
    plan = fenced(got_plan_json())
    vote = fenced({"chosen_index": 0, "critique": "klasik"})
    handler, state = seq_handler([plan, plan, plan, vote])
    engine = make_nim(handler)
    got = GotDecompose(fast_gap, StructuredOutput(engine, fast_gap))

    candidates = await got.decompose(make_spec())
    picked, critique = await got.vote(candidates, make_spec())
    assert picked is candidates[0]
    assert critique == "klasik"
    models = [req["model"] for req in state["requests"]]
    assert models == [fast_gap.models.orchestrator[0]] * 4
