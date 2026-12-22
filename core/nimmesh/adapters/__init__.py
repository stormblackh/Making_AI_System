"""adapters — lapisan HTTP murni ke NIM (chat SSE + embeddings)."""

from __future__ import annotations

from core.nimmesh.adapters.chat import HttpCallError, chat_completion
from core.nimmesh.adapters.embeddings import embed_texts

__all__ = ["HttpCallError", "chat_completion", "embed_texts"]
