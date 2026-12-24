"""Paket core.guardrails — guardrails MAIS Fase 8 (E-OBS-01/02, EDGE_CASES §8).

Komponen:
  - PromptInjectionDetector : deteksi prompt injection pada input (E-OBS-01).
  - NemoGuardClient          : skor model NIM — kategori tambahan E-OBS-01 (opsional).
  - ContentSafetyScanner    : deteksi konten berbahaya pada output agen.
  - TopicController         : kontrol drift topik terhadap scope misi.
  - OutputGuard             : blokir + retry fallback + ban model (E-OBS-02).
  - GuardPipeline           : facade check_input/check_output + pencatatan.
  - GuardrailRepo           : repo tabel guardrail_events (core.state).
"""

from __future__ import annotations

from core.guardrails.content_safety import ContentSafetyScanner
from core.guardrails.nemoguard import NemoGuardClient
from core.guardrails.output_guard import OutputGuard, OutputGuardResult
from core.guardrails.pipeline import GuardPipeline, InputDecision
from core.guardrails.prompt_injection_detector import (
    GuardVerdict,
    PromptInjectionDetector,
)
from core.guardrails.topic_control import TopicController
from core.state.guardrail_repo import GuardrailRepo

__all__ = [
    "ContentSafetyScanner",
    "GuardPipeline",
    "GuardVerdict",
    "GuardrailRepo",
    "InputDecision",
    "NemoGuardClient",
    "OutputGuard",
    "OutputGuardResult",
    "PromptInjectionDetector",
    "TopicController",
]
