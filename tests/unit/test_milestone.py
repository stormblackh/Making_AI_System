"""Unit test core/orchestrator/milestone.py — roll-up konteks + MilestoneReviewer.

100% offline: NimEngine via fixture ``make_nim`` (httpx.MockTransport);
gap jitter dinol-kan agar test cepat.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.orchestrator.milestone import (
    BULLET_MAX_CHARS,
    MilestoneReviewer,
    cap_bullets,
    rollup_done_nodes,
    rollup_pending_titles,
)
from core.structured_output import StructuredOutput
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
    """Handler MockTransport berurutan; state memuat jumlah + payload panggilan."""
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


def done_nodes(count: int, summary_chars: int = 10) -> list[dict[str, Any]]:
    """Baris node selesai palsu: title + result_summary sepanjang `summary_chars`."""
    return [
        {
            "id": f"node_{i}",
            "title": f"node-{i}",
            "result_summary": "x" * summary_chars,
        }
        for i in range(count)
    ]


def fenced(payload: Any) -> str:
    """Bungkus payload JSON dalam fenced block ala jawaban model."""
    return f"```json\n{json.dumps(payload)}\n```"


# ------------------------------------------------------------- roll-up murni


def test_cap_bullets_appends_remaining_line() -> None:
    """Kelebihan bullet digabung satu baris '…+N lainnya'."""
    assert cap_bullets(["a", "b"], 3) == ["a", "b"]  # di bawah batas: utuh
    assert cap_bullets(["a", "b", "c"], 3) == ["a", "b", "c"]  # pas batas: utuh
    assert cap_bullets(["a", "b", "c", "d", "e"], 3) == [
        "a",
        "b",
        "c",
        "…+2 lainnya",
    ]
    assert cap_bullets([], 3) == []


def test_rollup_done_nodes_truncates_each_bullet() -> None:
    """Tiap bullet 'title — result_summary' dipotong BULLET_MAX_CHARS (200)."""
    nodes = done_nodes(2, summary_chars=500)
    bullets = rollup_done_nodes(nodes, max_bullets=10)
    assert len(bullets) == 2
    for bullet in bullets:
        assert len(bullet) == BULLET_MAX_CHARS
        assert bullet.startswith("node-")
    # Node tanpa result_summary tetap menghasilkan bullet tanpa crash.
    assert rollup_done_nodes([{"title": "t"}], 10) == ["t — "]


def test_rollup_pending_titles_keeps_titles_only() -> None:
    """Roll-up node tertunda memuat judul saja, ikut batas jumlah bullet."""
    titles = rollup_pending_titles(
        [{"title": f"p{i}"} for i in range(5)], max_bullets=2
    )
    assert titles == ["p0", "p1", "…+3 lainnya"]


# ------------------------------------------------------- MilestoneReviewer


async def test_review_parses_verdict_and_rolls_up_context(
    make_nim, fast_gap, db
) -> None:
    """Review: prompt memuat roll-up terpotong + node tertunda; verdict JSON
    terbaca menjadi MilestoneOutcome (proceed/blockers)."""
    verdict = fenced(
        {
            "summary": "3 dari 12 node selesai tanpa hambatan berarti.",
            "blockers": ["API eksternal lambat"],
            "proceed": False,
        }
    )
    handler, state = seq_handler([verdict])
    engine = make_nim(handler)
    reviewer = MilestoneReviewer(fast_gap, StructuredOutput(engine, fast_gap))

    done = done_nodes(12, summary_chars=500)
    pending = [{"title": "render-video"}, {"title": "uji-integrasi"}]
    outcome = await reviewer.review(
        "misi tower-defense",
        done,
        pending,
        context="sesi lanjutan setelah rehat",
    )

    # proceed/blockers/summary terbaca dari JSON jawaban.
    assert outcome.summary.startswith("3 dari 12 node")
    assert outcome.blockers == ["API eksternal lambat"]
    assert outcome.proceed is False

    # Prompt: 10 bullet pertama + baris '…+2 lainnya' (rollup_max_bullets=10),
    # tiap bullet dipotong tepat 200 char, judul node ke-11+ tidak ikut.
    content = str(state["requests"][0]["messages"][-1]["content"])
    max_bullets = fast_gap.memory.working_context.rollup_max_bullets
    assert max_bullets == 10
    kept = BULLET_MAX_CHARS - len("node-0 — ")  # bullet: 'title — summary'[:200]
    assert "x" * kept in content  # bullet terpotong tepat di 200 char
    assert "x" * (kept + 1) not in content
    assert "node-9" in content  # bullet terakhir yang lolos batas jumlah
    assert "node-10" not in content  # digulung ke '…+N lainnya'
    assert f"…+{len(done) - max_bullets} lainnya" in content
    # Node tertunda + ringkasan misi + konteks tambahan ikut dalam prompt.
    assert "render-video" in content
    assert "uji-integrasi" in content
    assert "misi tower-defense" in content
    assert "sesi lanjutan setelah rehat" in content

    # Chain yang dipakai = settings.models.summarizer (model primer).
    models = [str(r["model"]) for r in db.query_all("SELECT model FROM llm_calls")]
    assert models == [fast_gap.models.summarizer[0]]


async def test_review_minimal_input_still_works(make_nim, fast_gap) -> None:
    """Tanpa node selesai/terunda dan tanpa konteks: prompt tetap terbentuk,
    verdict default (proceed=True) terbaca."""
    handler, state = seq_handler([fenced({"summary": "belum ada progres."})])
    engine = make_nim(handler)
    reviewer = MilestoneReviewer(fast_gap, StructuredOutput(engine, fast_gap))

    outcome = await reviewer.review("misi baru", [], [])

    assert outcome.summary == "belum ada progres."
    assert outcome.blockers == []
    assert outcome.proceed is True
    assert state["calls"] == 1  # satu panggilan LLM ringkasan
