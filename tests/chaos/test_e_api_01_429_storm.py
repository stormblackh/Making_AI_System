"""tests/chaos/test_e_api_01_429_storm.py — chaos E-API-01: rate-limit storm 5 key.

Skenario (EDGE_CASES §2.1): server membalas 429 beruntun di semua key.
Yang dikunci regresi:
  (a) fallback chain + rotasi key LRU tetap membawa chat ke sukses;
  (b) AIMD limiter menurunkan capacity key pertama (multiplicative decrease);
  (c) key_pool_state mencatat key berstatus cooldown/suspect;
  (d) >= 3 key throttled -> event ``rate_storm`` (termasuk setelah
      ``engine.pool.mark_429`` eksplisit pada 3 key berbeda);
  (e) setiap percobaan 429 tercatat di ``llm_calls`` (http_status=429).

100% offline via httpx.MockTransport; jam KeyPool diganti fake clock supaya
cooldown 900 detik bisa "berlalu" tanpa sleep nyata (waktu storm mereda).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.nimmesh import AllModelsFailed, ChatRequest
from core.nimmesh.keypool import KeyPool
from core.state.db import Database
from core.state.events_repo import EventsRepo
from tests.conftest import build_sse

# Urutan status HTTP per panggilan (indeks 0 = panggilan-1):
#   429 x6 -> chat-1 makan 5 (rotasi 3 key m1 + 2 key m2, lalu pool habis),
#             chat-2 makan 1 (key-1 yang baru revive) lalu 200 di key-2;
#   fase storm eksplisit: 429 di key-4 -> event rate_storm ke-2, lalu 200.
_STORM_SEQUENCE = [429] * 6 + [200, 429, 200]


class FakeClock:
    """Jam monotonic palsu — dimajukan manual antar-attempt (waktu cooldown)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


@pytest.fixture()
def fast_gap(settings: Settings) -> Settings:
    """Nol-kan jitter gap antar-panggilan supaya storm berjalan instan."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)
    return settings


def status_seq_handler(
    sequence: list[int],
) -> tuple[Callable[[httpx.Request], httpx.Response], dict[str, Any]]:
    """Handler MockTransport berurutan: panggilan ke-n membalas sequence[n-1]
    (elemen terakhir diulang). 429 -> JSON error; 200 -> SSE 'ok'."""
    state: dict[str, Any] = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        status = sequence[min(state["calls"], len(sequence)) - 1]
        if status == 429:
            return httpx.Response(429, json={"error": {"message": "rate limit exceeded"}})
        return httpx.Response(
            200, text=build_sse("ok"), headers={"content-type": "text/event-stream"}
        )

    return handler, state


def _payloads(events: EventsRepo, kind: str) -> list[dict[str, Any]]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    rows = events.recent(kind=kind, limit=20)
    return [json.loads(r["payload"]) for r in rows][::-1]


async def test_429_storm_aimd_rotasi_event_dan_pencatatan(
    make_nim, fast_gap, settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Storm 429 di seluruh key: AIMD turun, rotasi bekerja, event tercatat."""
    handler, state = status_seq_handler(list(_STORM_SEQUENCE))
    engine = make_nim(handler)
    # Jam pool diganti fake clock (injection point resmi KeyPool.now_fn):
    # cooldown 900 s bisa lewat dengan clock.advance, tanpa sleep nyata.
    clock = FakeClock()
    engine.pool = KeyPool(
        fake_keys, db, settings.model_rotation.cooldown_seconds, now_fn=clock
    )

    req = ChatRequest(model="m1", messages=[{"role": "user", "content": "serbu"}])
    result = None
    first_failure_models: list[str] | None = None
    for _ in range(4):  # batas attempt luar — bukti alur berakhir, bukan loop abadi
        try:
            result = await engine.chat(req, chain=["m1", "m2"])
            break
        except AllModelsFailed as exc:
            first_failure_models = list(exc.models)
            clock.advance(settings.model_rotation.cooldown_seconds + 1)  # storm mereda

    # (a) chat pertama gagal (semua key habis kena 429), lalu sukses setelah revive.
    assert first_failure_models == ["m1", "m2"]
    assert result is not None
    assert result.content == "ok"
    assert result.model == "m1"
    assert result.finish_reason == "stop"
    assert result.key_idx == 2  # rotasi LRU: key-1 cooldown lagi -> sukses di key-2

    # (b) AIMD multiplicative decrease untuk key pertama (dua kali kena 429 di m1).
    assumed = settings.nim.limits.assumed_rpm_per_key_model
    factor = settings.nim.limits.aimd.decrease_factor
    floor = settings.nim.limits.aimd.floor_rpm
    assert engine.limiter.capacity(1, "m1") < assumed
    # w6: multiplicative decrease DI-CLAMP floor (bila assumed*factor^2 < floor,
    # kapasitas berhenti di floor) — persis kontrak AimdLimiter.
    assert engine.limiter.capacity(1, "m1") == pytest.approx(max(floor, assumed * factor * factor))
    assert engine.limiter.capacity(1, "m1") >= floor

    # (c) key_pool_state: key-1 cooldown (2x 429 beruntun), lainnya active.
    rows = db.query_all("SELECT key_idx, status, consecutive_429 FROM key_pool_state")
    non_active = [r for r in rows if r["status"] != "active"]
    assert [(r["key_idx"], r["status"], r["consecutive_429"]) for r in non_active] == [
        (1, "cooldown", 2)
    ]

    # Storm pertama tercatat saat 429 ke-3 (>= STORM_KEYS key throttled).
    storms = _payloads(events, "rate_storm")
    assert len(storms) == 1
    assert storms[0]["keys_throttled"] == 3

    # (d) mark_429 pada 3 key berbeda -> jendela anti-spam dibuka -> event baru.
    engine.pool.mark_429(1)
    engine.pool.mark_429(2)
    engine.pool.mark_429(3)
    engine._last_storm_log = float("-inf")  # reset gap 1/menit agar storm ke-2 bisa tercatat
    result2 = await engine.chat(req, chain=["m1"])
    assert result2.content == "ok"
    storms = _payloads(events, "rate_storm")
    assert len(storms) == 2
    assert storms[-1]["keys_throttled"] == 4  # key 1,2,3 + key-4 yang baru kena 429

    # (e) seluruh percobaan tercatat: 7 baris 429 + 2 baris sukses.
    calls_429 = db.query_all("SELECT * FROM llm_calls WHERE http_status=429")
    calls_200 = db.query_all("SELECT * FROM llm_calls WHERE http_status=200")
    assert len(calls_429) == 7
    assert len(calls_200) == 2
    assert state["calls"] == len(calls_429) + len(calls_200)
    # Nilai key TIDAK PERNAH keluar: kolom llm_calls hanya memuat key_idx.
    assert {c["key_idx"] for c in calls_429} <= {1, 2, 3, 4, 5}


async def test_rate_storm_tercatat_di_mesa_boot_awal(
    make_nim, settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Regresi flake E-API-01: sentinel 0.0 menelan storm pertama saat
    ``time.monotonic() < 60`` (mesin baru boot — lazim di CI/container).

    Kunci: dengan sentinel ``-inf``, storm WAJIB tercatat pada menit pertama
    uptime mesin apa pun.
    """
    import core.nimmesh.engine as engine_mod

    real_monotonic = engine_mod.time.monotonic
    engine_mod.time.monotonic = lambda: 5.0  # simulasikan boot 5 detik lalu
    try:
        engine = make_nim(lambda req: httpx.Response(200, json={"ok": True}))
        assert engine._last_storm_log == float("-inf")
        for idx in (1, 2, 3):  # >= STORM_KEYS key throttled
            engine.pool.mark_429(idx)
        await engine._maybe_rate_storm()
    finally:
        engine_mod.time.monotonic = real_monotonic

    storms = _payloads(events, "rate_storm")
    assert len(storms) == 1
    assert storms[0]["keys_throttled"] == 3
