"""engine — pintu masuk TUNGGAL semua panggilan NIM (CONVENTIONS §4.3).

Pipeline per model dalam chain (E-API-01/02/04/11):
  a. pool.revive_expired + breaker.check(model)
  b. maks N rotasi key (model_rotation.max_fallback_attempts):
     pick LRU -> limiter.allow -> (c) jitter gap via sleep_fn -> adapter
  d. hasil: 429 -> AIMD + key cooldown -> key lain; 5xx/jaringan -> breaker
     + backoff full-jitter (base 2 s, cap 60 s); partial (finish None) ->
     1x retry max_tokens -50% lalu pindah key/model, plus record breaker
     otomatis + event partial_stream_breaker (E-API-02, W5-d); 401/403 ->
     key dead (E-API-05); 4xx lain -> tanpa retry, model berikutnya (§8.1).
  e. chain habis -> AllModelsFailed (partial terakhir disimpan bila ada).

SETELAH percobaan dicatat ke llm_calls (id ULID, key_idx — bukan nilai key,
tokens, http_status, error_code, latency_ms, attempt, started/finished_at).
Semua delay (jitter gap, backoff) injectable via sleep_fn agar test cepat.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from pydantic import BaseModel

from core.config_loader import Settings
from core.ids import now_iso, ulid
from core.nimmesh.adapters.chat import HttpCallError, chat_completion
from core.nimmesh.adapters.embeddings import embed_texts
from core.nimmesh.breaker import CircuitBreaker
from core.nimmesh.keypool import KeyPool, PoolExhausted
from core.nimmesh.limiter import AimdLimiter
from core.state.events_repo import EventsRepo

SleepFn = Callable[[float], Awaitable[None]]

MIN_RETRY_TOKENS = 256  # batas bawah max_tokens saat partial retry (E-API-02)
BACKOFF_BASE_S = 2.0  # full-jitter base 5xx (§8.1)
BACKOFF_CAP_S = 60.0  # cap backoff 5xx
STORM_KEYS = 3  # E-API-01: >=3 key throttle -> event rate_storm
STORM_LOG_GAP_S = 60.0


class ChatRequest(BaseModel):
    """Permintaan chat ke NIM; model dipakai dari chain (req.model = primary)."""

    model: str
    messages: list[dict[str, Any]]
    lane: str = "worker_chat"
    max_tokens: int = 4096
    temperature: float = 0.3
    task_id: str | None = None
    mission_id: str | None = None


class ChatResult(BaseModel):
    """Hasil satu panggilan chat sukses/partial."""

    content: str
    finish_reason: str | None
    prompt_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    key_idx: int = 0
    model: str = ""
    partial: bool = False
    reasoning: str = ""  # w6: delta.reasoning_content model thinking (Ultra/Omni)


class AllModelsFailed(Exception):
    """Seluruh model dalam chain gagal; semua percobaan tercatat di llm_calls."""

    def __init__(self, models: list[str], last_partial: ChatResult | None = None) -> None:
        super().__init__(f"semua model gagal: {models}")
        self.models = models
        self.last_partial = last_partial


class NimEngine:
    """Orkestrator key pool + AIMD + breaker + adapter + pencatatan llm_calls."""

    def __init__(
        self,
        settings: Settings,
        db: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: SleepFn | None = None,
        keys: list[str] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self._sleep: SleepFn = sleep_fn if sleep_fn is not None else asyncio.sleep
        self._rng = random.Random()
        daftar = keys if keys is not None else settings.nim_keys()
        self.pool = KeyPool(daftar, db, settings.model_rotation.cooldown_seconds)
        self.limiter = AimdLimiter(settings.nim.limits)
        self.breaker = CircuitBreaker(db)
        self._events = EventsRepo(db)
        # Sentinel -inf, bukan 0.0: time.monotonic() dihitung dari boot mesin;
        # pada proses yang baru naik (< 60 dtk uptime), 0.0 menyebabkan storm
        # pertama tertelan gap anti-spam (bug ditemukan via flake CI E-API-01).
        self._last_storm_log = float("-inf")
        t = settings.nim.timeouts
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=float(t.chat_connect_s),
                read=float(t.chat_read_s),
                pool=60.0,
                write=60.0,
            ),
            transport=transport,
        )

    # ================================================================ chat

    async def chat(self, req: ChatRequest, chain: list[str]) -> ChatResult:
        """Panggilan chat dengan fallback lintas model + rotasi key."""
        if not chain:
            raise AllModelsFailed(models=[])
        rot_max = self.settings.model_rotation.max_fallback_attempts
        gap = self.settings.nim.limits.gap_jitter
        last_partial: ChatResult | None = None
        for model in chain:
            self.pool.revive_expired()
            if not self.breaker.check(model):
                continue  # breaker OPEN -> model dilewati (E-API-04)
            rotation = 0
            err_n = 0  # indeks backoff eksponensial 5xx
            partial_retried = False
            max_tok = req.max_tokens
            while rotation < rot_max:
                self.pool.revive_expired()
                try:
                    idx = self.pool.pick()
                except PoolExhausted:
                    break  # tidak ada key aktif -> model berikutnya
                rotation += 1
                if not self.limiter.allow(idx, model):
                    continue  # budget RPM/burst habis -> key lain
                # (c) jitter gap natural antar-panggilan (E-API-01 preventif)
                await self._sleep(self._rng.uniform(*gap))
                outcome, result = await self._call_once(req, model, idx, max_tok, rotation)
                if outcome == "success":
                    assert result is not None  # kontrak _call_once: success selalu membawa result
                    return result
                if outcome == "partial":
                    last_partial = result  # partial-save (E-API-02)
                    # W5-d (menutup deviasi README #10): stream berakhir tanpa
                    # penanda selesai penuh dan teks parsial tersimpan -> pola
                    # hang dicatat OTOMATIS ke breaker (bukan hanya 5xx/jaringan)
                    # + event partial_stream_breaker; stream normal tak tersentuh.
                    self.breaker.record(model, idx, ok=False)
                    await self._events.alog(
                        "partial_stream_breaker", "warn",
                        {"model": model, "key_idx": idx},
                    )
                    if partial_retried:
                        break  # 2x partial -> fallback model
                    partial_retried = True
                    max_tok = max(MIN_RETRY_TOKENS, max_tok // 2)
                    continue
                if outcome == "429":
                    self.limiter.on_429(idx, model)
                    self.pool.mark_429(idx)
                    await self._maybe_rate_storm()
                    continue  # pindah key dulu sebelum retry (§8.1)
                if outcome in ("server_error", "network"):
                    self.breaker.record(model, idx, ok=False)
                    if self.breaker.state(model) == "open":
                        break  # retry ke-3 berturut -> OPEN -> model lain
                    await self._sleep(
                        self._rng.random() * min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2**err_n))
                    )
                    err_n += 1
                    continue
                if outcome == "auth_error":
                    self.pool.mark_dead(idx)  # E-API-05
                    await self._events.alog("key_dead", "error", {"key_idx": idx})
                    continue  # key lain masih mungkin sehat
                break  # bad_request (4xx non-retry, §8.1) -> model berikutnya
        raise AllModelsFailed(models=list(chain), last_partial=last_partial)

    async def _call_once(
        self, req: ChatRequest, model: str, idx: int, max_tok: int, attempt: int
    ) -> tuple[str, ChatResult | None]:
        """Satu percobaan HTTP; hasil diklasifikasi + tercatat di llm_calls.

        w6: parameter per-model (``models.model_params``) digabung ke payload —
        mis. ``chat_template_kwargs`` (mode thinking Ultra) dan ``reasoning_budget``
        (model reasoning); ``max_tokens_cap`` memotong max_tok agar tidak melampaui
        batas output model (400 error).
        """
        started = now_iso()
        t0 = time.monotonic()
        payload: dict[str, Any] = {
            "messages": req.messages,
            "max_tokens": max_tok,
            "temperature": req.temperature,
        }
        mparams = self.settings.models.model_params.get(model, {})
        if isinstance(mparams, dict):
            cap = mparams.get("max_tokens_cap")
            if isinstance(cap, int) and cap > 0:
                payload["max_tokens"] = max(MIN_RETRY_TOKENS, min(max_tok, cap))
            for key, value in mparams.items():
                if key != "max_tokens_cap":
                    payload[key] = value
        try:
            content, finish, usage, status, reasoning = await chat_completion(
                self._client,
                self.settings.nim.base_urls.chat,
                self.pool.key(idx),
                model,
                payload,
                self.settings.nim.timeouts,
            )
        except HttpCallError as e:
            latency = int((time.monotonic() - t0) * 1000)
            await self._log_call(
                req.task_id, req.mission_id, model, idx,
                family="chat", prompt=None, output=None,
                http_status=e.status, error_code=str(e.status),
                latency_ms=latency, attempt=attempt, started_at=started,
            )
            if e.status == 429:
                return "429", None
            if e.status in (401, 403):
                return "auth_error", None
            if 400 <= e.status < 500:
                return "bad_request", None
            return "server_error" if e.status else "network", None
        latency = int((time.monotonic() - t0) * 1000)
        prompt_tok = int(usage.get("prompt_tokens") or 0)
        output_tok = int(usage.get("completion_tokens") or 0)
        result = ChatResult(
            content=content, finish_reason=finish,
            prompt_tokens=prompt_tok, output_tokens=output_tok,
            latency_ms=latency, key_idx=idx, model=model, partial=finish is None,
            reasoning=reasoning,
        )
        # watchdog idle/total terpicu -> finish None -> partial (E-API-02)
        await self._log_call(
            req.task_id, req.mission_id, model, idx,
            family="chat", prompt=prompt_tok, output=output_tok,
            http_status=status, error_code="timeout" if finish is None else None,
            latency_ms=latency, attempt=attempt, started_at=started,
        )
        if finish is None:
            return "partial", result
        self.limiter.on_success(idx, model)
        self.pool.mark_ok(idx)
        self.breaker.record(model, idx, ok=True)
        return "success", result

    # ================================================================ embeddings

    async def embed(
        self,
        texts: list[str],
        *,
        input_type: str = "passage",
        chain: list[str] | None = None,
    ) -> list[list[float]]:
        """Embed teks; family='embeddings'; timeout total embeddings_total_s."""
        dipakai = chain if chain is not None else self.settings.models.embed
        # slug "local:*" ditangani runner lokal (bukan NIM) -> dilewati engine
        models = [m for m in dipakai if not m.startswith("local:")]
        if not models:
            raise AllModelsFailed(models=list(dipakai))
        base = self.settings.nim.base_urls.embeddings
        total_s = float(self.settings.nim.timeouts.embeddings_total_s)
        rot_max = self.settings.model_rotation.max_fallback_attempts
        gap = self.settings.nim.limits.gap_jitter
        for model in models:
            self.pool.revive_expired()
            if not self.breaker.check(model):
                continue
            rotation = 0
            while rotation < rot_max:
                self.pool.revive_expired()
                try:
                    idx = self.pool.pick()
                except PoolExhausted:
                    break
                rotation += 1
                if not self.limiter.allow(idx, model):
                    continue
                await self._sleep(self._rng.uniform(*gap))
                started, t0 = now_iso(), time.monotonic()
                try:
                    vectors = await asyncio.wait_for(
                        embed_texts(
                            self._client, base, self.pool.key(idx), model, texts, input_type
                        ),
                        timeout=total_s,
                    )
                except HttpCallError as e:
                    await self._log_call(
                        None, None, model, idx, family="embeddings", prompt=None,
                        output=None, http_status=e.status, error_code=str(e.status),
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        attempt=rotation, started_at=started,
                    )
                    if e.status == 429:
                        self.limiter.on_429(idx, model)
                        self.pool.mark_429(idx)
                        await self._maybe_rate_storm()
                        continue  # key lain
                    if e.status in (401, 403):
                        self.pool.mark_dead(idx)  # E-API-05
                        continue
                    self.breaker.record(model, idx, ok=False)
                    break  # 5xx/4xx lain -> model berikutnya
                except TimeoutError:
                    await self._log_call(
                        None, None, model, idx, family="embeddings", prompt=None,
                        output=None, http_status=200, error_code="timeout",
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        attempt=rotation, started_at=started,
                    )
                    break  # lambat total -> model berikutnya
                await self._log_call(
                    None, None, model, idx, family="embeddings", prompt=None,
                    output=None, http_status=200, error_code=None,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    attempt=rotation, started_at=started,
                )
                self.limiter.on_success(idx, model)
                self.pool.mark_ok(idx)
                self.breaker.record(model, idx, ok=True)
                return vectors
        raise AllModelsFailed(models=models)

    # ================================================================ util

    async def list_models(self) -> list[str]:
        """GET {base}{probe.models_endpoint} dengan key pertama (health_check).

        w6.2: key kosong (keys.env belum diisi) -> HttpCallError(0) dengan
        pesan jelas — sebelumnya httpx melempar "Illegal header value"
        yang membingungkan di pengalaman first-run.
        """
        base = self.settings.nim.base_urls.chat.rstrip("/")
        url = f"{base}{self.settings.nim.probe.models_endpoint}"
        key = self.pool.key(1)
        if not key:
            raise HttpCallError(0, "tanpa key NIM — isi config/keys.env dulu")
        resp = await self._client.get(
            url, headers={"Authorization": f"Bearer {key}"}
        )
        if resp.status_code != 200:
            raise HttpCallError(resp.status_code, resp.text[-300:])
        return [str(d.get("id")) for d in resp.json().get("data", [])]

    async def close(self) -> None:
        """Tutup klien httpx (dipanggil saat shutdown)."""
        await self._client.aclose()

    async def _log_call(
        self,
        task_id: str | None,
        mission_id: str | None,
        model: str,
        key_idx: int,
        *,
        family: str,
        prompt: int | None,
        output: int | None,
        http_status: int,
        error_code: str | None,
        latency_ms: int,
        attempt: int,
        started_at: str,
    ) -> None:
        """Catat satu percobaan ke tabel llm_calls (nilai key TIDAK pernah)."""
        await self.db.aexecute(
            "INSERT INTO llm_calls(id, task_id, mission_id, key_idx, model, family, "
            "prompt_tokens, output_tokens, http_status, error_code, latency_ms, "
            "attempt, started_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                ulid(), task_id, mission_id, key_idx, model, family,
                prompt, output, http_status, error_code, latency_ms, attempt,
                started_at, now_iso(),
            ),
        )

    async def _maybe_rate_storm(self) -> None:
        """E-API-01: >=3 key throttled -> event rate_storm (maks 1/menit)."""
        throttled = sum(1 for k in self.pool.snapshot() if k["status"] != "active")
        now = time.monotonic()
        if throttled >= STORM_KEYS and now - self._last_storm_log > STORM_LOG_GAP_S:
            self._last_storm_log = now
            await self._events.alog(
                "rate_storm", "warn", {"keys_throttled": throttled}
            )


# PoolExhausted re-export: didefinisikan di keypool (dipakai engine & caller).
__all__ = [
    "AllModelsFailed",
    "ChatRequest",
    "ChatResult",
    "NimEngine",
    "PoolExhausted",
]
