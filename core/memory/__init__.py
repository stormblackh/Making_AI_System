"""memory — 3-layer self-evolving memory: embedder, vectors, episodic (ARCH §6.9).

Pintu masuk memori MAIS:
  - Embedder       : embedding NIM primary + fallback hashing (E-MEM-04)
  - VectorStore    : simpan/cari vektor cosine di DB utama (namespace per model)
  - EpisodicMemory : tulis/cari/decay episode memori (E-MEM-01)

Layer working-context & semantic-cache (cache.py) menyusul di Wave 2.
"""

from core.memory.embedder import HASHING_NAMESPACE, Embedder
from core.memory.episodic import EpisodicMemory
from core.memory.vectors import VectorStore

__all__ = [
    "HASHING_NAMESPACE",
    "Embedder",
    "EpisodicMemory",
    "VectorStore",
]
