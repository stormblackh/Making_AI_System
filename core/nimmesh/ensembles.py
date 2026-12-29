"""ensembles — lapisan test-time-compute w6 (lihat ``ensembles`` di swarm_config).

Teknik untuk menaikkan kualitas agregat swarm model gratis mendekati model
frontier tunggal (gap analysis w6: GPT-6.3 Astra, Vals Index 71.74%):

- ``best_of_n``           : n draf paralel -> hakim terstruktur memilih terbaik
  (best-of-N klasik; dipakai coder pada misi sulit).
- ``self_consistency``   : n jawaban terstruktur -> mayoritas kanonik
  (Self-Consistency, Wang et al. 2022 — mayoritas jawaban setara > satu
  jawaban greedy pada tugas penalaran).
- ``mixture_of_agents``  : layer-1 beberapa model menjawab independen ->
  layer-2 synthesizer menggabungkan jawaban terbaik (MoA, Wang et al. 2024:
  kenaikan signifikan AlpacaEval/MMLU hanya dengan model terbuka).
- ``complexity``         : klasifikasi kompleksitas misi oleh model router
  (decision-8b) -> kebijakan n_samples/debate/moa dari ``ensembles.policy``.

Prinsip gagal-aman: SEMUA jalur ensemble menurun ke panggilan tunggal bila
konfigurasi off / model gagal / hasil kosong — perilaku pra-w6 tetap sah
(lihat ``got_cross_model`` di got_decompose untuk pola pemakaiannya).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from typing import Any, TypeVar

from pydantic import BaseModel

from core.config_loader import Settings
from core.nimmesh import AllModelsFailed, ChatRequest, NimEngine
from core.structured_output import StructuredOutput, StructuredOutputError

logger = logging.getLogger("mais.ensembles")

T = TypeVar("T", bound=BaseModel)

# Batas teknis pemotongan konteks jawaban layer-1 untuk prompt synthesizer MoA.
MOA_ANSWER_MAX_CHARS = 6000


class JudgeDecision(BaseModel):
    """Skema keputusan hakim ensemble: pilih indeks jawaban terbaik."""

    best_index: int
    reasons: str = ""


class ComplexityVerdict(BaseModel):
    """Skema klasifikasi kompleksitas misi (complexity routing w6)."""

    complexity: str  # easy | medium | hard | critical
    reason: str = ""


def canonical(value: BaseModel) -> str:
    """Hash kanonik nilai terstruktur untuk voting mayoritas (urutan kunci stabil)."""
    return hashlib.sha256(
        json.dumps(
            value.model_dump(mode="json"), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
    ).hexdigest()


def policy_for(settings: Settings, complexity: str) -> dict[str, Any]:
    """Kebijakan ensemble untuk satu tingkat kompleksitas (default konservatif)."""
    entry = settings.ensembles.policy.get(complexity)
    if entry is None:
        return {"n_samples": 1, "debate": False, "moa": False}
    return {
        "n_samples": max(1, entry.n_samples),
        "debate": entry.debate,
        "moa": entry.moa,
    }


async def classify_complexity(
    structured: StructuredOutput, brief: str
) -> ComplexityVerdict:
    """Klasifikasi kompleksitas misi via chain router (decision-8b).

    Gagal total -> "medium" (kebijakan menengah: debate on, tanpa MoA) —
    routing TIDAK PERNAH menggugurkan misi.
    """
    fallback = ComplexityVerdict(
        complexity="medium", reason="klasifikasi gagal -> default menengah"
    )
    if not brief.strip():
        return fallback
    messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "Nilai kompleksitas tugas berikut untuk sistem multi-agen. Balas "
                "hanya JSON {complexity, reason}. complexity salah satu dari: "
                "easy (tugas satu-langkah/trivial), medium (beberapa langkah, "
                "alat standar), hard (multi-disiplin, aset media + kode + riset, "
                "dependensi banyak), critical (sistem besar / integrasi penuh / "
                "risiko tinggi).\n\nTUGAS:\n" + brief[:2000]
            ),
        }
    ]
    try:
        result = await structured.generate(
            ComplexityVerdict,
            messages,
            chain=structured.settings.models.router,
            lane="control",
            max_tokens=256,
            temperature=0.0,
        )
    except StructuredOutputError as exc:
        logger.warning("complexity classify gagal (%s) -> medium", exc.errors[-1:])
        return fallback
    value = result.value
    if value.complexity not in ("easy", "medium", "hard", "critical"):
        return fallback
    return value


async def best_of_n(
    engine: NimEngine,
    req: ChatRequest,
    chains: list[list[str]],
    *,
    judge_prompt: str | None = None,
    structured: StructuredOutput | None = None,
) -> str:
    """Best-of-N lintas chain: n draf paralel -> hakim memilih terbaik.

    - chains kosong / semua gagal -> panggilan tunggal chain req.model;
    - tanpa judge (structured None) -> draf terpanjang yang TIDAK partial
      (heuristik: konten lengkap > terpotong);
    - dengan judge -> StructuredOutput JudgeDecision atas ringkasan draf.
    Return: konten draf terpilih (string).
    """
    if not chains:
        raise AllModelsFailed(models=[req.model])
    requests = [
        engine.chat(
            ChatRequest(
                model=chains[i % len(chains)][0],
                messages=req.messages,
                lane=req.lane,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                task_id=req.task_id,
                mission_id=req.mission_id,
            ),
            chains[i % len(chains)],
        )
        for i in range(len(chains))
    ]
    results = await asyncio.gather(*requests, return_exceptions=True)
    drafts: list[str] = []
    for outcome in results:
        if isinstance(outcome, BaseException):
            logger.warning("best_of_n: satu draf gagal: %s", outcome)
            continue
        if outcome.partial:
            continue  # draf terpotong tidak layak jadi kandidat
        drafts.append(outcome.content)
    if not drafts:
        # semua draf partial/gagal -> pakai hasil apa adanya (partial-save terakhir)
        partials = [r for r in results if not isinstance(r, BaseException)]
        if partials:
            return partials[0].content
        raise AllModelsFailed(models=[c[0] for c in chains])
    if len(drafts) == 1 or structured is None or judge_prompt is None:
        return max(drafts, key=len) if len(drafts) > 1 else drafts[0]
    digest = "\n\n".join(
        f"[DRAF {i}] {draft[:MOA_ANSWER_MAX_CHARS]}" for i, draft in enumerate(drafts)
    )
    try:
        result = await structured.generate(
            JudgeDecision,
            [
                {
                    "role": "user",
                    "content": (
                        f"{judge_prompt}\n\nPilih DRAF terbaik (best_index) dan "
                        "jelaskan singkat alasannya (reasons).\n\n" + digest
                    ),
                }
            ],
            chain=structured.settings.models.critic_code,
            lane="critic",
            max_tokens=512,
            temperature=0.0,
        )
        idx = result.value.best_index
        if 0 <= idx < len(drafts):
            return drafts[idx]
    except StructuredOutputError as exc:
        logger.warning("best_of_n judge gagal (%s) -> heuristik panjang", exc.errors[-1:])
    return max(drafts, key=len)


async def self_consistency(
    structured: StructuredOutput,
    schema: type[T],
    messages: list[dict[str, Any]],
    *,
    chain: list[str],
    n: int,
    lane: str = "control",
    max_tokens: int = 4096,
) -> tuple[T, int, int]:
    """Self-Consistency Voting atas output terstruktur.

    n sampel paralel (temperatur tersebar) -> mayoritas hash kanonik.
    Return (nilai_mayoritas, suara_mayoritas, jumlah_sampel_valid).
    n <= 1 atau tanpa mayoritas -> sampel pertama yang valid.
    """
    if n <= 1:
        result = await structured.generate(
            schema, messages, chain=chain, lane=lane, max_tokens=max_tokens
        )
        return result.value, 1, 1

    async def one_sample() -> T:
        result = await structured.generate(
            schema, messages, chain=chain, lane=lane, max_tokens=max_tokens
        )
        return result.value

    samples = await asyncio.gather(
        *[one_sample() for _ in range(n)], return_exceptions=True
    )
    valid: list[T] = [s for s in samples if not isinstance(s, BaseException)]
    for s in samples:
        if isinstance(s, BaseException):
            logger.warning("self_consistency: satu sampel gagal: %s", s)
    if not valid:
        first = samples[0]
        assert isinstance(first, BaseException)  # semua gagal -> raise asli
        raise first
    votes = Counter(canonical(v) for v in valid)
    top_hash, top_count = votes.most_common(1)[0]
    if top_count == 1:  # tanpa mayoritas -> sampel pertama (deterministik)
        return valid[0], 1, len(valid)
    for value in valid:
        if canonical(value) == top_hash:
            return value, top_count, len(valid)
    return valid[0], 1, len(valid)  # unreachable — pelindung tiping


async def mixture_of_agents(
    engine: NimEngine,
    req: ChatRequest,
    layer1_chains: list[list[str]],
    synth_chain: list[str],
) -> str:
    """Mixture-of-Agents: layer-1 model beda jawab -> layer-2 synthesizer.

    Layer-1 berjalan paralel (satu jawaban per chain, konfigurasi temperature
    milik req). Synthesizer (chain ``settings.models.summarizer``) menerima
    semua jawaban + instruksi menggabungkan yang terbaik. Gagal synthesizer ->
    jawaban layer-1 terpanjang (falloff aman, bukan kegagalan misi).
    """
    if not layer1_chains:
        raise AllModelsFailed(models=[req.model])
    tasks = [
        engine.chat(
            ChatRequest(
                model=chain[0],
                messages=req.messages,
                lane=req.lane,
                max_tokens=req.max_tokens,
                temperature=req.temperature,
                task_id=req.task_id,
                mission_id=req.mission_id,
            ),
            chain,
        )
        for chain in layer1_chains
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    answers: list[str] = []
    for outcome in results:
        if isinstance(outcome, BaseException):
            logger.warning("mixture_of_agents: satu model layer-1 gagal: %s", outcome)
            continue
        if outcome.content.strip():
            answers.append(outcome.content)
    if not answers:
        raise AllModelsFailed(models=[c[0] for c in layer1_chains])
    if len(answers) == 1:
        return answers[0]
    digest = "\n\n".join(
        f"[JAWABAN {i}] {a[:MOA_ANSWER_MAX_CHARS]}" for i, a in enumerate(answers)
    )
    synth_messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "Kamu synthesizer Mixture-of-Agents. Beberapa model independen "
                "menjawab tugas yang sama. Gabungkan menjadi SATU jawaban final "
                "terbaik: ambil yang benar dari tiap jawaban, buang yang salah/"
                "kosong/terpotong, selesaikan konflik dengan penalaran. Jangan "
                "menyebut nama draf — keluarkan jawaban final saja.\n\n"
                f"TUGAS ASLI:\n{_brief(req.messages)}\n\n{digest}"
            ),
        }
    ]
    try:
        synth = await engine.chat(
            ChatRequest(
                model=synth_chain[0],
                messages=synth_messages,
                lane="critic",
                max_tokens=req.max_tokens,
                temperature=0.2,
                task_id=req.task_id,
                mission_id=req.mission_id,
            ),
            synth_chain,
        )
        if synth.content.strip():
            return synth.content
    except AllModelsFailed as exc:
        logger.warning(
            "mixture_of_agents: synthesizer gagal (%s) -> jawaban layer-1 terpanjang",
            exc.models,
        )
    return max(answers, key=len)


def _brief(messages: list[dict[str, Any]]) -> str:
    """Ringkasan prompt asli untuk synthesizer (peran user, dipotong)."""
    for message in reversed(messages):
        if str(message.get("role")) == "user":
            return str(message.get("content", ""))[:MOA_ANSWER_MAX_CHARS]
    return ""


async def mixture_of_agents_structured(
    structured: StructuredOutput,
    schema: type[T],
    messages: list[dict[str, Any]],
    layer1_chains: list[list[str]],
    merge_chain: list[str],
    *,
    lane: str = "worker_chat",
    max_tokens: int = 4096,
    temperature: float = 0.2,
) -> tuple[T, Any]:
    """MoA untuk output TERSTRUKTUR: layer-1 N model -> layer-2 merge skema sama.

    Layer-1 menghasilkan N nilai skema secara paralel (chain berbeda);
    synthesizer (merge_chain) menerima seluruh draf JSON dan harus membalas
    SATU nilai skema gabungan terbaik. Merge gagal parse -> draf layer-1
    pertama yang valid (falloff aman). Semua layer-1 gagal -> raise error
    percobaan pertama (perilaku pra-w6: StructuredOutputError).

    Return (nilai_final, structured_result_final) — caller mengambil metrik
    (prompt_tokens/latency) dari hasil final.
    """
    if not layer1_chains:
        raise ValueError("mixture_of_agents_structured: layer1_chains kosong")
    results = await asyncio.gather(
        *[
            structured.generate(
                schema,
                messages,
                chain=chain,
                lane=lane,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            for chain in layer1_chains
        ],
        return_exceptions=True,
    )
    drafts: list[Any] = []
    first_error: BaseException | None = None
    for outcome in results:
        if isinstance(outcome, BaseException):
            first_error = first_error if first_error is not None else outcome
            logger.warning(
                "mixture_of_agents_structured: satu layer-1 gagal: %s", outcome
            )
            continue
        drafts.append(outcome)
    if not drafts:
        if first_error is not None:
            raise first_error
        raise ValueError("mixture_of_agents_structured: tanpa draf valid")
    if len(drafts) == 1:
        return drafts[0].value, drafts[0]
    digest = "\n\n".join(
        f"[DRAF {i}] "
        + json.dumps(
            draft.value.model_dump(mode="json"), ensure_ascii=False, indent=1
        )[:4000]
        for i, draft in enumerate(drafts)
    )
    merge_messages: list[dict[str, Any]] = [
        {
            "role": "user",
            "content": (
                "Kamu synthesizer Mixture-of-Agents untuk output terstruktur. "
                "Beberapa model independen menjawab tugas yang sama dengan SKEMA "
                "yang sama. Gabungkan menjadi SATU hasil final terbaik dengan "
                "skema itu: ambil yang benar dari tiap draf, selesaikan konflik "
                "dengan penalaran, buang yang salah/kosong. Jangan menyebut nama "
                "draf.\n\nTUGAS ASLI:\n"
                + _brief(messages)
                + "\n\nDRAF LAYER-1:\n"
                + digest
            ),
        }
    ]
    try:
        merged = await structured.generate(
            schema,
            merge_messages,
            chain=merge_chain,
            lane=lane,
            max_tokens=max_tokens,
            temperature=0.2,
        )
        return merged.value, merged
    except StructuredOutputError as exc:
        logger.warning(
            "mixture_of_agents_structured: merge gagal (%s) -> draf pertama",
            exc.errors[-1:],
        )
        return drafts[0].value, drafts[0]


__all__ = [
    "ComplexityVerdict",
    "JudgeDecision",
    "best_of_n",
    "canonical",
    "classify_complexity",
    "mixture_of_agents",
    "mixture_of_agents_structured",
    "policy_for",
    "self_consistency",
]
