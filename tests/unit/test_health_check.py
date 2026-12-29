"""tests/unit/test_health_check.py — probe manifest model: semua hadir, subset
(deprecated), dead key, breaker open, probe gagal. Offline via httpx.MockTransport.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from core.config_loader import Settings
from core.health_check import HealthCheck, HealthReport
from core.nimmesh import NimEngine
from core.state.db import Database
from core.state.events_repo import EventsRepo

# Field ModelsCfg berupa chain model — mirror logika union health_check.
_ROLE_FIELDS = (
    "orchestrator",
    "worker",
    "coder",
    "critic_code",
    "vision",
    "router",
    "summarizer",
    "embed",
    "asset_2d",
    "asset_3d",
    "asset_video",
    "asset_audio",
)


def nim_needed(settings: Settings) -> list[str]:
    """Union model NIM yang dibutuhkan sistem (slug local:/pollinations: dibuang)."""
    out: list[str] = []
    seen: set[str] = set()
    for role in _ROLE_FIELDS:
        for m in getattr(settings.models, role):
            if not m.startswith(("local:", "pollinations:")) and m not in seen:
                seen.add(m)
                out.append(m)
    for entry in settings.agent_model_map.values():
        for m in [entry.primary, *entry.fallback]:
            if not m.startswith(("local:", "pollinations:")) and m not in seen:
                seen.add(m)
                out.append(m)
    return out


def payload_of(event: dict[str, Any]) -> dict[str, Any]:
    """Decode kolom payload event (disimpan sebagai JSON string)."""
    return json.loads(event["payload"])


def models_handler(models: list[str]) -> Any:
    """Handler MockTransport: /models → manifest; lainnya → SSE 'ok'."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        return httpx.Response(
            200,
            text="data: " + json.dumps({"choices": [{"delta": {"content": "ok"}}]})
            + "\n\ndata: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    return _handler


def failing_models_handler() -> Any:
    """Handler yang selalu 500 untuk /models (probe gagal total)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"data": []})

    return _handler


# --------------------------------------------------------------- semua hadir

async def test_probe_all_models_present(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """Manifest memuat seluruh model dibutuhkan → ok True, tanpa event deprecated."""
    engine = make_nim(models_handler(nim_needed(settings)))
    hc = HealthCheck(settings, db, events, engine)

    report = await hc.probe()

    assert isinstance(report, HealthReport)
    assert report.ok is True
    assert report.models_missing == []
    assert report.dead_keys == 0
    assert report.breaker_open == []
    assert report.probe_error is None
    assert report.models_present == nim_needed(settings)
    assert events.recent(kind="model_deprecated") == []
    # model_health terisi present_in_manifest=1 untuk semua model ada.
    for model in nim_needed(settings):
        row = db.query_one("SELECT * FROM model_health WHERE model=?", (model,))
        assert row is not None and row["present_in_manifest"] == 1


# --------------------------------------------------------------- model hilang

async def test_probe_missing_model_deprecated(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """Manifest subset: model hilang → missing + event + model_health berubah."""
    # w6: kimi ada di tengah chain coder (fallback berikutnya qwen4);
    # qwen4 kini fallback TERAKHIR chain -> tidak ada suksesor.
    test_model = "moonshotai/kimi-k3.1-pro"
    manifest = [m for m in nim_needed(settings) if m != test_model]
    engine = make_nim(models_handler(manifest))
    hc = HealthCheck(settings, db, events, engine)

    report = await hc.probe()

    assert report.ok is False
    assert report.models_missing == [test_model]
    assert test_model not in report.models_present

    evs = events.recent(kind="model_deprecated")
    assert len(evs) == 1
    assert evs[0]["severity"] == "warn"
    payload = payload_of(evs[0])
    assert payload["model"] == test_model
    # fallback: model setelah kimi di chain coder adalah qwen4 (posisi w6)
    assert payload["fallback"] == "qwen/qwen4-35b-a3b"

    row = db.query_one("SELECT * FROM model_health WHERE model=?", (test_model,))
    assert row is not None
    assert row["present_in_manifest"] == 0
    assert row["last_probe_at"] is not None


async def test_probe_updates_existing_health_row(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """Baris model_health lama diperbarui present_in_manifest tanpa sentuh breaker."""
    model = "nvidia/nemotron-3.5-lightning-30b-a3b"
    db.execute(
        "INSERT INTO model_health(model, breaker, err_rate_15m, present_in_manifest)"
        " VALUES(?, 'half_open', 0.42, 0)",
        (model,),
    )
    engine = make_nim(models_handler(nim_needed(settings)))
    report = await HealthCheck(settings, db, events, engine).probe()

    assert report.ok is True
    row = db.query_one("SELECT * FROM model_health WHERE model=?", (model,))
    assert row is not None
    assert row["present_in_manifest"] == 1
    assert row["breaker"] == "half_open", "breaker milik CircuitBreaker tidak boleh ditimpa"


# --------------------------------------------------------------- key pool

async def test_probe_dead_key_fails_ok(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """Satu key status dead → dead_keys=1 → ok False walau manifest lengkap."""
    # INSERT OR REPLACE: tabel bisa saja masih kosong sebelum engine dibangun.
    db.execute(
        "INSERT OR REPLACE INTO key_pool_state(key_idx, status) VALUES(1, 'dead')"
    )
    engine = make_nim(models_handler(nim_needed(settings)))
    report = await HealthCheck(settings, db, events, engine).probe()

    assert report.dead_keys == 1
    assert report.ok is False
    assert report.models_missing == []


# --------------------------------------------------------------- breaker

async def test_probe_reports_open_breaker(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """Breaker OPEN dilaporkan, tetapi tidak menurunkan ok (transien)."""
    model = "qwen/qwen4-35b-a3b"
    db.execute(
        "INSERT INTO model_health(model, breaker, err_rate_15m, present_in_manifest)"
        " VALUES(?, 'open', 0.9, 1)",
        (model,),
    )
    engine = make_nim(models_handler(nim_needed(settings)))
    report = await HealthCheck(settings, db, events, engine).probe()

    assert model in report.breaker_open
    assert report.ok is True


# --------------------------------------------------------------- probe gagal

async def test_probe_failure_event(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    make_nim: Any,
) -> None:
    """/models 500 → probe_error terisi + event probe_failed + ok False."""
    engine: NimEngine = make_nim(failing_models_handler())
    report = await HealthCheck(settings, db, events, engine).probe()

    assert report.ok is False
    assert report.probe_error is not None
    assert report.models_present == []
    assert report.models_missing == []
    evs = events.recent(kind="probe_failed")
    assert len(evs) == 1
    assert evs[0]["severity"] == "error"
