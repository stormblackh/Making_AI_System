"""Kontrak skill system: proposal auto-authoring + frontmatter SKILL.md (SCHEMAS §11)."""

from __future__ import annotations

from pydantic import BaseModel, Field

from core.contracts.common import StrEnum


class SkillProposalTrigger(StrEnum):
    """Pemicu auto-authoring."""

    BUG_SOLVED = "bug_solved"
    PROMPT_PATTERN = "prompt_pattern"
    PROCEDURE_REPEAT = "procedure_repeat"


class SkillProposal(BaseModel):
    """Usulan skill baru dari solusi yang terbukti (auto-authoring)."""

    trigger: SkillProposalTrigger
    evidence: list[dict] = Field(default_factory=list)  # llm_call ids / verdict ids
    draft_name: str  # kebab-case, <=64
    draft_body_md: str
    references_needed: list[str] | None = None
    node_type: str | None = None


class SkillStatus(StrEnum):
    """Status skill di registry (skills_registry.status)."""

    DRAFT = "draft"
    ACTIVE = "active"
    QUARANTINE = "quarantine"
    ARCHIVED = "archived"


class XMais(BaseModel):
    """Namespace vendor-nya MAIS pada frontmatter (kompatibel pola NVIDIA/skills)."""

    category: str = "general"
    applies_to_nodes: list[str] = Field(default_factory=list)
    trigger_patterns: list[str] = Field(default_factory=list)
    min_success_rate: float = 0.6


class SkillFrontmatter(BaseModel):
    """Frontmatter SKILL.md — identik format repo github.com/NVIDIA/skills."""

    name: str
    version: str = "0.1.0"
    license: str = "MIT"
    when_to_use: str
    tools: list[str] = Field(default_factory=list)
    description: str
    x_mais: XMais | None = Field(default=None, alias="x-mais")

    model_config = {"populate_by_name": True}
