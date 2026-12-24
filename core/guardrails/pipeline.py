"""pipeline — GuardPipeline facade guardrails input & output (Fase 8).

Alur ``check_input`` (E-OBS-01):
  1. Guardrails mati (settings) -> InputDecision allowed trivial, TANPA event.
  2. Rate-limit per ``source``: sumber yang memicu blokir >=
     ``max_triggers_per_window`` kali dalam ``window_s`` ditolak LANGSUNG
     sampai ``cooldown_s`` berlalu (EDGE_CASES §8.1 #3).
  3. PromptInjectionDetector — blokir input injeksi (event severity=security).
  3b. NemoGuardClient (opsional, SSOT ``guardrails.nemoguard.enabled``) — skor
      model NIM digabung PROBABILISTIK-OR dengan skor heuristik terhadap ambang
      ``score_block``; model gagal/offline -> heuristik tetap memutuskan.
  4. TopicController (flag saja, severity=warn) terhadap konteks misi.

Alur ``check_output`` (E-OBS-02): didelegasikan ke ``OutputGuard``
(scan content-safety + retry fallback + ban model berulang).

SEMUA kejadian tercatat dua jalur: tabel ``guardrail_events`` via
``GuardrailRepo`` dan event ``guardrail_block``/``guardrail_flag`` via
``EventsRepo``. Teks mentah TIDAK PERNAH disimpan — hanya hash SHA-256
16 hex char (``hash16``). Konteks misi untuk topic control diambil dari
tabel ``missions`` (goal_verbatim / raw_input) berdasarkan ``mission_id``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, Field

from core.config_loader import Settings
from core.guardrails.content_safety import ContentSafetyScanner
from core.guardrails.nemoguard import NemoGuardClient
from core.guardrails.output_guard import OutputGuard, OutputGuardResult
from core.guardrails.prompt_injection_detector import (
    GuardVerdict,
    PromptInjectionDetector,
    combine_or,
    hash16,
)
from core.guardrails.topic_control import TopicController
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.guardrail_repo import GuardrailRepo


class InputDecision(BaseModel):
    """Keputusan GuardPipeline untuk satu input."""

    allowed: bool = True
    blocked_reason: str | None = None
    verdicts: list[GuardVerdict] = Field(default_factory=list)
    ban_info: dict[str, Any] | None = None


class GuardPipeline:
    """Facade guardrails: check_input + check_output + pencatatan lengkap."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: Callable[[], float] | None = None,
        nemoguard: NemoGuardClient | None = None,
    ) -> None:
        self._cfg = settings.guardrails
        self.repo = GuardrailRepo(db)
        self.events = EventsRepo(db)
        self._db = db
        self.injection = PromptInjectionDetector(settings)
        self.safety = ContentSafetyScanner(settings)
        self.topic = TopicController(settings)
        self.output_guard = OutputGuard(settings, self.repo, self.events, clock=clock)
        self._clock = clock or time.monotonic
        # Skor model NIM (opsional); None -> perilaku heuristik murni (default).
        self._nemoguard = nemoguard
        # State rate-limit in-memory: source -> daftar timestamp trigger blokir.
        self._triggers: dict[str, list[float]] = {}
        self._banned_sources: dict[str, float] = {}

    # -------------------------------------------------------------- input

    async def check_input(
        self,
        text: str,
        *,
        mission_id: str,
        agent_id: str,
        source: str,
    ) -> InputDecision:
        """Gerbang input: injection + topic drift + rate-limit per source."""
        if not self._cfg.enabled:
            return InputDecision(allowed=True)

        now = self._clock()
        rl = self._cfg.rate_limit
        until = self._banned_sources.get(source)
        if until is not None and now >= until:
            self._banned_sources.pop(source, None)
            self._triggers.pop(source, None)
            until = None
        if until is not None:
            # Source masih dalam masa cooldown -> tolak langsung.
            await self._record_rate_block(text, source, mission_id, agent_id, until)
            return InputDecision(
                allowed=False,
                blocked_reason="source_rate_limited",
                ban_info={
                    "source": source,
                    "until_ts": until,
                    "cooldown_s": rl.cooldown_s,
                },
            )

        verdicts: list[GuardVerdict] = []
        input_hash = hash16(text)

        # (1) Prompt injection — blokir (heuristik + opsional skor model NemoGuard).
        if self._cfg.prompt_injection.enabled:
            verdict = await self.injection.scan(text)
            verdicts.append(verdict)
            model_verdict: GuardVerdict | None = (
                await self._nemoguard.scan(text) if self._nemoguard is not None else None
            )
            if model_verdict is not None:
                verdicts.append(model_verdict)
            combined, blocked = self._merge_injection(verdict, model_verdict)
            if blocked:
                banned_now = self._register_trigger(source, now)
                await self._record_input_block(
                    text,
                    input_hash,
                    source,
                    mission_id,
                    agent_id,
                    verdict,
                    banned_now,
                    model_verdict=model_verdict,
                    combined=combined,
                )
                return InputDecision(
                    allowed=False,
                    blocked_reason="prompt_injection",
                    verdicts=verdicts,
                    ban_info=(
                        {
                            "source": source,
                            "until_ts": self._banned_sources[source],
                            "cooldown_s": rl.cooldown_s,
                            "trigger_count": len(self._triggers[source]),
                        }
                        if banned_now
                        else None
                    ),
                )

        # (2) Topic drift — flag saja (bukan blokir), hanya untuk input lolos.
        if self._cfg.topic_control.enabled and text.strip():
            mission_context = await self._mission_context(mission_id)
            if mission_context:
                verdict = await self.topic.check_drift(text, mission_context)
                verdicts.append(verdict)
                if verdict.flagged:
                    await self._record_topic_flag(
                        text, input_hash, source, mission_id, agent_id, verdict
                    )

        return InputDecision(allowed=True, verdicts=verdicts)

    # -------------------------------------------------------------- output

    async def check_output(
        self,
        text: str,
        kind: str,
        *,
        model_id: str,
        mission_id: str,
        agent_id: str,
    ) -> OutputGuardResult:
        """Gerbang output model (delegasi penuh ke OutputGuard, E-OBS-02)."""
        return await self.output_guard.guard(
            text, kind, model_id, mission_id, agent_id=agent_id
        )

    # -------------------------------------------------------------- internal

    def _merge_injection(
        self, heuristik: GuardVerdict, model: GuardVerdict | None
    ) -> tuple[float, bool]:
        """Gabung skor heuristik + model NemoGuard -> (skor gabungan, blocked).

        Probabilistik-OR ``combine_or`` (konsisten detektor heuristik) terhadap
        ambang SSOT ``score_block`` — model bisa MENDORONG blokir, tidak pernah
        MEMBATALKAN blokir heuristik. ``model=None`` (off/error) -> heuristik
        murni: keputusan identik pra-integrasi.
        """
        if model is None or model.score <= 0.0:
            return heuristik.score, heuristik.blocked
        combined = combine_or({"heuristik": heuristik.score, "model": model.score})
        blocked = heuristik.blocked or combined >= self._cfg.prompt_injection.score_block
        return combined, blocked

    def _register_trigger(self, source: str, now: float) -> bool:
        """Catat satu trigger blokir; kembalikan True bila source kena ban."""
        rl = self._cfg.rate_limit
        window = [
            ts for ts in self._triggers.get(source, []) if now - ts < rl.window_s
        ]
        window.append(now)
        self._triggers[source] = window
        if len(window) >= rl.max_triggers_per_window:
            self._banned_sources[source] = now + rl.cooldown_s
            return True
        return False

    async def _mission_context(self, mission_id: str) -> str | None:
        """Konteks misi (goal_verbatim, fallback raw_input) dari tabel missions."""
        if not mission_id:
            return None
        row = await self._db.aquery_one(
            "SELECT raw_input, mission_spec FROM missions WHERE id=?", (mission_id,)
        )
        if row is None:
            return None
        try:
            spec = json.loads(str(row.get("mission_spec") or "{}"))
            goal = spec.get("goal_verbatim")
            if goal:
                return str(goal)
        except (json.JSONDecodeError, TypeError):
            pass
        raw = row.get("raw_input")
        return str(raw) if raw else None

    async def _record_input_block(
        self,
        text: str,
        input_hash: str,
        source: str,
        mission_id: str,
        agent_id: str,
        verdict: GuardVerdict,
        banned_now: bool,
        *,
        model_verdict: GuardVerdict | None = None,
        combined: float | None = None,
    ) -> None:
        """Catat blokir input injeksi: guardrail_events + event security."""
        score = combined if combined is not None else verdict.score
        details: dict[str, Any] = {
            "source": source,
            "category": verdict.category,
            "reasons": verdict.reasons,
            "rate_banned": banned_now,
        }
        if model_verdict is not None:
            details["model_score"] = model_verdict.score
            details["model_reasons"] = model_verdict.reasons[:2]
        await self.repo.arecord(
            "prompt_injection",
            "blocked_and_rate_banned" if banned_now else "blocked",
            score,
            input_hash=input_hash,
            agent_id=agent_id,
            mission_id=mission_id,
            details=details,
        )
        await self.events.alog(
            "guardrail_block",
            "security",
            {
                "guardrail_type": "prompt_injection",
                "source": source,
                "input_hash": input_hash,
                "confidence": score,
                "reasons": verdict.reasons[:4],
                "rate_banned": banned_now,
                "mission_id": mission_id,
                "agent_id": agent_id,
                **({"model_score": model_verdict.score} if model_verdict else {}),
            },
        )

    async def _record_rate_block(
        self, text: str, source: str, mission_id: str, agent_id: str, until: float
    ) -> None:
        """Catat penolakan karena source masih dalam masa rate-limit ban."""
        await self.repo.arecord(
            "rate_limit",
            "blocked_source_cooldown",
            1.0,
            input_hash=hash16(text),
            agent_id=agent_id,
            mission_id=mission_id,
            details={"source": source, "until_ts": until},
        )
        await self.events.alog(
            "guardrail_block",
            "security",
            {
                "guardrail_type": "rate_limit",
                "source": source,
                "until_ts": until,
                "mission_id": mission_id,
                "agent_id": agent_id,
            },
        )

    async def _record_topic_flag(
        self,
        text: str,
        input_hash: str,
        source: str,
        mission_id: str,
        agent_id: str,
        verdict: GuardVerdict,
    ) -> None:
        """Catat flag drift topik: guardrail_events + event warning."""
        await self.repo.arecord(
            "topic_control",
            "flagged",
            verdict.score,
            input_hash=input_hash,
            agent_id=agent_id,
            mission_id=mission_id,
            details={"source": source, "reasons": verdict.reasons},
        )
        await self.events.alog(
            "guardrail_flag",
            "warn",
            {
                "guardrail_type": "topic_control",
                "source": source,
                "input_hash": input_hash,
                "relevance": verdict.score,
                "reasons": verdict.reasons[:2],
                "mission_id": mission_id,
                "agent_id": agent_id,
            },
        )
