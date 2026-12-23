"""health_check — auto-discovery model NIM + status breaker & key pool
(ARCHITECTURE §6.7 "Auto-Discovery & Health Check", E-API-06).

Probe membandingkan manifest `GET /models` dengan UNION model yang dibutuhkan
sistem (semua chain settings.models.* + primary/fallback agent_model_map).
Slug runner non-NIM ("local:*", "pollinations:*") dibuang dari union karena
tidak pernah muncul di manifest NIM — menagihnya akan selalu false-alarm.

Model hilang dari manifest (deprecated, E-API-06):
  - model_health.present_in_manifest=0 + last_probe_at diperbarui;
  - event `model_deprecated` (warn) dengan fallback pertama chain-nya.
Model ada → present_in_manifest=1 (baris dibuat bila belum ada; breaker dan
err_rate milik CircuitBreaker TIDAK disentuh).

`ok` = tidak ada model hilang DAN tidak ada key dead DAN probe sukses.
Breaker OPEN tidak menurunkan `ok` (itu kondisi sementara yang ditangani
fallback chain), hanya dilaporkan di `breaker_open`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from core.ids import now_iso

if TYPE_CHECKING:
    from core.config_loader import Settings
    from core.nimmesh import NimEngine
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

# Slug runner non-NIM — dibuang dari union model yang dicek ke manifest.
_NON_NIM_PREFIXES = ("local:", "pollinations:")

# Field ModelsCfg yang berupa chain model (list[str]) — sisanya (blender,
# edge_tts, pollinations_params) adalah parameter, bukan model.
_ROLE_FIELDS = (
    "orchestrator",
    "worker",
    "coder",
    "critic_code",
    "vision",
    "router",
    "summarizer",
    "embed",
    "asset_2d",
    "asset_3d",
    "asset_video",
    "asset_audio",
)


class HealthReport(BaseModel):
    """Hasil satu probe kesehatan (kontrak di batas modul — pydantic)."""

    ok: bool
    checked_at: str
    models_present: list[str] = Field(default_factory=list)
    models_missing: list[str] = Field(default_factory=list)
    breaker_open: list[str] = Field(default_factory=list)
    dead_keys: int = 0
    probe_error: str | None = None


class HealthCheck:
    """Probe berkala manifest model NIM + agregasi status DB (key/breaker)."""

    def __init__(
        self, settings: Settings, db: Database, events: EventsRepo, engine: NimEngine
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.engine = engine

    # ------------------------------------------------------------- internal

    def _chains(self) -> dict[str, list[str]]:
        """Chain model per sumber (role settings.models + agent_model_map)."""
        chains: dict[str, list[str]] = {}
        for role in _ROLE_FIELDS:
            chains[f"role:{role}"] = list(getattr(self.settings.models, role))
        for agent_id, entry in self.settings.agent_model_map.items():
            chains[f"agent:{agent_id}"] = [entry.primary, *entry.fallback]
        return chains

    def _required_models(self, chains: dict[str, list[str]]) -> list[str]:
        """Union model NIM yang dibutuhkan (urutan stabil, slug non-NIM dibuang)."""
        required: list[str] = []
        seen: set[str] = set()
        for chain in chains.values():
            for model in chain:
                if model.startswith(_NON_NIM_PREFIXES) or model in seen:
                    continue
                seen.add(model)
                required.append(model)
        return required

    @staticmethod
    def _first_fallback(model: str, chains: dict[str, list[str]]) -> str:
        """Model berikutnya dalam chain pertama yang menyediakan suksesor."""
        for chain in chains.values():
            if model in chain:
                idx = chain.index(model)
                if idx + 1 < len(chain):
                    return chain[idx + 1]
        return ""

    async def _upsert_health(self, model: str, *, present_in_manifest: int) -> None:
        """Catat hasil manifest ke model_health tanpa menimpa state breaker."""
        await self.db.aexecute(
            "INSERT INTO model_health(model, breaker, present_in_manifest, last_probe_at)"
            " VALUES(?,'closed',?,?)"
            " ON CONFLICT(model) DO UPDATE SET"
            " present_in_manifest=excluded.present_in_manifest,"
            " last_probe_at=excluded.last_probe_at",
            (model, present_in_manifest, now_iso()),
        )

    # ------------------------------------------------------------- API publik

    async def probe(self) -> HealthReport:
        """Bandingkan manifest NIM dengan kebutuhan model sistem.

        Probe gagal total (jaringan/HTTP) → event `probe_failed` (error) +
        laporan ok=False dengan probe_error; state DB tidak diubah.
        """
        checked_at = now_iso()
        chains = self._chains()
        required = self._required_models(chains)
        try:
            manifest = set(await self.engine.list_models())
        except Exception as exc:  # noqa: BLE001 — probe gagal, jangan crash caller
            await self.events.alog("probe_failed", "error", {"error": str(exc)})
            return HealthReport(ok=False, checked_at=checked_at, probe_error=str(exc))

        present = [m for m in required if m in manifest]
        missing = [m for m in required if m not in manifest]
        for model in missing:
            await self._upsert_health(model, present_in_manifest=0)
            await self.events.alog(
                "model_deprecated",
                "warn",
                {"model": model, "fallback": self._first_fallback(model, chains)},
            )
        for model in present:
            await self._upsert_health(model, present_in_manifest=1)

        breaker_rows = await self.db.aquery_all(
            "SELECT model FROM model_health WHERE breaker != 'closed' ORDER BY model ASC"
        )
        dead_row = await self.db.aquery_one(
            "SELECT COUNT(*) AS n FROM key_pool_state WHERE status='dead'"
        )
        dead_keys = int(dead_row["n"]) if dead_row else 0
        return HealthReport(
            ok=not missing and dead_keys == 0,
            checked_at=checked_at,
            models_present=present,
            models_missing=missing,
            breaker_open=[str(row["model"]) for row in breaker_rows],
            dead_keys=dead_keys,
        )
