"""author — pipeline auto-authoring SKILL.md dari SkillProposal terbukti
(ARCHITECTURE §6.9): validasi nama -> quality gate -> dedup embedding ->
tulis skills/_auto/<name>/SKILL.md -> sinkron registry -> event.
"""

from __future__ import annotations

import asyncio
import logging
import re

import yaml

import core.paths as paths
from core.config_loader import Settings
from core.contracts import SkillProposal, SkillStatus
from core.skills.matcher import SkillMatcher
from core.skills.registry import SkillRegistry
from core.state.events_repo import EventsRepo

logger = logging.getLogger("mais.skills")

_KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_NAME_MAX = 64  # SCHEMAS §11: kebab-case <= 64 char
_MIN_BODY_CHARS = 200  # quality gate panjang body (spec W1-f)
_WHEN_TO_USE_CHARS = 160  # ringkasan when_to_use dari body
_DESC_CHARS = 200  # ringkasan description dari body
_WS_RE = re.compile(r"\s+")


def _collapse(text: str) -> str:
    """Ratakan whitespace + buang penanda markdown agar ringkasan bersih."""
    cleaned = re.sub(r"[#*_`>\-]+", " ", text)
    return _WS_RE.sub(" ", cleaned).strip()


class SkillAuthor:
    """Menulis skill baru di skills/_auto/ setelah lolos gerbang."""

    def __init__(
        self,
        settings: Settings,
        registry: SkillRegistry,
        matcher: SkillMatcher,
        events: EventsRepo,
    ) -> None:
        self.settings = settings
        self.registry = registry
        self.matcher = matcher
        self.events = events

    async def author(self, proposal: SkillProposal) -> dict:
        """Pipeline authoring; return {status: draft|rejected, ...}.

        rejected bila: nama bukan kebab-case <= 64 / sudah terdaftar,
        body < 200 karakter (quality gate), atau cosine >= dedup_cosine
        terhadap skill aktif (duplikat).
        """
        name = proposal.draft_name
        body = proposal.draft_body_md

        if len(name) > _NAME_MAX or _KEBAB_RE.fullmatch(name) is None:
            return await self._reject(
                name, f"nama {name!r} tidak valid (wajib kebab-case <= {_NAME_MAX})"
            )
        if self.registry.get(name) is not None:
            return await self._reject(name, f"nama {name!r} sudah terdaftar di registry")

        if self.settings.skills.authoring.quality_gate and len(body.strip()) < _MIN_BODY_CHARS:
            return await self._reject(name, "body terlalu pendek")

        hits = await self.matcher.match(f"{name} — {body[:500]}")
        if hits and hits[0][1] >= self.settings.skills.dedup_cosine:
            dup_name, cos = hits[0]
            return await self._reject(
                name, f"duplikat {dup_name}", {"cosine": round(cos, 4)}
            )

        summary = _collapse(body)
        x_mais: dict = {"category": proposal.node_type or "general"}
        if proposal.node_type:
            x_mais["applies_to_nodes"] = [proposal.node_type]
        frontmatter = {
            "name": name,
            "version": "0.1.0",
            "license": "MIT",
            "when_to_use": summary[:_WHEN_TO_USE_CHARS],
            "description": summary[:_DESC_CHARS],
            "tools": [],
            "x-mais": x_mais,
        }
        text = (
            "---\n"
            + yaml.safe_dump(frontmatter, allow_unicode=True, sort_keys=False, width=100)
            + "---\n\n"
            + f"# {name}\n\n"
            + body.strip()
            + "\n"
        )
        auto_dir = self.settings.skills.auto_dir.rstrip("/")
        rel = f"{auto_dir}/{name}/SKILL.md"
        target = paths.resolve_write(rel)
        paths.atomic_write_text(target, text)

        await asyncio.to_thread(self.registry.scan)
        self.registry.mark_status(name, SkillStatus.DRAFT)
        await self.events.alog("skill_authored", "info", {"name": name, "path": rel})
        logger.info("skill authored: %s -> %s", name, rel)
        return {"status": "draft", "name": name, "path": rel}

    def mark_active(self, name: str) -> None:
        """Promosikan skill draft -> active (setelah regress-test PASS)."""
        self.registry.mark_status(name, SkillStatus.ACTIVE)
        self.events.log("skill_activated", "info", {"name": name})

    # ------------------------------------------------------------ internal

    async def _reject(self, name: str, reason: str, extra: dict | None = None) -> dict:
        """Catat event skill_rejected (warn) + susun hasil rejected."""
        payload = {"name": name, "reason": reason, **(extra or {})}
        await self.events.alog("skill_rejected", "warn", payload)
        logger.warning("skill rejected: %s (%s)", name, reason)
        return {"status": "rejected", "reason": reason, **(extra or {})}
