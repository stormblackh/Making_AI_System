"""tests/unit/test_structured_output.py — test core.structured_output (E-API-03).

100% offline: NimEngine lewat fixture ``make_nim`` (httpx.MockTransport);
handler berurutan memakai closure ber-state. Tidak ada panggilan API sungguhan.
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
    Lane,
    MissionSpec,
    NodeType,
    Runner,
)
from core.nimmesh import ChatResult
from core.state.dag_repo import DagRepo
from core.state.queue_repo import QueueRepo
from core.structured_output import (
    StructuredOutput,
    StructuredOutputError,
    extract_json_block,
    repair_json,
)
from tests.conftest import build_sse


class Plan(BaseModel):
    """Model test lokal: field wajib + list (skema kecil)."""

    title: str
    steps: list[str]


USER_MSG: list[dict[str, str]] = [{"role": "user", "content": "Susun rencana rilis."}]
CHAIN = ["model-primer", "model-fallback"]


# ------------------------------------------------------------------ fixture


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan gap jitter antar-panggilan agar test cepat (settings yang sama
    dipakai engine, jadi mutasi ini berlaku untuk seluruh panggilan)."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def seq_handler(
    responses: list[str],
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler MockTransport berurutan: panggilan ke-n membalas responses[n-1]
    (elemen terakhir diulang). state['calls'] = jumlah panggilan,
    state['requests'] = daftar payload request (untuk verifikasi percakapan)."""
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


def _make_task_id(db: Any) -> str:
    """Task id ASLI dari task_queue — FK llm_calls.task_id wajib terpenuhi."""
    dag = DagRepo(db)
    queue = QueueRepo(db)
    spec = MissionSpec(
        mission_id="mission_tes",
        goal_verbatim="susun rencana rilis",
        deliverables=[
            Deliverable(kind=DeliverableKind.CODE, acceptance=["kode lolos uji"])
        ],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=64),
    )
    mission_id = dag.create_mission("susun rencana rilis", spec, spec.budget.tokens, "sess_tes")
    node_id = dag.create_node(
        mission_id, NodeType.CODE, "menyusun rencana", ["plan valid"], EstCost()
    )
    return queue.enqueue(node_id, Lane.WORKER_CHAT, 1.0, Runner.NETWORK)


# ------------------------------------------------------- alur generate (a-h)


async def test_fenced_json_success_first_attempt(make_nim, fast_gap) -> None:
    """Test 1: JSON valid dalam fenced block -> sukses percobaan-1."""
    payload = {"title": "Rencana rilis", "steps": ["analisis", "implementasi", "uji"]}
    handler, state = seq_handler([f"```json\n{json.dumps(payload)}\n```"])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)

    result = await structured.generate(Plan, USER_MSG, chain=CHAIN)

    assert state["calls"] == 1
    assert result.attempts == 1
    assert isinstance(result.value, Plan)
    assert result.value.title == "Rencana rilis"
    assert result.value.steps == ["analisis", "implementasi", "uji"]
    assert isinstance(result.chat_result, ChatResult)
    assert result.chat_result.model == "model-primer"
    assert json.dumps(payload) in result.raw
    # (a) instruksi sistem: skema compact + perintah satu blok JSON.
    first_msgs = state["requests"][0]["messages"]
    assert first_msgs[0]["role"] == "system"
    assert "BALAS HANYA SATU BLOK JSON VALID" in first_msgs[0]["content"]
    assert (
        json.dumps(Plan.model_json_schema(), separators=(",", ":"))
        in first_msgs[0]["content"]
    )
    assert first_msgs[1] == USER_MSG[0]


async def test_naked_json_without_fence(make_nim, fast_gap) -> None:
    """Test 2: JSON telanjang tanpa fence -> sukses percobaan-1."""
    naked = json.dumps({"title": "Rencana telanjang", "steps": ["langkah satu"]})
    handler, state = seq_handler([f"Berikut rencananya: {naked} — cukup satu blok."])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)

    result = await structured.generate(Plan, USER_MSG, chain=CHAIN)

    assert state["calls"] == 1
    assert result.attempts == 1
    assert result.value == Plan(title="Rencana telanjang", steps=["langkah satu"])
    assert result.raw.endswith("cukup satu blok.")


async def test_truncated_json_repaired_locally_no_second_call(
    make_nim, fast_gap, db
) -> None:
    """Test 3: JSON terpotong di tengah string -> repair lokal, TANPA API kedua."""
    full = json.dumps(
        {"title": "Rencana rilis v2", "steps": ["analisis", "implementasi", "uji"]}
    )
    cut_at = full.index('"implementasi"') + len('"implem')
    truncated = full[:cut_at]
    assert truncated.endswith('"implem')  # guard: benar terpotong di tengah string
    handler, state = seq_handler([truncated])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)

    result = await structured.generate(Plan, USER_MSG, chain=CHAIN)

    assert state["calls"] == 1  # repair lokal murni — tidak ada panggilan API kedua
    assert result.attempts == 1
    assert isinstance(result.value, Plan)
    assert result.value.title == "Rencana rilis v2"
    assert result.value.steps == ["analisis", "implem"]
    assert db.query_all("SELECT * FROM retries") == []  # tidak ada percobaan gagal


async def test_wrong_schema_repair_pass_then_success(make_nim, fast_gap, db) -> None:
    """Test 4: skema salah (field hilang) -> repair-pass, panggilan-2 benar."""
    bad = json.dumps({"judul": "field sama sekali salah"})
    good = json.dumps({"title": "Rencana benar", "steps": ["a", "b"]})
    handler, state = seq_handler([bad, good])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)
    task_id = _make_task_id(db)

    result = await structured.generate(Plan, USER_MSG, chain=CHAIN, task_id=task_id)

    assert state["calls"] == 2
    assert result.attempts == 2
    assert result.value == Plan(title="Rencana benar", steps=["a", "b"])
    assert result.raw == good
    # (g) baris retries tertulis untuk percobaan-1 yang gagal.
    rows = db.query_all("SELECT * FROM retries ORDER BY attempt")
    assert len(rows) == 1
    row = rows[0]
    assert row["task_id"] == task_id
    assert row["attempt"] == 1
    assert row["reason"] == "E-API-03"
    assert row["action"] == "repair_pass"
    assert row["id"].startswith("retry_")
    assert row["created_at"].endswith("Z")
    assert row["detail"] and len(row["detail"]) <= 500
    # (f) percakapan diperpanjang: assistant-salah + user-koreksi.
    second_msgs = state["requests"][1]["messages"]
    assert second_msgs[-2] == {"role": "assistant", "content": bad}
    assert second_msgs[-1]["role"] == "user"
    assert "JSON-mu tidak valid" in second_msgs[-1]["content"]
    assert "Balas ULANG hanya JSON valid untuk skema yang sama." in second_msgs[-1]["content"]
    assert second_msgs[0]["role"] == "system"  # skema tetap di depan percakapan


async def test_always_invalid_raises_after_all_attempts(make_nim, fast_gap, db) -> None:
    """Test 5: selalu salah -> StructuredOutputError; calls == 1+repair; rows == repair."""
    always_bad = "Maaf, saya tidak bisa menghasilkan JSON saat ini."
    handler, state = seq_handler([always_bad])
    engine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)
    repair_attempts = fast_gap.nim.limits.structured_repair_attempts

    with pytest.raises(StructuredOutputError) as excinfo:
        await structured.generate(Plan, USER_MSG, chain=CHAIN)

    err = excinfo.value
    assert state["calls"] == repair_attempts + 1
    assert err.attempts == repair_attempts + 1
    assert err.last_raw == always_bad
    assert len(err.errors) == repair_attempts + 1  # satu ringkasan per percobaan
    rows = db.query_all("SELECT * FROM retries ORDER BY attempt")
    assert len(rows) == repair_attempts
    assert [r["attempt"] for r in rows] == list(range(1, repair_attempts + 1))
    assert {r["reason"] for r in rows} == {"E-API-03"}
    assert {r["action"] for r in rows} == {"repair_pass"}
    assert {r["task_id"] for r in rows} == {""}  # task_id None -> ""


# ------------------------------------------------- helper murni: extract/repair


def test_extract_json_block_fenced() -> None:
    assert extract_json_block('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert extract_json_block("prolog ```json\n{\"a\": 1}\n``` epilog") == '{"a": 1}'


def test_extract_json_block_first_fenced_block_wins() -> None:
    text = '```json\n{"a": 1}\n```\ntengah\n```json\n{"b": 2}\n```'
    assert extract_json_block(text) == '{"a": 1}'


def test_extract_json_block_fenced_unclosed_returns_tail() -> None:
    assert extract_json_block('```json\n{"a": "x') == '{"a": "x'


def test_extract_json_block_naked_with_prose() -> None:
    assert extract_json_block('hasil: {"a": 1} selesai.') == '{"a": 1}'


def test_extract_json_block_nested_braces() -> None:
    text = 'x {"a": {"b": [1, 2]}, "c": 3} y'
    assert extract_json_block(text) == '{"a": {"b": [1, 2]}, "c": 3}'


def test_extract_json_block_quotes_and_braces_inside_string() -> None:
    expected = '{"msg": "dia bilang \\"halo {dunia}\\"", "n": 1}'
    text = f"jawab: {expected} — selesai"
    assert extract_json_block(text) == expected


def test_extract_json_block_dangling_comma_still_balanced() -> None:
    # koma menggantung tapi brace seimbang: kandidat utuh; koma urus repair_json.
    assert extract_json_block('{"a": 1,}') == '{"a": 1,}'


def test_extract_json_block_truncated_returns_candidate() -> None:
    assert extract_json_block('p {"a": "x') == '{"a": "x'


def test_extract_json_block_no_json_returns_none() -> None:
    assert extract_json_block("tidak ada struktur json di sini") is None
    assert extract_json_block("") is None


def test_repair_json_dangling_commas() -> None:
    assert json.loads(repair_json('{"a": 1,}')) == {"a": 1}
    assert json.loads(repair_json('{"a": [1, 2,], "b": {"c": 3,}}')) == {
        "a": [1, 2],
        "b": {"c": 3},
    }


def test_repair_json_trailing_comma_at_cut() -> None:
    assert json.loads(repair_json('{"a": [1, ')) == {"a": [1]}


def test_repair_json_unterminated_string() -> None:
    assert json.loads(repair_json('{"a": "x')) == {"a": "x"}


def test_repair_json_truncated_nested_value() -> None:
    out = repair_json('{"title": "t", "steps": ["a", "b')
    assert json.loads(out) == {"title": "t", "steps": ["a", "b"]}


def test_repair_json_truncated_escape_sequence() -> None:
    assert json.loads(repair_json('{"a": "x\\')) == {"a": "x"}


def test_repair_json_quote_inside_string_preserved() -> None:
    out = repair_json('{"msg": "kata \\"dalam\\""')
    assert json.loads(out) == {"msg": 'kata "dalam"'}


def test_repair_json_valid_json_unchanged() -> None:
    raw = '{"a": 1, "b": [true, null, 1.5]}'
    assert repair_json(raw) == raw
