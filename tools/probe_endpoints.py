"""probe_endpoints — contract probe suite endpoint NIM (ROADMAP Fase 1).

Probe manifest ``GET {chat_base}{probe.models_endpoint}`` per key NIM:
latensi + status per key, UNION manifest, lalu dibandingkan dengan model yang
dibutuhkan sistem (semua chain ``settings.models`` + primary/fallback
``agent_model_map``; slug runner non-NIM ``local:`` / ``pollinations:``
dibuang karena tidak pernah muncul di manifest NIM).

Hasil ditulis ke ``contracts/endpoint_contracts.json`` via PathJail (kontrak
slug model — probe "mengonfirmasi atau mengoreksi slug di swarm_config.yaml").
Event ``probe_endpoints`` dicatat lewat EventsRepo bila ``db`` diberikan.

Dipakai sebagai modul (``python -m tools.probe_endpoints``) maupun skrip.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

import core.paths as paths
from core.config_loader import Settings, load_config
from core.ids import now_iso
from core.state.events_repo import EventsRepo

# Slug runner non-NIM — tidak pernah muncul di manifest NIM (buang dari cek).
_NON_NIM_PREFIXES = ("local:", "pollinations:")
# Path relatif (dalam jail) untuk file kontrak hasil probe.
CONTRACT_REL = "contracts/endpoint_contracts.json"


def required_models(settings: Settings) -> list[str]:
    """Union model NIM yang dibutuhkan sistem (urutan stabil, tanpa duplikat).

    Sumber: seluruh field chain (list[str]) pada ``settings.models`` plus
    primary+fallback tiap entri ``agent_model_map``.
    """
    chains: list[list[str]] = []
    for name in settings.models.model_fields:
        value = getattr(settings.models, name)
        if isinstance(value, list):
            chains.append([str(model) for model in value])
    for entry in settings.agent_model_map.values():
        chains.append([str(entry.primary), *[str(m) for m in entry.fallback]])
    out: list[str] = []
    seen: set[str] = set()
    for chain in chains:
        for model in chain:
            if model.startswith(_NON_NIM_PREFIXES) or model in seen:
                continue
            seen.add(model)
            out.append(model)
    return out


async def _probe_one_key(
    client: httpx.AsyncClient, url: str, key_idx: int, key: str
) -> tuple[dict[str, Any], list[str]]:
    """Satu panggilan GET /models dengan satu key.

    Return (baris per_key, daftar id model manifest); key kosong (belum diisi
    keys.env/env) tidak ditembak sama sekali.
    """
    if not key:
        return {"key_idx": key_idx, "ok": False, "latency_ms": 0}, []
    started = time.monotonic()
    try:
        resp = await client.get(url, headers={"Authorization": f"Bearer {key}"})
        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            return {"key_idx": key_idx, "ok": False, "latency_ms": latency_ms}, []
        items = resp.json().get("data", [])
        models = [str(item.get("id") or "") for item in items]
        return (
            {"key_idx": key_idx, "ok": True, "latency_ms": latency_ms},
            [model for model in models if model],
        )
    except Exception:  # noqa: BLE001 — jaringan/timeout dihitung key gagal
        return {"key_idx": key_idx, "ok": False, "latency_ms": 0}, []


async def probe(
    settings: Settings,
    keys: list[str],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    client: httpx.AsyncClient | None = None,
    db: Any | None = None,
) -> dict[str, Any]:
    """Probe manifest per key; return {models, missing, per_key, ...}.

    - ``transport``: MockTransport test (diabaikan bila ``client`` diberikan);
    - ``client``: klien httpx milik pemanggil (tidak ditutup di sini);
    - ``db``: bila diberikan, hasil dicatat sebagai event ``probe_endpoints``.
    """
    base = settings.nim.base_urls.chat.rstrip("/")
    url = f"{base}{settings.nim.probe.models_endpoint}"
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(transport=transport)
    manifest: set[str] = set()
    per_key: list[dict[str, Any]] = []
    try:
        for key_idx, key in enumerate(keys, start=1):
            row, models = await _probe_one_key(client, url, key_idx, key)
            per_key.append(row)
            manifest.update(models)
    finally:
        if owns_client:
            await client.aclose()

    needed = required_models(settings)
    missing = [model for model in needed if model not in manifest]
    result: dict[str, Any] = {
        "checked_at": now_iso(),
        "endpoint": url,
        "models": sorted(manifest),
        "missing": missing,
        "per_key": per_key,
    }
    path = paths.resolve_write(CONTRACT_REL)
    paths.atomic_write_text(path, json.dumps(result, indent=2, ensure_ascii=False) + "\n")

    if db is not None:
        await asyncio.to_thread(
            EventsRepo(db).log,
            "probe_endpoints",
            "warn" if missing else "info",
            {
                "endpoint": url,
                "keys_ok": sum(1 for row in per_key if row["ok"]),
                "keys_total": len(per_key),
                "models_found": len(manifest),
                "missing": missing,
            },
        )
    return result


def print_table(result: dict[str, Any]) -> None:
    """Cetak hasil probe sebagai tabel teks sederhana (Bahasa Indonesia)."""
    print(f"probe endpoint: {result['endpoint']} ({result['checked_at']})")
    for row in result["per_key"]:
        status = "OK" if row["ok"] else "GAGAL"
        print(f"  key {row['key_idx']}: {status} ({row['latency_ms']} ms)")
    print(f"model union manifest: {len(result['models'])}")
    for model in result["models"]:
        print(f"  - {model}")
    if result["missing"]:
        print("model dibutuhkan tapi HILANG dari manifest:")
        for model in result["missing"]:
            print(f"  - {model}")
    else:
        print("semua model yang dibutuhkan hadir di manifest.")


def main() -> int:
    """Entry point CLI: probe endpoint nyata; exit 1 bila ada model hilang."""
    settings = load_config()
    keys = settings.nim_keys()
    result = asyncio.run(probe(settings, keys))
    print_table(result)
    return 1 if result["missing"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
