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
import sys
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
    if "live" in result:
        print("\nUJI NYATA (1 panggilan per model, mode --live):")
        for row in result["live"]:
            status = "OK" if row["ok"] else "GAGAL"
            extra = f" — {row['error']}" if row.get("error") else ""
            print(f"  {status} {row['model']} ({row['latency_ms']} ms){extra}")


async def _live_check_chat(
    client: httpx.AsyncClient, base: str, key: str, model: str
) -> dict[str, Any]:
    """Satu panggilan chat 1-token: bukti definitif model BISA DIPAKAI.

    Manifest /models hanya membuktikan slug terdaftar — bukan bahwa endpoint
    hosted-nya melayani key gratis (kasus w5: slug embed-qa-4 404, slug
    nemotron-3.5-embed-8b hanya self-host). Panggilan inilah yang menutup
    salah-interpretasi "ada di katalog = bisa dipakai".
    """
    started = time.monotonic()
    try:
        resp = await client.post(
            f"{base.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "stream": False,
            },
            timeout=60.0,
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        if 200 <= resp.status_code < 300:
            return {"model": model, "ok": True, "latency_ms": latency_ms, "error": None}
        return {
            "model": model,
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}: {resp.text[-120:]}",
        }
    except Exception as exc:  # noqa: BLE001 — jaringan/timeout dihitung gagal
        return {
            "model": model,
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error": f"{type(exc).__name__}",
        }


async def _live_check_embed(
    client: httpx.AsyncClient, base: str, key: str, model: str
) -> dict[str, Any]:
    """Satu panggilan embeddings "ping": bukti endpoint embed melayani key."""
    started = time.monotonic()
    try:
        resp = await client.post(
            f"{base.rstrip('/')}/embeddings",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": model, "input": ["ping"], "input_type": "query"},
            timeout=60.0,
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        if 200 <= resp.status_code < 300:
            return {"model": model, "ok": True, "latency_ms": latency_ms, "error": None}
        return {
            "model": model,
            "ok": False,
            "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}: {resp.text[-120:]}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "model": model,
            "ok": False,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "error": f"{type(exc).__name__}",
        }


async def probe_live(
    settings: Settings,
    keys: list[str],
    result: dict[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Uji nyata satu panggilan per model dibutuhkan (chat 1-token + embed ping).

    Hasil ditempel ke ``result['live']`` dan dikembalikan; dipakai CLI
    ``python -m tools.probe_endpoints --live``. Model dengan manifest hilang
    TIDAK ditembak (dipastikan gagal dari manifest) — hemat panggilan.
    """
    base = settings.nim.base_urls.chat
    embed_models = set(settings.models.embed)
    needed = [m for m in required_models(settings) if m not in result.get("missing", [])]
    live: list[dict[str, Any]] = []
    key = next((k for k in keys if k), "")
    if not key:
        return live
    client = httpx.AsyncClient(transport=transport)
    try:
        for model in needed:
            if model in embed_models:
                row = await _live_check_embed(client, base, key, model)
            else:
                row = await _live_check_chat(client, base, key, model)
            live.append(row)
    finally:
        await client.aclose()
    result["live"] = live
    return live


def main() -> int:
    """Entry point CLI: probe endpoint nyata; exit 1 bila ada model hilang.

    ``--live``: tambahan 1 panggilan nyata per model (chat 1-token, embed ping)
    — jawab definitif "model ini bisa dipakai di NIM gratis atau tidak".
    """
    settings = load_config()
    keys = settings.nim_keys()
    if not any(keys):
        print("BELUM ADA key NIM terisi — salin config/keys.env.example ke")
        print("config/keys.env lalu isi NIM_KEY_1..5 (https://build.nvidia.com).")
        return 1
    live_mode = "--live" in sys.argv
    result = asyncio.run(probe(settings, keys))

    async def _run_live() -> None:
        await probe_live(settings, keys, result)

    if live_mode:
        asyncio.run(_run_live())
    print_table(result)
    if result["missing"]:
        return 1
    if live_mode and any(not row["ok"] for row in result.get("live", [])):
        return 2  # manifest OK tapi panggilan nyata gagal — periksa slug/endpoint
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
