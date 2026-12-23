"""matcher — pencocokan teks task dengan skill aktif lewat embedding cosine.

Teks skill = "name — description — when_to_use" (frontmatter saja; body dibaca
on-demand hanya untuk x-mais.applies_to_nodes). Vektor skill di-cache in-process
dan dikunci namespace embedder (anti-drift E-MEM-04): bila model embed berubah,
cache di-embed ulang supaya query dan skill selalu satu ruang vektor.
"""

from __future__ import annotations

import logging

import numpy as np

from core.config_loader import Settings
from core.memory.embedder import Embedder
from core.skills.registry import SkillRegistry

logger = logging.getLogger("mais.skills")

# Boost cosine bila node_type task ada di x-mais.applies_to_nodes (spec W1-f).
_NODE_MATCH_BOOST = 0.05

# Cache per skill: name -> (namespace, vec, applies_to_nodes)
_Entry = tuple[str, list[float], list[str]]


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine manual numpy; vektor nol -> 0.0 (aman dari div-0)."""
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


class SkillMatcher:
    """Ranking skill aktif untuk sebuah teks task (query)."""

    def __init__(self, settings: Settings, registry: SkillRegistry, embedder: Embedder) -> None:
        self.settings = settings
        self.registry = registry
        self.embedder = embedder
        self._cache: dict[str, _Entry] = {}

    async def match(
        self,
        query_text: str,
        *,
        node_type: str | None = None,
        k: int | None = None,
        min_cos: float | None = None,
    ) -> list[tuple[str, float]]:
        """Kembalikan [(name, cosine)] skill aktif paling mirip query.

        - kandidat: seluruh skill status active di registry;
        - filter cosine >= match_cosine_min (param menimpa), urut menurun;
        - node_type diberikan -> +_NODE_MATCH_BOOST untuk skill yang
          applies_to_nodes memuat node_type (sebelum filter/urut);
        - k default = inject_max_per_task.
        """
        top_k = self.settings.skills.inject_max_per_task if k is None else k
        floor = self.settings.skills.match_cosine_min if min_cos is None else min_cos

        query_vec = await self.embedder.embed_query(query_text)
        query_ns = self.embedder.last_namespace

        rows = self.registry.all(status="active")
        entries: dict[str, _Entry] = {}
        pending: list[tuple[str, str, list[str]]] = []  # (name, text, nodes)
        for row in rows:
            name = row["name"]
            cached = self._cache.get(name)
            if cached is not None and cached[0] == query_ns:
                entries[name] = cached
                continue
            text, nodes = self._skill_text(row)
            pending.append((name, text, nodes))

        if pending:
            vecs = await self.embedder.embed_passages([t for _, t, _ in pending])
            passage_ns = self.embedder.last_namespace
            if passage_ns != query_ns:
                # Anti-drift: ruang embedding berganti saat embed passage
                # (mis. fallback hashing) -> ulangi query agar se-namespace.
                query_vec = await self.embedder.embed_query(query_text)
                query_ns = self.embedder.last_namespace
            for (name, _text, nodes), vec in zip(pending, vecs, strict=True):
                entry: _Entry = (passage_ns, [float(x) for x in vec], nodes)
                self._cache[name] = entry
                entries[name] = entry

        qvec = np.asarray(query_vec, dtype=np.float64)
        scored: list[tuple[str, float]] = []
        for name, (_ns, vec, nodes) in entries.items():
            cos = _cosine(qvec, np.asarray(vec, dtype=np.float64))
            if node_type is not None and node_type in nodes:
                cos += _NODE_MATCH_BOOST
            if cos >= floor:
                scored.append((name, cos))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[: max(top_k, 0)]

    # ------------------------------------------------------------ internal

    def _skill_text(self, row: dict) -> tuple[str, list[str]]:
        """Teks representatif skill + applies_to_nodes (baca file bila ada)."""
        name = row["name"]
        when_to_use = ""
        nodes: list[str] = []
        text = self.registry.read_skill_md(name)
        if text is not None:
            try:
                fm, _body = self.registry.split_skill_md(text)
                when_to_use = fm.when_to_use
                if fm.x_mais is not None:
                    nodes = list(fm.x_mais.applies_to_nodes)
            except ValueError as e:
                logger.warning("match skill %s: frontmatter rusak (%s)", name, e)
        return f"{name} — {row['description']} — {when_to_use}", nodes
