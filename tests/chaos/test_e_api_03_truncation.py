"""tests/chaos/test_e_api_03_truncation.py — chaos E-API-03: JSON terpotong.

Skenario (EDGE_CASES §2.3): jawaban model terpotong / rusak format.

Yang dikunci regresi:
  (1) JSON terpotong TENGAH STRING -> repair lokal murni-python menuntaskan
      TANPA panggilan model kedua (counter handler == 1) dan value valid;
  (2) JSON rusak tak terselamatkan secara lokal -> repair-pass (panggilan-2
      valid) -> attempts == 2 + baris ``retries`` reason "E-API-03"
      (action repair_pass) tercatat.

100% offline via httpx.MockTransport (handler SSE berurutan ber-state).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from core.config_loader import Settings
from core.nimmesh import NimEngine
from core.state.db import Database
from core.structured_output import StructuredOutput, repair_json
from tests.conftest import build_sse

USER_MSG: list[dict[str, str]] = [{"role": "user", "content": "Berikan satu judul."}]
CHAIN = ["model-primer", "model-fallback"]


class TitleDoc(BaseModel):
    """Skema kecil: satu field wajib — cocok untuk kasus terpotong mid-string."""

    title: str


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan jitter gap antar-panggilan supaya test berjalan instan."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def sse_seq_handler(
    responses: list[str],
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler berurutan: panggilan ke-n membalas SSE responses[n-1]
    (elemen terakhir diulang); state['calls'] = jumlah panggilan model."""
    state: dict[str, Any] = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        content = responses[min(state["calls"], len(responses)) - 1]
        return httpx.Response(
            200, text=build_sse(content), headers={"content-type": "text/event-stream"}
        )

    return handler, state


async def test_json_terpotong_mid_string_repair_lokal_tanpa_panggilan_kedua(
    make_nim, fast_gap, db: Database
) -> None:
    """(1) `{"title": "fizz` (tanpa kutip/brace penutup) -> repair lokal, 1 call."""
    handler, state = sse_seq_handler(['{"title": "fizz'])
    engine: NimEngine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)

    result = await structured.generate(TitleDoc, USER_MSG, chain=CHAIN)

    # Repair lokal menuntaskan: TIDAK ada panggilan model kedua.
    assert state["calls"] == 1
    assert result.attempts == 1
    assert isinstance(result.value, TitleDoc)
    assert result.value.title == "fizz"
    # Kandidat mentah memang terpotong di tengah string (guard skenario).
    assert result.raw == '{"title": "fizz'
    # Tidak ada percobaan gagal yang tercatat.
    assert db.query_all("SELECT * FROM retries") == []


async def test_json_rusak_tak_terselamatkan_repair_pass_panggilan_kedua(
    make_nim, fast_gap, db: Database
) -> None:
    """(2) Percobaan-1 tak terselamatkan lokal -> repair-pass -> panggilan-2 valid."""
    # Guard: `{"title": ` bahkan setelah repair lokal tetap invalid — JSON ini
    # memang mustahil diperbaiki tanpa memanggil model lagi (nilai hilang).
    with pytest.raises(json.JSONDecodeError):
        json.loads(repair_json('{"title": '))

    handler, state = sse_seq_handler(['{"title": ', '{"title": "fixed"}'])
    engine: NimEngine = make_nim(handler)
    structured = StructuredOutput(engine, fast_gap)

    result = await structured.generate(TitleDoc, USER_MSG, chain=CHAIN)

    assert state["calls"] == 2  # percobaan-1 gagal -> panggilan-2 sukses
    assert result.attempts == 2
    assert isinstance(result.value, TitleDoc)
    assert result.value.title == "fixed"
    assert result.raw == '{"title": "fixed"}'
    # Baris retries percobaan-1: reason kode edge-case E-API-03 + action repair_pass.
    rows = db.query_all("SELECT * FROM retries")
    assert len(rows) == 1
    assert rows[0]["attempt"] == 1
    assert rows[0]["reason"] == "E-API-03"
    assert rows[0]["action"] == "repair_pass"
    assert rows[0]["detail"]
