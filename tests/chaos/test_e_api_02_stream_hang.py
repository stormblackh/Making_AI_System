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
      ``model_health.breaker`` != 'closed' -> chat berikut melewati model-1.

Catatan implementasi: engine saat ini TIDAK mengirim kegagalan partial ke
breaker (hanya 5xx/jaringan). Sesuai pembelajaran E-API-02 ("model dengan
pola hang dicatat di model_health"), test men-drive ``engine.breaker.record``
langsung — sebagaimana layer worker/watchdog produksi melakukannya — lalu
memverifikasi persistensi + efek fungsionalnya (model dilewati).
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
