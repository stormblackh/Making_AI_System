"""Unit test fitur w6: model_params per-model + reasoning capture + embed_degraded.

Cakupan:
  - engine.chat: model dengan model_params menggabungkan chat_template_kwargs
    ke payload + max_tokens dipatok max_tokens_cap (anti 400);
  - adapter: delta.reasoning_content terkumpul sebagai result.reasoning dan
    MENJAGA stream tetap hidup (chunk reasoning = aktivitas);
  - embedder: gagal engine -> event embed_degraded (sekali per jendela) +
    namespace hashing;
  - probe_live: uji nyata per model via MockTransport (chat 1-token + embed ping).
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from core.config_loader import Settings
from core.memory.embedder import HASHING_NAMESPACE, Embedder
from core.nimmesh import ChatRequest
from tools.probe_endpoints import probe, probe_live


def _sse_lines(deltas: list[dict[str, Any]], finish: str | None = "stop") -> str:
    """Susun SSE mentah: tiap delta menjadi satu chunk; [DONE] di akhir."""
    parts = []
    for delta in deltas:
        parts.append(
            json.dumps({"id": "c1", "choices": [{"index": 0, "delta": delta}]})
        )
    if finish is not None:
        parts.append(
            json.dumps(
                {"id": "c1", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
            )
        )
    usage = {"prompt_tokens": 5, "completion_tokens": 9}
    parts.append(
        json.dumps({"id": "c1", "choices": [{"index": 0, "delta": {}}], "usage": usage})
    )
    parts.append("[DONE]")
    return "".join(f"data: {p}\n\n" for p in parts)


async def test_model_params_merge_dan_cap(make_nim, settings: Settings) -> None:
    """Model dengan model_params: kwargs digabung + max_tokens dipatok cap."""
    settings.models.model_params = {
        "nvidia/nemotron-3-ultra-550b-a55b": {
            "chat_template_kwargs": {"thinking": True},
            "max_tokens_cap": 16384,
        }
    }
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=_sse_lines([{"content": "ok"}]),
            headers={"content-type": "text/event-stream"},
        )

    engine = make_nim(handler)
    req = ChatRequest(
        model="nvidia/nemotron-3-ultra-550b-a55b",
        messages=[{"role": "user", "content": "halo"}],
        max_tokens=24000,  # melebihi cap
    )
    result = await engine.chat(req, ["nvidia/nemotron-3-ultra-550b-a55b"])
    assert result.content == "ok"
    body = captured[0]
    assert body["max_tokens"] == 16384  # dipatok cap, bukan 24000
    assert body["chat_template_kwargs"] == {"thinking": True}


async def test_model_tanpa_params_tetap_murni(make_nim, settings: Settings) -> None:
    """Model tanpa entri model_params: payload tanpa kwargs ekstra."""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=_sse_lines([{"content": "ok"}]),
            headers={"content-type": "text/event-stream"},
        )

    engine = make_nim(handler)
    req = ChatRequest(
        model="biasa-1", messages=[{"role": "user", "content": "halo"}], max_tokens=500
    )
    await engine.chat(req, ["biasa-1"])
    assert "chat_template_kwargs" not in captured[0]
    assert captured[0]["max_tokens"] == 500


async def test_reasoning_content_terkumpul(make_nim) -> None:
    """delta.reasoning_content terkumpul di ChatResult.reasoning (model thinking)."""
    text = _sse_lines(
        [
            {"reasoning_content": "berpikir: langkah 1..."},
            {"reasoning_content": "langkah 2..."},
            {"content": "jawaban final"},
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"}
        )

    engine = make_nim(handler)
    req = ChatRequest(model="ultra", messages=[{"role": "user", "content": "hitung"}])
    result = await engine.chat(req, ["ultra"])
    assert result.content == "jawaban final"
    assert "langkah 1" in result.reasoning and "langkah 2" in result.reasoning


async def test_reasoning_chunk_menjaga_stream_hidup(make_nim) -> None:
    """Chunk reasoning murni (tanpa content) tetap dihitung aktivitas stream.

    Stream dengan ONLY reasoning chunks lalu content + finish normal harus
    selesai utuh (tidak salah dideteksi hang oleh watchdog idle).
    """
    text = _sse_lines(
        [{"reasoning_content": f"tahap {i}"} for i in range(5)] + [{"content": "final"}]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=text, headers={"content-type": "text/event-stream"}
        )

    engine = make_nim(handler)
    req = ChatRequest(model="omni", messages=[{"role": "user", "content": "analisa"}])
    result = await engine.chat(req, ["omni"])
    assert result.finish_reason == "stop"
    assert result.partial is False
    assert "tahap 4" in result.reasoning


async def test_embedder_degraded_event_sekali_per_jendela(
    settings: Settings, db: Any, events: Any
) -> None:
    """Engine embed gagal total -> event embed_degraded + namespace hashing.

    Jendela anti-spam 10 menit: kegagalan kedua dalam jendela sama tidak
    menulis event ganda (monotonic — pakai clock palsu tidak perlu; dua
    kegagalan berturut dalam hitungan detik).
    """

    class BoomEngine:
        async def embed(self, *a: Any, **kw: Any) -> list[list[float]]:
            raise RuntimeError("slug hilang dari katalog")

    embedder = Embedder(settings, engine=BoomEngine(), events=events)
    vecs = await embedder.embed_passages(["teks"])
    assert len(vecs) == 1 and len(vecs[0]) == 512  # hashing fallback
    assert embedder.last_namespace == HASHING_NAMESPACE
    rows = events.recent(kind="embed_degraded")
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["primary"] == settings.models.embed[0]

    await embedder.embed_query("lagi")  # masih dalam jendela anti-spam
    assert len(events.recent(kind="embed_degraded")) == 1


async def test_probe_live_verifikasi_panggilan_nyata(
    settings: Settings, fake_keys: list[str]
) -> None:
    """probe --live: chat 1-token OK + embed ping OK; slug hilang -> GAGAL."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            data = {"data": [{"id": m} for m in settings.models.embed]}
        elif request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200, json={"data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}]}
            )
        else:
            body = json.loads(request.content)
            if body.get("model") == "slug-hilang":
                return httpx.Response(404, text="model not found")
            return httpx.Response(
                200,
                text=_sse_lines([{"content": "k"}]),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json=data)

    transport = httpx.MockTransport(handler)
    result = await probe(settings, fake_keys, transport=transport)
    result["missing"] = []  # anggap manifest lengkap
    settings.models.model_params = {}
    # sisipkan satu slug palsu ke chain worker untuk kasus gagal
    settings.models.worker = ["slug-hilang", *settings.models.worker]

    live = await probe_live(settings, fake_keys, result, transport=transport)
    by_model = {row["model"]: row for row in live}
    assert by_model[settings.models.embed[0]]["ok"] is True  # embed ping
    assert by_model["slug-hilang"]["ok"] is False  # 404 terdeteksi
    assert "404" in (by_model["slug-hilang"]["error"] or "")
    # hasil ditempel ke result (kontrak CLI --live)
    assert result["live"] == live
