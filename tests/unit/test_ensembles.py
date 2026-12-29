"""Unit test core/nimmesh/ensembles.py — lapisan test-time-compute w6.

Cakupan:
  - policy_for: pemetaan kompleksitas -> kebijakan (default konservatif);
  - canonical: hash kanonik stabil (urutan kunci);
  - classify_complexity: sukses / skema salah / gagal total -> medium;
  - best_of_n: hakim valid memilih, heuristik panjang tanpa hakim,
    semua gagal -> AllModelsFailed, semua partial -> partial terakhir;
  - self_consistency: mayoritas kanonik, tanpa mayoritas -> sampel pertama,
    n <= 1 -> satu panggilan;
  - mixture_of_agents: synthesizer menggabungkan, synthesizer gagal ->
    jawaban layer-1 terpanjang, semua layer-1 gagal -> AllModelsFailed.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from core.config_loader import Settings
from core.nimmesh import AllModelsFailed, ChatRequest
from core.nimmesh.ensembles import (
    best_of_n,
    canonical,
    classify_complexity,
    mixture_of_agents,
    policy_for,
    self_consistency,
)
from core.structured_output import StructuredOutput
from tests.conftest import build_sse


class _Answer(BaseModel):
    """Skema sampel untuk voting self-consistency."""

    value: int


def _chat_handler(
    contents: list[str], requests: list[dict[str, Any]] | None = None
) -> Any:
    """Handler SSE berurutan: panggilan ke-n memuat contents[n] (terakhir diulang)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(json.loads(request.content))
        idx = 0 if not requests or len(requests) == 0 else len(requests) - 1
        content = contents[min(idx, len(contents) - 1)]
        return httpx.Response(
            200, text=build_sse(content), headers={"content-type": "text/event-stream"}
        )

    return handler


def _fenced(obj: dict[str, Any] | BaseModel) -> str:
    """Bungkus JSON dalam pagar (pola jawaban terstruktur modul lain)."""
    if isinstance(obj, BaseModel):
        obj = obj.model_dump()
    return f"```json\n{json.dumps(obj)}\n```"


# ---------------------------------------------------------------- policy_for


def test_policy_for_mapping(settings: Settings) -> None:
    """Tiap kompleksitas punya kebijakan; tak dikenal -> konservatif."""
    assert policy_for(settings, "easy")["n_samples"] >= 1
    hard = policy_for(settings, "hard")
    assert hard["n_samples"] >= 2 and hard["debate"] and hard["moa"]
    unknown = policy_for(settings, "tidak-ada")
    assert unknown == {"n_samples": 1, "debate": False, "moa": False}


# ---------------------------------------------------------------- canonical


def test_canonical_stabil_antara_instans() -> None:
    """Hash kanonik sama untuk nilai setara; beda untuk nilai beda."""
    assert canonical(_Answer(value=7)) == canonical(_Answer(value=7))
    assert canonical(_Answer(value=7)) != canonical(_Answer(value=8))


# ------------------------------------------------- classify_complexity


async def test_classify_complexity_sukses(make_nim, fast_gap_like) -> None:
    """Model router membalas tingkat valid -> diteruskan."""
    handler = _chat_handler([_fenced({"complexity": "hard", "reason": "multi-disiplin"})])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    verdict = await classify_complexity(structured, "buat game tower defense lengkap")
    assert verdict.complexity == "hard"
    assert "multi-disiplin" in verdict.reason


async def test_classify_complexity_skema_salah_fallback_medium(
    make_nim, fast_gap_like
) -> None:
    """Skema salah terus -> default medium (routing tidak menggugurkan misi)."""
    handler = _chat_handler(["sama sekali bukan json sama sekali"])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    verdict = await classify_complexity(structured, "tugas apa pun")
    assert verdict.complexity == "medium"


async def test_classify_complexity_teks_kosong(fast_gap_like) -> None:
    """Brief kosong -> medium tanpa menyentuh model."""
    structured = StructuredOutput(None, fast_gap_like)  # type: ignore[arg-type]
    verdict = await classify_complexity(structured, "")
    assert verdict.complexity == "medium"


# ---------------------------------------------------------------- best_of_n


async def test_best_of_n_hakim_memilih_draf_terbaik(make_nim, fast_gap_like) -> None:
    """3 draf + hakim memilih index 1 -> draf ke-1 (bukan heuristik panjang)."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler(
        [
            "draf nol pendek",
            "draf satu sangat panjang " * 3,
            "draf dua",
            _fenced({"best_index": 1, "reasons": "paling lengkap"}),
        ],
        requests,
    )
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    out = await best_of_n(
        engine,
        req,
        [["m1"], ["m2"], ["m3"]],
        judge_prompt="pilih terbaik",
        structured=structured,
    )
    assert out.startswith("draf satu")
    # 3 draf + 1 hakim (judge pakai chain critic_code).
    assert len(requests) == 4


async def test_best_of_n_tanpa_hakim_pakai_terpanjang(make_nim) -> None:
    """Tanpa hakim -> draf utuh terpanjang menang (heuristik)."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler(
        ["pendek", "sangat panjang sekali benar-benar panjang", "sedang"], requests
    )
    engine = make_nim(handler)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    out = await best_of_n(engine, req, [["m1"], ["m2"], ["m3"]])
    assert "sangat panjang" in out


async def test_best_of_n_semua_gagal_raise(make_nim) -> None:
    """Seluruh chain 500 -> AllModelsFailed (jangan ditelan)."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    engine = make_nim(handler)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    with pytest.raises(AllModelsFailed):
        await best_of_n(engine, req, [["m1"], ["m2"]])


# ------------------------------------------------------------ self_consistency


async def test_self_consistency_mayoritas(make_nim, fast_gap_like) -> None:
    """3 sampel: {7, 7, 9} -> mayoritas 7 dengan 2 suara."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler(
        [
            _fenced({"value": 7}),
            _fenced({"value": 7}),
            _fenced({"value": 9}),
        ],
        requests,
    )
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    value, votes, valid = await self_consistency(
        structured, _Answer, [{"role": "user", "content": "q"}], chain=["m1"], n=3
    )
    assert value.value == 7
    assert (votes, valid) == (2, 3)


async def test_self_consistency_tanpa_mayoritas_ambil_pertama(
    make_nim, fast_gap_like
) -> None:
    """Semua jawaban beda -> sampel pertama (deterministik, bukan error)."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler(
        [_fenced({"value": 1}), _fenced({"value": 2}), _fenced({"value": 3})], requests
    )
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    value, votes, valid = await self_consistency(
        structured, _Answer, [{"role": "user", "content": "q"}], chain=["m1"], n=3
    )
    assert value.value == 1
    assert votes == 1


async def test_self_consistency_n_satu(make_nim, fast_gap_like) -> None:
    """n <= 1 -> satu panggilan langsung (jalur cepat)."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler([_fenced({"value": 5})], requests)
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap_like)
    value, votes, valid = await self_consistency(
        structured, _Answer, [{"role": "user", "content": "q"}], chain=["m1"], n=1
    )
    assert (value.value, votes, valid) == (5, 1, 1)
    assert len(requests) == 1


# ------------------------------------------------------- mixture_of_agents


async def test_moa_synthesizer_menggabungkan(make_nim) -> None:
    """Layer-1 dua model -> synthesizer membalas jawaban final gabungan."""
    requests: list[dict[str, Any]] = []
    handler = _chat_handler(
        ["jawaban model satu", "jawaban model dua", "GABUNGAN FINAL TERBAIK"], requests
    )
    engine = make_nim(handler)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    out = await mixture_of_agents(engine, req, [["m1"], ["m2"]], ["ms"])
    assert "GABUNGAN FINAL TERBAIK" in out
    # Prompt synthesizer memuat kedua jawaban layer-1 + tugas asli.
    synth_body = requests[-1]
    content = synth_body["messages"][-1]["content"]
    assert "jawaban model satu" in content
    assert "jawaban model dua" in content
    assert "tugas" in content


async def test_moa_synthesizer_gagal_fallback_layer1(make_nim) -> None:
    """Synthesizer 5xx -> jawaban layer-1 terpanjang (falloff, bukan error)."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:  # layer-1 sehat
            return httpx.Response(
                200, text=build_sse("pendek"), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(500, text="mati")  # synthesizer + chain-nya gagal

    engine = make_nim(handler)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    out = await mixture_of_agents(engine, req, [["m1"]], ["ms"])
    assert out == "pendek"


async def test_moa_semua_layer1_gagal(make_nim) -> None:
    """Seluruh model layer-1 500 -> AllModelsFailed."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="server error")

    engine = make_nim(handler)
    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "tugas"}])
    with pytest.raises(AllModelsFailed):
        await mixture_of_agents(engine, req, [["m1"], ["m2"]], ["ms"])


# ---------------------------------------------------------------- fixtures


@pytest.fixture()
def fast_gap_like(settings: Settings) -> Settings:
    """Gap jitter nol (kecepatan) — salinan pola fast_gap test lain."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings
