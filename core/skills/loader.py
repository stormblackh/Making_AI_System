"""loader — Dynamic Skill Loader dengan progressive disclosure 3 tingkat
(ARCHITECTURE §6.9): T0 index ringkas, T1 ringkasan + when_to_use terpotong,
T2 isi penuh, plus build_injection prompt worker (budget token-aware).
"""

from __future__ import annotations

import logging

from core.config_loader import Settings
from core.skills.registry import SkillRegistry

logger = logging.getLogger("mais.skills")

# Aproksimasi budget injeksi (spec W1-f): 1 token ~ 4 karakter, maksimum 15%
# dari worker_prompt_max_tokens. Konstanta teknis murni, bukan tuning runtime.
_CHARS_PER_TOKEN = 4
_INJECT_TOKEN_BUDGET = 0.15
_T1_DEFAULT_MAX_CHARS = 1200


class SkillLoader:
    """Pembaca skill bertingkat; sumber data = SkillRegistry (single writer)."""

    def __init__(self, settings: Settings, registry: SkillRegistry) -> None:
        self.settings = settings
        self.registry = registry

    # -------------------------------------------------------------- tingkat

    def t0(self) -> list[dict]:
        """T0: index ringkas seluruh skill status active -> [{name, description}]."""
        return [
            {"name": row["name"], "description": row["description"]}
            for row in self.registry.all(status="active")
        ]

    def t1(self, name: str, *, max_chars: int | None = None) -> str:
        """T1: when_to_use + body dipotong max_chars (default 1200)."""
        limit = _T1_DEFAULT_MAX_CHARS if max_chars is None else max_chars
        text = self.registry.read_skill_md(name)
        if text is None:
            logger.warning("T1 skill %s: file tidak terbaca", name)
            return ""
        try:
            fm, body = self.registry.split_skill_md(text)
        except ValueError as e:
            logger.warning("T1 skill %s: %s", name, e)
            return ""
        snippet = f"{fm.when_to_use}\n\n{body}".strip()
        return snippet[:limit]

    def t2(self, name: str) -> str:
        """T2: isi penuh SKILL.md (frontmatter + body)."""
        text = self.registry.read_skill_md(name)
        return text if text is not None else ""

    # ------------------------------------------------------------ injeksi

    def build_injection(self, skill_names: list[str], *, max_skills: int | None = None) -> str:
        """Gabung blok T1 maksimal inject_max_per_task skill (param menimpa).

        Total dipotong agar <= 15% worker_prompt_max_tokens (aproks 1 token ~ 4
        karakter). Return "" bila tidak ada skill/semua kosong.
        """
        cap = self.settings.skills.inject_max_per_task if max_skills is None else max_skills
        budget = int(
            self.settings.nim.limits.worker_prompt_max_tokens
            * _INJECT_TOKEN_BUDGET
            * _CHARS_PER_TOKEN
        )
        blocks: list[str] = []
        total = 0
        for name in list(skill_names)[: max(cap, 0)]:
            snippet = self.t1(name)
            if not snippet:
                continue
            block = f"### Skill: {name}\n{snippet}"
            if total + len(block) + 1 > budget:
                if not blocks:
                    blocks.append(block[:budget])
                    total = budget
                break
            blocks.append(block)
            total += len(block) + 1
        return "\n".join(blocks)
