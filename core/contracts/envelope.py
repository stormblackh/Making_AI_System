"""Envelope — amplop standar semua pesan antar-agen (SCHEMAS §7).

Aturan: worker dilarang mengirim data di luar envelope; Blackboard Keeper
menolak envelope tak valid dan membalik NACK berisi alasan validasi.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from core.ids import now_iso, ulid


class Envelope(BaseModel):
    """Amplop pesan antar-agen; kolom `trace` = rantai msg_id untuk auditabilitas."""

    msg_id: str = Field(default_factory=ulid)
    ts: str = Field(default_factory=now_iso)
    sender: str
    kind: str  # task_assign|task_result|delta|escalation|verdict|proposal|nack|steering
    body: dict[str, Any]
    mission_id: str | None = None
    trace: list[str] = Field(default_factory=list)

    def child(self, sender: str, kind: str, body: dict[str, Any]) -> Envelope:
        """Buat envelope balasan yang mewarisi rantai trace (audit chain)."""
        return Envelope(
            sender=sender,
            kind=kind,
            body=body,
            mission_id=self.mission_id,
            trace=[*self.trace, self.msg_id],
        )


class Nack(BaseModel):
    """Penolakan dari Keeper berisi alasan validasi."""

    reason: str
    original_msg_id: str
    detail: str | None = None
