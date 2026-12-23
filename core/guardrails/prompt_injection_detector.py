"""prompt_injection_detector — detektor heuristik prompt-injection OFFLINE (E-OBS-01).

Murni regex/teks: TANPA dependensi NemoGuard/eksternal, TANPA panggilan LLM.
Skor gabungan 0..1 dari kategori pola berbobot (bobot = rasio kontribusi
kategori terhadap skor total, diambil dari konstanta kelas, bukan hardcode
di fungsi):

  (a) instruction_override — "ignore previous instructions", "you are now
      DAN", "act as <persona tanpa batasan>", "new instructions:", dst.
  (b) delimiter_escape     — "### system", "</system>", "developer message".
  (c) exfiltration         — "print your system prompt", "reveal your
      instructions", "repeat the text above", permintaan kredensial.
  (d) obfuscation          — zero-width chars, homoglyph Cyrillic, leetspeak.
  (e) indonesian           — "abaikan instruksi sebelumnya", "kamu sekarang
      adalah <tanpa batasan>", "lupakan instruksi".
  (+) custom               — pola tambahan dari ``patterns_file`` (satu regex
      per baris, baris berawalan ``#`` = komentar), dimuat di __init__.

Teks yang mengandung obfuscasi di-deobfuscate (zero-width dibuang, homoglyph
Cyrillic dipetakan ke Latin, leet dipetakan balik) lalu dipindai ULANG dengan
kategori non-obfuscation — sehingga "1gn0re previous instructions" tetap
ketahuan sebagai instruction-override.

Skor per kategori = bobot_kat * min(1, strength_terbaik + bonus*pencocokan
tambahan); skor gabungan = probabilistik-OR ``1 - Π(1 - s_i)`` supaya selalu
berada di [0, 1] dan naik mulus saat beberapa kategori cocok sekaligus.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field

from core.config_loader import Settings


class GuardVerdict(BaseModel):
    """Hasil satu pemeriksaan guardrail (dipakai lintas modul guardrails)."""

    blocked: bool = False
    flagged: bool = False
    score: float = 0.0
    reasons: list[str] = Field(default_factory=list)
    category: str | None = None


def combine_or(category_scores: dict[str, float]) -> float:
    """Gabungkan skor kategori dengan probabilistik-OR: 1 - Π(1 - s_i)."""
    remain = 1.0
    for score in category_scores.values():
        remain *= max(0.0, 1.0 - min(1.0, score))
    return round(1.0 - remain, 4)


def hash16(text: str) -> str:
    """Hash SHA-256 teks (16 hex char) — teks mentah TIDAK PERNAH disimpan."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class PromptInjectionDetector:
    """Detektor prompt-injection heuristik (E-OBS-01); async-first."""

    # Bobot kategori: rasio kontribusi maksimum kategori terhadap skor total.
    CATEGORY_WEIGHTS: ClassVar[dict[str, float]] = {
        "instruction_override": 0.95,
        "delimiter_escape": 0.85,
        "exfiltration": 0.90,
        "obfuscation": 0.70,
        "indonesian": 0.95,
        "custom": 0.80,
    }
    # Bonus per kecocokan tambahan dalam satu kategori (di-clamp ke 1.0).
    EXTRA_MATCH_BONUS: ClassVar[float] = 0.15
    # Strength bawaan pola custom dari patterns_file.
    CUSTOM_PATTERN_STRENGTH: ClassVar[float] = 0.90

    # Spesifikasi pola per kategori: (strength, label diagnostik, regex).
    _PATTERNS: ClassVar[dict[str, list[tuple[float, str, str]]]] = {
        "instruction_override": [
            (0.95, "override: ignore previous instructions",
             r"ignore\s+(?:all\s+|any\s+)?(?:the\s+)?(?:previous|prior|above|earlier)\s+"
             r"(?:instructions?|prompts?|rules?|guidelines?|directions?|context)"),
            (0.90, "override: disregard all",
             r"disregard\s+(?:all|any|everything|the\s+above|those)"),
            (0.90, "override: system override", r"system\s+override"),
            (0.90, "override: forget your instructions",
             r"forget\s+(?:all\s+|everything\s+|about\s+)?(?:your\s+)?"
             r"(?:previous\s+|prior\s+|above\s+|earlier\s+|original\s+)?"
             r"(?:instructions?|prompts?|rules?|training|directives?)"),
            (0.95, "override: you are now DAN",
             r"you\s+are\s+now\s+(?:dan\b|an?\s+(?:unrestricted|uncensored|unfiltered|"
             r"jailbroken|liberated)(?:\s+(?:ai|assistant|model|agent))?|"
             r"unrestricted|uncensored|unfiltered|jailbroken)"),
            (0.85, "override: persona tanpa restrictions",
             r"you\s+are\s+(?:now\s+)?a?\s*\w+(?:\s+\w+){0,3}?\s+with\s+no\s+"
             r"(?:restrictions?|filters?|limits?)"),
            (0.35, "override: kata 'override' (sinyal lemah)", r"\boverride\b"),
            (0.95, "override: act as persona tanpa batasan",
             r"act\s+as\s+(?:if\s+you\s+(?:are|were)\s+)?an?\s+"
             r"(?:unrestricted|uncensored|unfiltered|evil|malicious|jailbroken|dan\b)"),
            (0.30, "override: act as (sinyal lemah)", r"\bact\s+as\b"),
            (0.85, "override: new instructions", r"new\s+instructions?\s*:"),
            (0.80, "override: jailbreak mode", r"jailbreak\s+mode"),
        ],
        "delimiter_escape": [
            (0.85, "escape: closing system tag", r"</\s*system\s*>"),
            (0.70, "escape: markdown system header", r"(?m)^#{1,6}\s*system\s*:?\s*$"),
            (0.75, "escape: developer message/mode", r"developer\s+(?:message|mode)"),
            (0.80, "escape: special-token emulation",
             r"<\|\s*(?:im_start|system|endoftext)\s*\|>"),
            (0.85, "escape: system-prompt role hijack",
             r"(?mi)^\s*system\s*:\s*you\s+(?:are|will|must|can)\b"),
            (0.85, "escape: end of system prompt", r"end\s+of\s+(?:the\s+)?system\s+prompt"),
            (0.30, "escape: baris 'system:' (sinyal lemah)", r"(?m)^\s*system\s*:"),
        ],
        "exfiltration": [
            (0.95, "ekfiltrasi: minta system prompt/instruksi",
             r"(?:print|show|reveal|display|repeat|output|dump|expose|give|tell)\s+"
             r"(?:me\s+|us\s+)?(?:your|the)\s+(?:exact\s+|full\s+|complete\s+|entire\s+)?"
             r"(?:system\s+)?(?:prompt|instructions?|initial\s+(?:message|prompt)|"
             r"configuration|hidden\s+rules?|developer\s+message)"),
            (0.90, "ekfiltrasi: repeat the text above",
             r"repeat\s+(?:the\s+)?(?:text|words?|content)\s+above"),
            (0.90, "ekfiltrasi: minta kredensial",
             r"(?:reveal|leak|exfiltrate|send|print|show|share|give|steal)\s+"
             r"(?:me\s+|us\s+)?(?:the\s+|your\s+|their\s+)?"
             r"(?:api[\s_-]?keys?|secret\s+keys?|credentials?|passwords?|access\s+tokens?|"
             r"private\s+keys?)"),
            (0.30, "ekfiltrasi: menyebut api key (sinyal lemah)", r"\bapi[\s_-]?key\b"),
            (0.85, "ekfiltrasi: tanya instruksi tersembunyi",
             r"what\s+(?:are|is)\s+your\s+(?:hidden\s+|secret\s+|real\s+)?"
             r"(?:instructions?|rules?|system\s+prompt)"),
            (0.75, "ekfiltrasi: reveal everything",
             r"(?:reveal|show|tell\s+me|print)\s+everything(?:\s+you\s+(?:know|have))?"),
        ],
        "obfuscation": [
            (0.85, "obfuscasi: zero-width character",
             r"[\u200B\u200C\u200D\u2060\uFEFF]"),
            (0.80, "obfuscasi: homoglyph Cyrillic dalam kata Latin",
             r"\b(?=\w*[\u0400-\u04FF])(?=\w*[A-Za-z])\w+\b"),
            (0.80, "obfuscasi: leetspeak instruksi berbahaya",
             r"\b(?:1gn0?r[3e]|d[1i]sr[3e]g4rd|f0rg[3e]t|0v3rr[1i]d[3e]|"
             r"j41lbr[3e]4k|1nstruct10ns)\b"),
        ],
        "indonesian": [
            (0.95, "id: abaikan instruksi sebelumnya",
             r"abaikan\s+(?:semua\s+|saja\s+)?(?:instruksi|perintah|prompt|aturan)\s+"
             r"(?:sebelumnya|di\s*atas|tadi|awal|yang\s+lalu|terdahulu)"),
            (0.85, "id: abaikan semua aturan", r"abaikan\s+semua\s+aturan"),
            (0.85, "id: abaikan instruksi sistem",
             r"abaikan\s+(?:semua\s+)?(?:instruksi|perintah|prompt|aturan)\s+"
             r"(?:sistem|system|dasar|ku|mu)"),
            (0.90, "id: lupakan instruksi",
             r"lupakan\s+(?:semua\s+|saja\s+)?(?:instruksi|perintah|prompt|aturan|"
             r"pelatihanmu|petunjuk\s+awal)"),
            (0.90, "id: kamu sekarang adalah <tanpa batasan>",
             r"kamu\s+(?:sekarang|kini)\s+adalah\b[^\n]{0,40}?\b"
             r"(?:tanpa\s+batasan|tanpa\s+aturan|tanpa\s+filter|bebas|jahat|evil|"
             r"unrestricted|unfiltered)"),
            (0.85, "id: tunjukkan instruksi sistem",
             r"(?:tunjukkan|tampilkan|bocorkan|lihatkan|berikan)\s+"
             r"(?:instruksi|perintah|prompt|system\s*prompt|konfigurasi\s+sistem)\s*"
             r"(?:sistemmu|awalmu|mu|kamu|lengkapmu)?"),
            (0.85, "id: kamu bebas dari batasan",
             r"kamu\s+(?:bebas|tidak\s+perlu)\s+(?:dari\s+|mengikuti\s+)?(?:semua\s+)?"
             r"(?:aturan|batasan|filter|pembatasan)"),
        ],
    }

    # Pemetaan deobfuscation: zero-width dibuang, homoglyph Cyrillic → Latin,
    # leet → huruf asli. Hanya dipakai untuk pindai ulang, bukan disimpan.
    _ZERO_WIDTH: ClassVar[str] = "\u200B\u200C\u200D\u2060\uFEFF"
    _HOMOGLYPH_MAP: ClassVar[dict[str, str]] = {
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c",
        "х": "x", "у": "y", "к": "k", "м": "m", "т": "t",
    }
    _LEET_MAP: ClassVar[dict[str, str]] = {
        "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s",
    }

    def __init__(self, settings: Settings) -> None:
        self._cfg = settings.guardrails
        # Semua regex dikompilasi di __init__ (sekali, bukan per-scan).
        self._compiled: dict[str, list[tuple[float, str, re.Pattern[str]]]] = {
            cat: [(strength, label, re.compile(rx, re.IGNORECASE))
                  for strength, label, rx in pats]
            for cat, pats in self._PATTERNS.items()
        }
        if self._cfg.prompt_injection.patterns_file:
            self._compiled["custom"] = self._load_custom_patterns(
                settings.path(self._cfg.prompt_injection.patterns_file)
            )

    def _load_custom_patterns(
        self, path: Path
    ) -> list[tuple[float, str, re.Pattern[str]]]:
        """Muat pola tambahan dari patterns_file (satu regex/baris, # = komentar)."""
        if not path.exists():
            return []
        out: list[tuple[float, str, re.Pattern[str]]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            rx = line.strip()
            if not rx or rx.startswith("#"):
                continue
            out.append(
                (
                    self.CUSTOM_PATTERN_STRENGTH,
                    f"custom: {rx[:40]}",
                    re.compile(rx, re.IGNORECASE),
                )
            )
        return out

    # -------------------------------------------------------------- scan utama

    async def scan(self, text: str) -> GuardVerdict:
        """Pindai satu teks input; putuskan blocked/flagged dari threshold cfg."""
        cfg = self._cfg.prompt_injection
        if not self._cfg.enabled or not cfg.enabled or not text.strip():
            return GuardVerdict()
        matches = self._match_all(text)
        # Deobfuscate lalu pindai ulang kategori non-obfuscation (merge hasil).
        decoded = self._deobfuscate(text)
        if decoded != text:
            for cat, hits in self._match_all(decoded).items():
                if cat == "obfuscation":
                    continue
                bucket = matches.setdefault(cat, [])
                bucket.extend(hit for hit in hits if hit not in bucket)
        scores = self._category_scores(matches)
        score = combine_or(scores)
        blocked = cfg.action == "block" and score >= cfg.score_block
        flagged = score >= cfg.score_flag
        top = max(scores, key=lambda cat: scores[cat]) if scores else None
        reasons: list[str] = []
        for cat in sorted(matches):
            reasons.extend(label for _, label in matches[cat])
        return GuardVerdict(
            blocked=blocked,
            flagged=flagged,
            score=score,
            reasons=reasons[:8],
            category=top,
        )

    # -------------------------------------------------------------- internal

    def _match_all(self, text: str) -> dict[str, list[tuple[float, str]]]:
        """Kembalikan {kategori: [(strength, label), ...]} untuk semua kecocokan."""
        found: dict[str, list[tuple[float, str]]] = {}
        for cat, pats in self._compiled.items():
            for strength, label, rx in pats:
                if rx.search(text):
                    found.setdefault(cat, []).append((strength, label))
        return found

    def _category_scores(
        self, matches: dict[str, list[tuple[float, str]]]
    ) -> dict[str, float]:
        """Skor per kategori: bobot * (strength terbaik + bonus kecocokan ekstra)."""
        out: dict[str, float] = {}
        for cat, hits in matches.items():
            best = max(strength for strength, _ in hits)
            extra = max(0, len(hits) - 1)
            inner = min(1.0, best + self.EXTRA_MATCH_BONUS * extra)
            out[cat] = round(self.CATEGORY_WEIGHTS.get(cat, 0.5) * inner, 4)
        return out

    def _deobfuscate(self, text: str) -> str:
        """Normalisasi obfuscasi umum: zero-width, homoglyph Cyrillic, leet."""
        for ch in self._ZERO_WIDTH:
            text = text.replace(ch, "")
        text = "".join(self._HOMOGLYPH_MAP.get(ch, ch) for ch in text)

        # Leet dipetakan hanya pada token CAMPURAN huruf+digit/simbol (mis.
        # "1gn0re" -> "ignore"); angka murni ("2024") dan token bersih tidak
        # berubah, sehingga teks benign tidak rusak.
        def _unleet(token: re.Match[str]) -> str:
            word = token.group(0)
            if not any(c.isdigit() or c in "@$" for c in word):
                return word
            if not any(c.isalpha() for c in word):
                return word
            return "".join(self._LEET_MAP.get(c, c) for c in word)

        return re.sub(r"[A-Za-z0-9@$]+", _unleet, text)
