"""tests/unit/test_probe_endpoints.py — contract probe suite (W4-a, Fase 1).

Offline penuh via httpx.MockTransport: manifest lengkap / subset / 401 semua
key / key kosong. File kontrak contracts/endpoint_contracts.json ditulis via
PathJail dan bisa dibaca balik; event probe_endpoints tercatat bila db ada.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

import core.paths as paths
from core.config_loader import Settings
from core.state.db import Database
from core.state.events_repo import EventsRepo
from tools.probe_endpoints import CONTRACT_REL, probe, required_models

KEYS = ["probe-key-1", "probe-key-2", "probe-key-3"]


def models_handler(models: list[str], *, status: int = 200) -> Any:
    """Handler MockTransport: /models → manifest (atau status error)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            if status != 200:
                return httpx.Response(status, json={"error": "unauthorized"})
            return httpx.Response(200, json={"data": [{"id": m} for m in models]})
        return httpx.Response(200, json={"data": []})

    return _handler


# ------------------------------------------------------------- manifest lengkap


async def test_probe_manifest_lengkap_missing_kosong(
    tmp_root: Path, settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Manifest memuat semua model dibutuhkan → missing kosong + kontrak tertulis."""
    needed = required_models(settings)
    result = await probe(
        settings,
        KEYS,
        transport=httpx.MockTransport(models_handler(needed)),
        db=db,
    )

    assert result["missing"] == []
    assert set(result["models"]) >= set(needed)
    assert result["endpoint"].endswith(settings.nim.probe.models_endpoint)
    assert result["checked_at"]
    assert len(result["per_key"]) == len(KEYS)
    for row in result["per_key"]:
        assert row["ok"] is True
        assert isinstance(row["latency_ms"], int) and row["latency_ms"] >= 0

    # File kontrak ditulis via PathJail dan bisa dibaca balik utuh.
    text = paths.resolve_read(CONTRACT_REL).read_text(encoding="utf-8")
    assert json.loads(text) == result

    # Event probe_endpoints dicatat (info karena tidak ada missing).
    logged = events.recent(kind="probe_endpoints")
    assert len(logged) == 1
    assert logged[0]["severity"] == "info"
    payload = json.loads(logged[0]["payload"])
    assert payload["keys_ok"] == len(KEYS)
    assert payload["missing"] == []


# ------------------------------------------------------------- manifest subset


async def test_probe_manifest_subset_missing_terisi(
    tmp_root: Path, settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Manifest subset → missing terisi model yang hilang (urutan stabil)."""
    needed = required_models(settings)
    subset = needed[: max(1, len(needed) // 2)]

    result = await probe(
        settings, KEYS, transport=httpx.MockTransport(models_handler(subset)), db=db
    )

    assert result["missing"] == [m for m in needed if m not in subset]
    assert events.recent(kind="probe_endpoints")[0]["severity"] == "warn"


# ------------------------------------------------------------------ 401 semua key


async def test_probe_401_semua_key(
    tmp_root: Path, settings: Settings, db: Database, events: EventsRepo
) -> None:
    """401 pada semua key → per_key ok False, manifest kosong, missing = semua."""
    result = await probe(
        settings, KEYS, transport=httpx.MockTransport(models_handler([], status=401)), db=db
    )

    assert all(row["ok"] is False for row in result["per_key"])
    assert result["models"] == []
    assert result["missing"] == required_models(settings)
    assert events.recent(kind="probe_endpoints")[0]["severity"] == "warn"


# -------------------------------------------------------------------- key kosong


async def test_probe_key_kosong_dilewati(tmp_root: Path, settings: Settings) -> None:
    """Key kosong (belum diisi) tidak ditembak: ok False tanpa request."""
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json={"data": [{"id": "vendor/model-contoh"}]})

    result = await probe(settings, ["", "key-nyata"], transport=httpx.MockTransport(handler))

    assert result["per_key"][0] == {"key_idx": 1, "ok": False, "latency_ms": 0}
    assert result["per_key"][1]["ok"] is True
    assert calls["n"] == 1  # hanya key terisi yang ditembak
    assert "vendor/model-contoh" in result["models"]


# ------------------------------------------------------------------ client suntik


async def test_probe_client_disuntik_tidak_ditutup(
    tmp_root: Path, settings: Settings
) -> None:
    """Klien milik pemanggil tidak ditutup probe (owns_client=False)."""
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(models_handler(required_models(settings)))
    )
    try:
        result = await probe(settings, ["k1"], client=client)
        assert result["missing"] == []
        assert not client.is_closed
    finally:
        await client.aclose()
