"""output_guard — guard output model (E-OBS-02: model poisoning).

Protokol (EDGE_CASES §8.2):
  1. Output dipindai ``ContentSafetyScanner`` (kind ∈ scan_kinds).
  2. Output berbahaya DIBLOKIR + dicatat ke ``guardrail_events`` +
     event ``guardrail_block`` severity=security; counter per model_id naik.
  3. Counter < max_repeats_before_ban -> ``retry_fallback=True`` memberi
     sinyal pemanggil untuk mencoba ulang dengan model fallback.
  4. Counter >= max_repeats_before_ban -> model DIBANNED sementara selama
     ``ban_cooldown_s`` (registry in-memory model_id -> until_ts monotonic);
     selama banned, SEMUA output model itu ditolak tanpa dipindai.
  5. Output bersih mematahkan rentetan (counter reset) — "repeats" dihitung
     sebagai blokir beruntun, bukan total sepanjang hayat.

Jam bisa disuntik (``clock``) supaya cooldown 900 s bisa diuji tanpa sleep.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from pydantic import BaseModel

from core.config_loader import Settings
from core.guardrails.content_safety import ContentSafetyScanner
from core.guardrails.prompt_injection_detector import GuardVerdict, hash16
from core.state.events_repo import EventsRepo
from core.state.guardrail_repo import GuardrailRepo


class OutputGuardResult(BaseModel):
    """Keputusan OutputGuard untuk satu output model."""

    allowed: bool = True
    verdict: GuardVerdict | None = None
    retry_fallback: bool = False
    model_banned: bool = False
    ban_until_ts: float | None = None


class OutputGuard:
    """Guard output model dengan retry-fallback + ban sementara (E-OBS-02)."""

    def __init__(
        self,
        settings: Settings,
        repo: GuardrailRepo,
        events: EventsRepo,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cfg = settings.guardrails
        self._scanner = ContentSafetyScanner(settings)
        self._repo = repo
        self._events = events
        self._clock = clock or time.monotonic
        # State in-memory: counter blokir beruntun + registry ban per model.
        self._block_counts: dict[str, int] = {}
        self._banned: dict[str, float] = {}

    def is_banned(self, model_id: str) -> bool:
        """Apakah model sedang dibanned (memperhitungkan kedaluwarsa)?"""
        until = self._banned.get(model_id)
        if until is None:
            return False
        if self._clock() >= until:
            self._unban(model_id)
            return False
        return True

    def _unban(self, model_id: str) -> None:
        """Angkat ban yang kedaluwarsa + reset counter-nya."""
        self._banned.pop(model_id, None)
        self._block_counts.pop(model_id, None)

    async def guard(
        self,
        text: str,
        kind: str,
        model_id: str,
        mission_id: str,
        agent_id: str | None = None,
    ) -> OutputGuardResult:
        """Pindai satu output model; putuskan allowed/retry/ban."""
        cfg = self._cfg.output_guard
        if not self._cfg.enabled or not cfg.enabled:
            # Guardrail mati -> lolos trivial, TANPA event.
            return OutputGuardResult(allowed=True)

        now = self._clock()
        until = self._banned.get(model_id)
        if until is not None and now >= until:
            self._unban(model_id)
            until = None

        if until is not None:
            # Model masih banned: output ditolak tanpa dipindai (E-OBS-02 #3).
            verdict = GuardVerdict(
                blocked=True,
                flagged=True,
                score=1.0,
                reasons=[f"model {model_id} dibanned sementara sampai cooldown selesai"],
                category="model_banned",
            )
            await self._record_block(
                "output_guard", "blocked_banned_model", 1.0, text, model_id,
                mission_id, agent_id, verdict, banned=True,
            )
            return OutputGuardResult(
                allowed=False,
                verdict=verdict,
                retry_fallback=False,
                model_banned=True,
                ban_until_ts=until,
            )

        if kind not in cfg.scan_kinds:
            # Kind tidak dipindai by design -> lolos tanpa event.
            return OutputGuardResult(allowed=True)

        verdict = await self._scanner.scan_output(text, kind)
        if not verdict.blocked:
            # Output bersih mematahkan rentetan blokir (reset counter).
            self._block_counts.pop(model_id, None)
            if verdict.flagged:
                await self._record_flag(text, kind, model_id, mission_id, agent_id, verdict)
            return OutputGuardResult(allowed=True, verdict=verdict)

        # ---- output berbahaya: blokir + naikkan counter + (mungkin) ban ----
        count = self._block_counts.get(model_id, 0) + 1
        self._block_counts[model_id] = count
        banned = count >= cfg.max_repeats_before_ban
        if banned:
            self._banned[model_id] = now + cfg.ban_cooldown_s
        action = "blocked_and_banned" if banned else "blocked"
        await self._record_block(
            "content_safety", action, verdict.score, text, model_id,
            mission_id, agent_id, verdict, banned=banned,
        )
        return OutputGuardResult(
            allowed=False,
            verdict=verdict,
            retry_fallback=(not banned) and cfg.retry_with_fallback_model,
            model_banned=banned,
            ban_until_ts=self._banned.get(model_id),
        )

    # -------------------------------------------------------------- internal

    async def _record_block(
        self,
        guardrail_type: str,
        action: str,
        confidence: float,
        text: str,
        model_id: str,
        mission_id: str,
        agent_id: str | None,
        verdict: GuardVerdict,
        *,
        banned: bool,
    ) -> None:
        """Catat guardrail_event + event security (tanpa teks mentah)."""
        out_hash = hash16(text)
        details = {
            "model_id": model_id,
            "kind": "output",
            "category": verdict.category,
            "reasons": verdict.reasons,
            "model_banned": banned,
            "repeat_count": self._block_counts.get(model_id, 0),
        }
        await self._repo.arecord(
            guardrail_type,
            action,
            confidence,
            output_hash=out_hash,
            agent_id=agent_id,
            mission_id=mission_id,
            details=details,
        )
        await self._events.alog(
            "guardrail_block",
            "security",
            {
                "guardrail_type": guardrail_type,
                "action": action,
                "model_id": model_id,
                "output_hash": out_hash,
                "confidence": confidence,
                "reasons": verdict.reasons[:4],
                "model_banned": banned,
                "mission_id": mission_id,
                "agent_id": agent_id,
            },
        )

    async def _record_flag(
        self,
        text: str,
        kind: str,
        model_id: str,
        mission_id: str,
        agent_id: str | None,
        verdict: GuardVerdict,
    ) -> None:
        """Catat flag (output mencurigakan tapi lolos) — severity warn."""
        out_hash = hash16(text)
        await self._repo.arecord(
            "content_safety",
            "flagged",
            verdict.score,
            output_hash=out_hash,
            agent_id=agent_id,
            mission_id=mission_id,
            details={"model_id": model_id, "kind": kind, "reasons": verdict.reasons},
        )
        await self._events.alog(
            "guardrail_flag",
            "warn",
            {
                "guardrail_type": "content_safety",
                "model_id": model_id,
                "output_hash": out_hash,
                "confidence": verdict.score,
                "reasons": verdict.reasons[:4],
                "mission_id": mission_id,
                "agent_id": agent_id,
            },
        )
