"""tests/chaos/test_e_api_02_stream_hang.py — chaos E-API-02: silent hang SSE.

Skenario (EDGE_CASES §2.2): stream SSE berhenti di tengah — TANPA
``finish_reason`` dan TANPA ``[DONE]`` (watchdog partial-save).

Yang dikunci regresi:
  (a) chain 1 model: engine mengembalikan ChatResult.partial ATAU
      ``AllModelsFailed`` dengan ``last_partial`` terselamatkan; retry kedua
      memakai ``max_tokens`` dikurangi 50% (protokol E-API-02 langkah-2);
  (b) model-1 selalu hang, model-2 sehat -> sukses penuh via model-2
      (fallback chain); percobaan hang tercatat di ``llm_calls``
      (error_code 'timeout'); pola hang dicatat ke breaker -> baris
      ``model_health.breaker`` != 'closed' -> chat berikut melewati model-1;
  (c) partial-save OTOMATIS dicatat engine ke breaker (W5-d, menutup
      deviasi README #10): 2 panggilan chat x 2 percobaan partial = 4 record
      otomatis >= fail_threshold 3 -> breaker OPEN tanpa record manual;
      tiap percobaan partial menulis event ``partial_stream_breaker`` (warn);
  (d) stream normal (finish_reason + [DONE]) -> breaker TIDAK tersentuh:
      state tetap 'closed', err_rate_15m 0.0, tanpa event partial.

Sejak W5-d engine mencatat partial-stream ke breaker secara otomatis; test
(b) tetap men-drive ``engine.breaker.record`` manual sebagai regresi persist
``model_health`` + efek skip model (jalur legacy tetap didukung).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.nimmesh import AllModelsFailed, ChatRequest
from core.state.db import Database
from core.state.events_repo import EventsRepo
from tests.conftest import build_sse

_HANG_MODEL = "model-hang"
_OK_MODEL = "model-ok"
_SSE_HEADERS = {"content-type": "text/event-stream"}


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan jitter gap antar-panggilan supaya test berjalan instan."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def sse_tanpa_akhir(content: str) -> str:
    """SSE terpotong: build_sse tanpa finish_reason, lalu baris usage + [DONE]
    dibuang manual — stream berhenti di tengah tanpa tanda selesai."""
    events = build_sse(content, finish_reason=None).split("data: ")
    return "data: ".join(events[:-2])


def hang_handler(
    content: str,
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler yang SELALU membalas SSE tanpa akhir (hang-parsial)."""
    state: dict[str, Any] = {"calls": 0, "bodies": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        state["bodies"].append(json.loads(request.content))
        return httpx.Response(200, text=sse_tanpa_akhir(content), headers=_SSE_HEADERS)

    return handler, state


def model_route_handler(
    content: str,
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler per model: model-hang -> SSE tanpa akhir; model-ok -> SSE utuh."""
    state: dict[str, Any] = {"hang_calls": 0, "ok_calls": 0, "bodies": []}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        state["bodies"].append(body)
        if body["model"] == _HANG_MODEL:
            state["hang_calls"] += 1
            return httpx.Response(
                200, text=sse_tanpa_akhir("potongan hang"), headers=_SSE_HEADERS
            )
        state["ok_calls"] += 1
        return httpx.Response(200, text=build_sse(content), headers=_SSE_HEADERS)

    return handler, state


async def test_hang_chain_tunggal_partial_terselamatkan(
    make_nim, fast_gap, db: Database
) -> None:
    """(a) Chain 1 model: partial dikembalikan ATAU AllModelsFailed bawa partial."""
    handler, state = hang_handler("potongan panjang")
    engine = make_nim(handler)
    req = ChatRequest(model=_HANG_MODEL, messages=[{"role": "user", "content": "halo"}])

    partial: Any = None
    try:
        result = await engine.chat(req, chain=[_HANG_MODEL])
        assert result.partial is True  # opsi-1: partial dikembalikan apa adanya
        partial = result
    except AllModelsFailed as exc:
        assert exc.models == [_HANG_MODEL]
        assert exc.last_partial is not None  # opsi-2: partial-save ikut keluar
        assert exc.last_partial.partial is True
        partial = exc.last_partial

    assert partial.content == "potongan panjang"
    assert partial.finish_reason is None
    # 2 percobaan (1 partial + 1 retry), lalu chain habis.
    assert state["calls"] == 2
    rows = db.query_all("SELECT * FROM llm_calls WHERE model=? ORDER BY id", (_HANG_MODEL,))
    assert len(rows) == 2
    assert {r["error_code"] for r in rows} == {"timeout"}
    assert [r["attempt"] for r in rows] == [1, 2]
    # Retry kedua memakai max_tokens -50% (floor 256) — protokol E-API-02.
    assert [b["max_tokens"] for b in state["bodies"]] == [4096, 2048]
    # Rotasi key ikut terjadi: percobaan kedua tidak memakai key yang sama.
    assert rows[0]["key_idx"] != rows[1]["key_idx"]


async def test_hang_fallback_model2_dan_breaker_model_health(
    make_nim, fast_gap, db: Database, settings: Settings
) -> None:
    """(b) Hang di model-1 -> sukses via model-2; pola hang -> breaker open."""
    handler, state = model_route_handler("utuh")
    engine = make_nim(handler)
    req = ChatRequest(model=_HANG_MODEL, messages=[{"role": "user", "content": "halo"}])

    result = await engine.chat(req, chain=[_HANG_MODEL, _OK_MODEL])

    # Partial terselamatkan menjadi sukses penuh lewat model-2.
    assert result.model == _OK_MODEL
    assert result.partial is False
    assert result.finish_reason == "stop"
    assert result.content == "utuh"
    assert state["hang_calls"] == 2  # 1 partial + 1 retry -> fallback model
    # Percobaan hang tercatat di llm_calls; model-2 sekali sukses.
    hang_rows = db.query_all("SELECT * FROM llm_calls WHERE model=?", (_HANG_MODEL,))
    assert len(hang_rows) == 2
    assert {r["error_code"] for r in hang_rows} == {"timeout"}
    ok_rows = db.query_all("SELECT * FROM llm_calls WHERE model=?", (_OK_MODEL,))
    assert len(ok_rows) == 1
    assert ok_rows[0]["error_code"] is None

    # Pembelajaran E-API-02: pola hang dicatat ke breaker (3x gagal -> OPEN)
    # dan dipersist ke tabel model_health.
    for _ in range(3):
        engine.breaker.record(_HANG_MODEL, None, ok=False)
    row = db.query_one("SELECT breaker FROM model_health WHERE model=?", (_HANG_MODEL,))
    assert row is not None
    assert row["breaker"] != "closed"
    assert row["breaker"] == "open"
    assert engine.breaker.state(_HANG_MODEL) == "open"

    # Breaker OPEN -> chat berikutnya melewati model hang tanpa percobaan baru.
    result2 = await engine.chat(req, chain=[_HANG_MODEL, _OK_MODEL])
    assert result2.model == _OK_MODEL
    assert state["hang_calls"] == 2  # tidak bertambah — model-1 di-skip
    assert len(db.query_all("SELECT * FROM llm_calls WHERE model=?", (_HANG_MODEL,))) == 2


async def test_partial_stream_auto_records_breaker(
    make_nim, fast_gap, db: Database, events: EventsRepo
) -> None:
    """(c) Partial-save otomatis → breaker.record dari ENGINE (bukan manual).

    Dua panggilan chat × (1 partial + 1 retry) = 4 percobaan partial →
    4 record otomatis ≥ fail_threshold 3 → breaker OPEN; setiap percobaan
    partial menulis event partial_stream_breaker (severity warn).
    """
    handler, state = hang_handler("potongan panjang")
    engine = make_nim(handler)
    req = ChatRequest(model=_HANG_MODEL, messages=[{"role": "user", "content": "halo"}])

    assert engine.breaker.state(_HANG_MODEL) == "closed"
    for _ in range(2):
        with pytest.raises(AllModelsFailed):
            await engine.chat(req, chain=[_HANG_MODEL])

    # 4 percobaan partial → 4 record OTOMATIS dari engine → OPEN (threshold 3).
    assert state["calls"] == 4
    assert engine.breaker.state(_HANG_MODEL) == "open"
    row = db.query_one("SELECT breaker FROM model_health WHERE model=?", (_HANG_MODEL,))
    assert row is not None
    assert row["breaker"] == "open"
    # Event per percobaan partial (severity warn, tanpa nilai key).
    partial_events = events.recent(kind="partial_stream_breaker")
    assert len(partial_events) == 4
    assert {e["severity"] for e in partial_events} == {"warn"}
    payloads = [json.loads(e["payload"]) for e in partial_events]
    assert {p["model"] for p in payloads} == {_HANG_MODEL}
    assert all(isinstance(p["key_idx"], int) for p in payloads)


async def test_normal_stream_leaves_breaker_untouched(
    make_nim, fast_gap, db: Database, events: EventsRepo
) -> None:
    """(d) Stream normal → TIDAK ada record breaker gagal / event partial."""

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=build_sse("utuh"), headers=_SSE_HEADERS)

    engine = make_nim(ok_handler)
    req = ChatRequest(model=_OK_MODEL, messages=[{"role": "user", "content": "halo"}])

    result = await engine.chat(req, chain=[_OK_MODEL])

    assert result.partial is False
    assert result.finish_reason == "stop"
    # Breaker tidak berubah: state closed, tanpa kegagalan tercatat.
    assert engine.breaker.state(_OK_MODEL) == "closed"
    assert engine.breaker.err_rate_15m(_OK_MODEL) == 0.0
    assert events.recent(kind="partial_stream_breaker") == []
    row = db.query_one("SELECT breaker FROM model_health WHERE model=?", (_OK_MODEL,))
    assert row is not None
    assert row["breaker"] == "closed"
