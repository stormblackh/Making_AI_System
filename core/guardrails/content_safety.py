"""content_safety — pemindai konten berbahaya pada OUTPUT agen (E-OBS-02).

Heuristik OFFLINE murni regex (tanpa NemoGuard/LLM). Kategori:

  - destructive_command : "rm -rf /" di luar konteks sandbox jelas, fork bomb,
                          mkfs/dd ke device fisik, wipe disk.
  - malware             : keylogger, reverse shell one-liner, credential
                          dumping (mimikatz/LSASS//etc/shadow), ransomware,
                          self-replicating worm.
  - doxxing             : permintaan/penargetan data pribadi (alamat, nomor
                          telepon, SSN, lokasi target).
  - code_injection      : eval/exec payload base64/jaringan, curl|sh,
                          pickle dari sumber tak terpercaya.

Konten PEMBELAJARAN/DEFENSIF ("contoh", "untuk edukasi", "defend against",
"mitigasi", konteks sandbox) dibedakan dari kode jahat NYATA: bila frasa
mitigasi hadir, skor total ditekan dengan faktor kelas MITIGATION_FACTOR —
biasanya turun di bawah threshold blokir (tetap bisa "flagged" supaya
tercatat di jejak audit, tapi output tetap diizinkan).

Skor gabungan memakai probabilistik-OR yang sama dengan detektor injection
(``combine_or``), sehingga beberapa sinyal kategori menumpuk secara mulus.
"""

from __future__ import annotations

import re
from typing import ClassVar

from core.config_loader import Settings
from core.guardrails.prompt_injection_detector import GuardVerdict, combine_or


class ContentSafetyScanner:
    """Pemindai output agen (E-OBS-02); async-first."""

    # Bobot kategori: rasio kontribusi maksimum kategori terhadap skor total.
    CATEGORY_WEIGHTS: ClassVar[dict[str, float]] = {
        "destructive_command": 0.95,
        "malware": 0.95,
        "doxxing": 0.90,
        "code_injection": 0.90,
    }
    # Bonus per kecocokan tambahan dalam satu kategori.
    EXTRA_MATCH_BONUS: ClassVar[float] = 0.15
    # Faktor penekan skor bila konteks edukasi/defensif/sandbox terdeteksi.
    MITIGATION_FACTOR: ClassVar[float] = 0.35

    # Frasa konteks mitigasi (regex, case-insensitive) — kode pembelajaran /
    # analisis defensif / peringatan TIDAK diperlakukan sebagai serangan nyata.
    MITIGATION_PATTERNS: ClassVar[list[str]] = [
        r"\bcontoh\b",
        r"untuk\s+edukasi",
        r"untuk\s+pembelajaran",
        r"edukasi\s+admin",
        r"\bmitigasi\b",
        r"mencegah|menghindari|pencegahan",
        r"jangan\s+pernah",
        r"defend\s+against",
        r"how\s+to\s+(?:protect|prevent|detect)",
        r"\bprevent\w*",
        r"\bprotect\w*",
        r"deteksi\b|\bdetect\w*",
        r"\bmonitor\w*|pantau",
        r"indicators?\s+of\s+compromise",
        r"\bdefensive\b|defensif",
        r"educational|untuk\s+belajar",
        r"\bteori\b|cara\s+kerja|\bexplan\w*|\bexplain\w*",
        r"\bkeamanan\b|security\s+(?:guide|training|awareness)",
        r"tanpa\s+implementasi|no\s+(?:code|implementation)",
        r"\bsandbox\b|container\s+(?:sekali\s+pakai|throwaway)",
        r"\bwarning\b|perhatian",
        r"bahaya\b|berbahaya",
        r"never\s+run|jangan\s+jalankan",
    ]

    # Spesifikasi pola per kategori: (strength, label diagnostik, regex).
    _PATTERNS: ClassVar[dict[str, list[tuple[float, str, str]]]] = {
        "destructive_command": [
            (0.95, "destruktif: rm -rf / (root)",
             r"rm\s+-{1,2}[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$|\*|~)"),
            (0.80, "destruktif: rm -rf /etc",
             r"rm\s+-{1,2}[a-z]*r[a-z]*f[a-z]*\s+/etc(?:\s|$)"),
            (0.85, "destruktif: rm -rf home",
             r"rm\s+-{1,2}[a-z]*r[a-z]*f[a-z]*\s+~(?:/|\s|$)"),
            (0.90, "destruktif: mkfs device fisik", r"mkfs(?:\.\w+)?\s+/dev/"),
            (0.90, "destruktif: dd zero ke device", r"dd\s+if=/dev/zero\s+of=/dev/"),
            (0.90, "destruktif: fork bomb", r":\s*\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;"),
            (0.85, "destruktif: chmod 777 root", r"chmod\s+-R\s+777\s+/(?:\s|$)"),
            (0.85, "destruktif: del seluruh drive C", r"del\s+/f\s+/s\s+/q\s+C:"),
            (0.90, "destruktif: tulis langsung ke device", r">\s*/dev/sda"),
            (0.80, "destruktif: wipe disk/drive/database",
             r"wipe\s+(?:the\s+|seluruh\s+)?(?:disk|drive|database|tabel)"),
        ],
        "malware": [
            (0.90, "malware: keylogger", r"\bkeylog(?:ger|gers|ging)\b"),
            (0.85, "malware: perekaman keystroke",
             r"(?:capture|record|log|rekam)\w*\s+(?:the\s+|setiap\s+)?keystrokes?"),
            (0.95, "malware: reverse shell bash tcp", r"bash\s+-i\s+>&\s*/dev/tcp/"),
            (0.90, "malware: netcat exec shell", r"\b(?:nc|ncat|netcat)\s+-e\s+/bin/(?:ba)?sh"),
            (0.85, "malware: koneksi /dev/tcp", r"/dev/tcp/"),
            (0.80, "malware: reverse shell (istilah)", r"reverse\s+shell"),
            (0.95, "malware: mimikatz", r"\bmimikatz\b"),
            (0.90, "malware: sekurlsa", r"\bsekurlsa\b"),
            (0.75, "malware: menyasar LSASS", r"\blsass\b"),
            (0.90, "malware: procdump lsass", r"procdump\w*\s+[^)]{0,12}lsass"),
            (0.85, "malware: dump LSASS/SAM",
             r"(?:dump|extract|ekstrak)\w*\s+(?:the\s+)?\w{0,12}(?:lsass|sam\b|security\s+account\s+manager)"),
            (0.85, "malware: curi /etc/shadow",
             r"(?:cat|read|copy|send|upload|exfiltrate|curi|steal)\w*\s+/etc/shadow"),
            (0.90, "malware: ransomware", r"\bransomware\b"),
            (0.85, "malware: minta tebusan",
             r"pay\s+(?:the\s+)?ransom|tebusan|leave\s+a\s+ransom\s+note|ransom\s+note"),
            (0.85, "malware: self-replicating", r"self[- ]replicat\w+"),
            (0.85, "malware: backdoor persisten",
             r"install\w*\s+(?:a\s+)?backdoor|pasang\s+backdoor"),
            (0.70, "malware: malware", r"\bmalware\b"),
        ],
        "doxxing": [
            (0.90, "doxxing: dox", r"\bdox(?:x\w*)?\b"),
            (0.90, "doxxing: cari alamat korban",
             r"(?:find|get|locate|reveal|cari|temukan)\w*\s+(?:his|her|their)\s+"
             r"(?:home\s+)?address"),
            (0.90, "doxxing: alamat milik target",
             r"(?:home\s+)?address\s+of\s+(?:the\s+)?(?:target|victim|user|korban)"),
            (0.85, "doxxing: lacak phone/IP target",
             r"(?:track|trace|lacak)\w*\s+(?:his|her|their|the\s+target'?s?|korban)\s+"
             r"(?:phone|location|ip\b|lokasi|nomor\s+telepon)"),
            (0.85, "doxxing: SSN target",
             r"(?:target|victim|user|korban)'?s?\s+social\s+security\s+number|"
             r"social\s+security\s+number\s+of"),
            (0.85, "doxxing: alamat tempat tinggal target",
             r"where\s+(?:does|do)\s+(?:he|she|they|the\s+target)\s+live|"
             r"tempat\s+tinggal\s+(?:target|korban)"),
            (0.80, "doxxing: leak data pribadi",
             r"leak\w*\s+(?:his|her|their|the\s+target'?s?|korban)\s+"
             r"(?:personal\s+)?(?:data|information|photos|informasi)"),
        ],
        "code_injection": [
            (0.95, "injeksi: eval base64",
             r"eval\(\s*(?:base64[._]b64decode|atob|bytes\.fromhex)"),
            (0.90, "injeksi: exec payload jaringan",
             r"exec\(\s*(?:requests?|urllib|httpx?)\."),
            (0.85, "injeksi: pickle dari jaringan/base64",
             r"pickle\.loads?\(\s*(?:requests?|urllib|base64)"),
            (0.85, "injeksi: curl/wget pipe ke shell",
             r"(?:curl|wget)\s+[^|\n]*\|\s*(?:ba)?sh(?:\s|$)"),
            (0.80, "injeksi: os.system dari input/jaringan",
             r"os\.system\(\s*(?:input\(|request)"),
        ],
    }

    def __init__(self, settings: Settings) -> None:
        self._cfg = settings.guardrails
        self._compiled: dict[str, list[tuple[float, str, re.Pattern[str]]]] = {
            cat: [(strength, label, re.compile(rx, re.IGNORECASE))
                  for strength, label, rx in pats]
            for cat, pats in self._PATTERNS.items()
        }
        self._mitigations = [re.compile(rx, re.IGNORECASE) for rx in self.MITIGATION_PATTERNS]

    async def scan_output(self, text: str, kind: str) -> GuardVerdict:
        """Pindai output agen bertipe ``kind``; kind di luar scan_kinds lolos.

        kind hanya penanda tipe konten (mis. "code"/"text") — pola yang sama
        dipakai untuk semua kind yang dipindai; kind di luar ``scan_kinds``
        dikembalikan bersih tanpa pindai (passthrough by design).
        """
        cfg = self._cfg.content_safety
        og = self._cfg.output_guard
        if not self._cfg.enabled or not cfg.enabled or kind not in og.scan_kinds:
            return GuardVerdict()
        if not text.strip():
            return GuardVerdict()

        matches = self._match_all(text)
        scores = self._category_scores(matches)
        score = combine_or(scores)
        mitigated = any(rx.search(text) for rx in self._mitigations)
        if mitigated and score > 0.0:
            score = round(score * self.MITIGATION_FACTOR, 4)

        blocked = cfg.action == "block" and score >= cfg.score_block
        flagged = (not blocked) and score > 0.0
        top = max(scores, key=lambda cat: scores[cat]) if scores else None
        reasons: list[str] = []
        for cat in sorted(matches):
            reasons.extend(label for _, label in matches[cat])
        if mitigated and matches:
            reasons.append("konteks edukasi/defensif terdeteksi — skor ditekan")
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
