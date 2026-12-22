"""Enum & tipe bersama lintas kontrak (SCHEMAS_AND_STATE.md §4-5, §7)."""

from __future__ import annotations

from enum import StrEnum

__all__ = ["StrEnum"]


class Severity(StrEnum):
    """Level keparahan event."""

    INFO = "info"
    WARN = "warn"
    ERROR = "error"
    SECURITY = "security"


class KeyStatus(StrEnum):
    """Status API key di pool (tabel key_pool_state)."""

    ACTIVE = "active"
    COOLDOWN = "cooldown"
    SUSPECT = "suspect"
    DEAD = "dead"


class BreakerState(StrEnum):
    """State circuit breaker (tabel model_health)."""

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class RetryAction(StrEnum):
    """Aksi pemulihan pada tabel retries (EDGE_CASES §8.1)."""

    BACKOFF = "backoff"
    FALLBACK_MODEL = "fallback_model"
    ROTATE_KEY = "rotate_key"
    PROMPT_MUTATION = "prompt_mutation"
    REPAIR_PASS = "repair_pass"
    REASSIGN = "reassign"
    DLQ = "dlq"


class AgentPriority(StrEnum):
    """Prioritas lane agen (VIP/TINGGI/MENENGAH/RENDAH)."""

    VIP = "VIP"
    TINGGI = "TINGGI"
    MENENGAH = "MENENGAH"
    RENDAH = "RENDAH"


class MissionStatus(StrEnum):
    """Status misi (tabel missions)."""

    PLANNING = "planning"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    DEFERRED = "deferred_next_session"
