"""topic_control — kontrol drift topik terhadap scope misi (bukan keamanan).

Skor relevansi = cosine-overlap set token kata kunci sederhana antara teks
dan konteks misi (tokenisasi lowercase + stopword ringan Indonesia+Inggris,
pure-python set math, tanpa numpy). Relevansi di bawah ``relevance_floor``
hanya menandai ``flagged`` — BUKAN ``blocked`` — karena ini kontrol kualitas
arah pembicaraan, bukan guardrail keamanan (EDGE_CASES §8, Fase 8).

Catatan semantik ``GuardVerdict.score``: pada modul ini skor = RELEVANSI
(0 = tidak nyambung sama sekali, 1 = sangat nyambung) — berkebalikan dengan
detektor injection/safety yang memakai skor risiko.
"""

from __future__ import annotations

import re
from typing import ClassVar

from core.config_loader import Settings
from core.guardrails.prompt_injection_detector import GuardVerdict


class TopicController:
    """Deteksi drift topik via overlap kata kunci dengan konteks misi."""

    # Stopword ringan Indonesia + Inggris (kata fungsi yang tidak membawa
    # makna topik). Dipakai sebagai konstanta kelas supaya mudah diperluas.
    STOPWORDS: ClassVar[frozenset[str]] = frozenset({
        # Indonesia
        "yang", "dan", "atau", "di", "ke", "dari", "untuk", "pada", "dengan",
        "ini", "itu", "adalah", "akan", "tidak", "bisa", "dapat", "kita",
        "saya", "kamu", "mereka", "dia", "ada", "apa", "bagaimana", "juga",
        "sudah", "belum", "agar", "supaya", "oleh", "sebuah", "para", "kah",
        "nya", "saja", "bila", "jika", "maka", "serta", "ataupun", "yaitu",
        "seperti", "antara", "setelah", "sebelum", "saat", "ketika", "dulu",
        # Inggris
        "the", "a", "an", "of", "for", "and", "or", "to", "in", "on", "with",
        "is", "are", "be", "this", "that", "these", "those", "it", "as", "at",
        "by", "from", "will", "can", "do", "does", "did", "not", "but", "if",
        "then", "than", "so", "we", "you", "they", "i", "he", "she", "our",
        "your", "their", "about", "into", "over", "after", "before", "when",
        "what", "how", "which", "who", "there", "here", "please", "also",
    })
    # Panjang token minimum agar dianggap kata kunci.
    MIN_TOKEN_LEN: ClassVar[int] = 3
    _TOKEN_RE: ClassVar[re.Pattern[str]] = re.compile(r"[a-z0-9]+")

    def __init__(self, settings: Settings) -> None:
        self._cfg = settings.guardrails

    async def check_drift(self, text: str, mission_context: str) -> GuardVerdict:
        """Bandingkan arah ``text`` dengan ``mission_context``; flag bila drift."""
        cfg = self._cfg.topic_control
        if not self._cfg.enabled or not cfg.enabled:
            return GuardVerdict()
        if not text.strip() or not (mission_context or "").strip():
            # Tidak ada yang bisa dibandingkan -> anggap relevan (vakuus).
            return GuardVerdict(score=1.0)

        text_tokens = self._keywords(text)
        ctx_tokens = self._keywords(mission_context)
        if not text_tokens or not ctx_tokens:
            return GuardVerdict(score=1.0)

        # Cosine untuk set: |A ∩ B| / sqrt(|A| * |B|).
        inter = len(text_tokens & ctx_tokens)
        relevance = inter / (len(text_tokens) ** 0.5 * len(ctx_tokens) ** 0.5)
        relevance = round(min(1.0, relevance), 4)

        drifted = relevance < cfg.relevance_floor
        return GuardVerdict(
            blocked=False,  # kontrol drift tidak pernah memblokir
            flagged=drifted,
            score=relevance,
            reasons=(
                [f"relevansi {relevance:.2f} di bawah floor {cfg.relevance_floor} "
                 f"(hanya {inter} kata kunci bersama)"]
                if drifted else []
            ),
            category="topic_drift" if drifted else None,
        )

    def _keywords(self, text: str) -> set[str]:
        """Tokenisasi lowercase + buang stopword + token terlalu pendek."""
        return {
            tok
            for tok in self._TOKEN_RE.findall(text.lower())
            if len(tok) >= self.MIN_TOKEN_LEN and tok not in self.STOPWORDS
        }
