"""nimmesh — jaringan NIM: engine + keypool + limiter + breaker + adapters.

Semua panggilan LLM NIM WAJIB lewat NimEngine (CONVENTIONS §4.3):
key pool LRU 5-key, AIMD per (key, model), circuit breaker per model,
pencatatan llm_calls, dan fallback chain antar model.
"""

from __future__ import annotations

from core.nimmesh.breaker import CircuitBreaker
from core.nimmesh.engine import (
    AllModelsFailed,
    ChatRequest,
    ChatResult,
    NimEngine,
    PoolExhausted,
)
from core.nimmesh.keypool import KeyPool
from core.nimmesh.limiter import AimdLimiter

__all__ = [
    "AimdLimiter",
    "AllModelsFailed",
    "ChatRequest",
    "ChatResult",
    "CircuitBreaker",
    "KeyPool",
    "NimEngine",
    "PoolExhausted",
]
