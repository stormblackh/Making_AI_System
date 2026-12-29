"""chat — adapter SSE streaming ke NIM /chat/completions (E-API-02 watchdog).

Modul ini murni HTTP: tidak tahu key pool / limiter / breaker — urusan engine.
Konvensi hasil:
- Selesai normal   -> (content, finish_reason, usage, http_status).
- Watchdog terpicu -> partial: content sejauh ini + finish_reason=None
  (pemanggil/engine yang memutuskan retry — E-API-02 partial-save).
- Non-2xx / jaringan -> HttpCallError(status, tail body) — status 0 berarti
  kegagalan jaringan (connect/read), body_tail memuat diagnosis tanpa key.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from core.config_loader import TimeoutsCfg

_BODY_TAIL = 300  # panjang ekor body untuk pesan error (tanpa header/key)


class HttpCallError(Exception):
    """Kegagalan HTTP non-2xx atau jaringan; body_tail = ekor body diagnosis."""

    def __init__(self, status: int, body_tail: str) -> None:
        super().__init__(f"HTTP {status}: {body_tail[:_BODY_TAIL]}")
        self.status = status
        self.body_tail = body_tail


async def chat_completion(
    client: httpx.AsyncClient,
    base_url: str,
    api_key: str,
    model: str,
    payload: dict[str, Any],
    timeouts: TimeoutsCfg,
) -> tuple[str, str | None, dict[str, Any], int, str]:
    """POST {base_url}/chat/completions dengan stream SSE.

    Mengumpulkan choices[0].delta.content sampai [DONE]; usage diambil dari
    chunk terakhir (stream_options include_usage). Watchdog:
    - idle per-chunk stream_idle_s  (asyncio.wait_for per baris SSE),
    - total cap stream_max_s.
    Kedua watchdog mengembalikan partial (finish_reason=None).

    w6: delta.reasoning_content (model thinking: Ultra-550B, Omni) dikumpulkan
    terpisah sebagai `reasoning` — chunk reasoning JUGA me-reset watchdog idle
    (aktivitas stream), sehingga fase thinking panjang tidak salah dicurigai
    hang (E-API-02).
    """
    url = f"{base_url.rstrip('/')}/chat/completions"
    body: dict[str, Any] = dict(payload)
    body["model"] = model
    body.setdefault("stream", True)
    body.setdefault("stream_options", {"include_usage": True})
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
    try:
        async with client.stream("POST", url, headers=headers, json=body) as resp:
            if not (200 <= resp.status_code < 300):
                raw = await resp.aread()
                raise HttpCallError(
                    resp.status_code, raw.decode("utf-8", "replace")[-_BODY_TAIL:]
                )
            return await _consume_sse(resp, timeouts)
    except httpx.TransportError as e:  # connect/read timeout, DNS, dsb. (E-API-07)
        raise HttpCallError(0, f"network: {type(e).__name__}") from e


async def _consume_sse(
    resp: httpx.Response, timeouts: TimeoutsCfg
) -> tuple[str, str | None, dict[str, Any], int, str]:
    """Baca stream SSE dengan watchdog idle & total; kembalikan hasilnya."""
    parts: list[str] = []
    reasoning_parts: list[str] = []
    finish: str | None = None
    usage: dict[str, Any] = {}
    t0 = time.monotonic()
    idle_s = float(timeouts.stream_idle_s)
    total_s = float(timeouts.stream_max_s)
    lines = resp.aiter_lines()
    while True:
        remaining = total_s - (time.monotonic() - t0)
        if remaining <= 0:  # cap total stream terlampaui -> partial (E-API-02)
            return "".join(parts), None, usage, resp.status_code, "".join(reasoning_parts)
        try:
            # watchdog idle: tidak ada chunk dalam stream_idle_s -> partial
            line = await asyncio.wait_for(lines.__anext__(), timeout=min(idle_s, remaining))
        except StopAsyncIteration:
            break  # stream berakhir ([DONE] atau tidak)
        except TimeoutError:
            return "".join(parts), None, usage, resp.status_code, "".join(reasoning_parts)
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError:
            continue  # baris rusak dilewati, jangan gagalkan stream
        if isinstance(chunk.get("usage"), dict):
            usage = chunk["usage"]
        choices = chunk.get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            content = delta.get("content")
            if content:
                parts.append(str(content))
            reasoning = delta.get("reasoning_content")
            if reasoning:
                reasoning_parts.append(str(reasoning))
            reason = choices[0].get("finish_reason")
            if reason:
                finish = str(reason)
    # tanpa [DONE] ATAU tanpa finish_reason -> partial (ditandai finish None)
    return "".join(parts), finish, usage, resp.status_code, "".join(reasoning_parts)
