"""eval — harness evaluasi akurasi: single vs self-consistency vs MoA (w6.1).

Menjawab "apakah lapisan ensemble benar-benar menaikkan kualitas jawaban?"
secara TERUKUR (bukan klaim). Menjalankan set soal penalaran deterministik
(jawaban pendek) dalam tiga mode:

  single : 1 panggilan (chain worker) — baseline.
  sc     : self-consistency n=3 sampel + mayoritas jawaban kanonik.
  moa    : mixture-of-agents lintas 3 chain role (orchestrator/coder/worker).
  bon    : best-of-N — 3 draf lintas chain + hakim memilih draf terbaik (w6.2).

Skor: akurasi jawaban benar (string ternormalisasi) + jumlah panggilan LLM.
Bukan Vals Index — ini tolok ukur internal yang bisa dipercaya untuk
memaksimalkan konfigurasi (ubah n_samples/moa di SSOT -> ukur ulang).

Pemakaian:
  python -m tools.eval                     # semua mode, seluruh set
  python -m tools.eval --mode sc,moa       # mode terpilih
  python -m tools.eval --limit 6           # subset cepat

Hasil ditulis ke logs/report/eval-<ts>.json (via PathJail) + tabel stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

import core.paths as paths
from core.config_loader import Settings, load_config
from core.ids import now_iso
from core.nimmesh import ChatRequest, NimEngine
from core.nimmesh.ensembles import (
    best_of_n,
    mixture_of_agents,
    self_consistency,
)
from core.structured_output import StructuredOutput

# Format jawaban wajib: model menutup dengan baris "JAWABAN: <jawaban>".
ANSWER_RE = re.compile(r"JAWABAN\s*[:=]\s*(.+)")
MAX_OUTPUT_TOKENS = 2048
SC_SAMPLES = 3


class AnswerSchema(BaseModel):
    """Skema jawaban untuk self-consistency (jawaban pendek)."""

    jawaban: str

# Set evaluasi internal: penalaran deterministik, jawaban pendek terverifikasi.
# Campuran aritmetika multi-langkah, logika, pola barisan (ID/EN).
EVAL_SET: list[dict[str, str]] = [
    {
        "id": "e01",
        "q": "Toko menjual 3 jenis kopi. Penjualan hari ini: 27 kopi A, 15 kopi B,"
        " 38 kopi C. Setiap kopi A untung Rp2.000, B Rp3.500, C Rp1.500."
        " Berapa total keuntungan hari ini (dalam ribu rupiah, angka saja)?",
        "a": "139.5",
    },
    {
        "id": "e02",
        "q": "A train leaves at 14:35 and arrives at 18:50. Return trip takes"
        " 45 minutes less. How many minutes does the return trip take?",
        "a": "250",
    },
    {
        "id": "e03",
        "q": "Anak sebuah keluarga: Dina lebih tua dari Eka; Fajar lebih muda"
        " dari Eka; Gita lebih tua dari Dina. Siapa yang PALING TUA?"
        " (jawab satu nama)",
        "a": "gita",
    },
    {
        "id": "e04",
        "q": "Lanjutkan pola: 2, 6, 12, 20, 30, ...? Tulis angka berikutnya.",
        "a": "42",
    },
    {
        "id": "e05",
        "q": "Semua B adalah A. Beberapa C adalah B. Manakah yang PASTI benar:"
        " (1) semua C adalah A, (2) beberapa C mungkin A, (3) tidak ada C yang A?"
        " Jawab angka opsinya saja.",
        "a": "2",
    },
    {
        "id": "e06",
        "q": "A bucket holds 12 liters. It is filled to 2/3, then 1.5 liters"
        " evaporate, then 2 liters 250 ml are added. How many milliliters are"
        " in the bucket now?",
        "a": "9750",
    },
    {
        "id": "e07",
        "q": "Harga barang naik 20% lalu turun 20% dari harga baru. Jika harga"
        " awal Rp50.000, berapa harga akhirnya (rupiah, angka saja)?",
        "a": "48000",
    },
    {
        "id": "e08",
        "q": "If today is Wednesday, what day of the week will it be 100 days"
        " from now? (answer in English)",
        "a": "friday",
    },
    {
        "id": "e09",
        "q": "Tangga 10 anak tangga. Katak naik 3 anak tangga per lompatan"
        " dan tergelincir 1 setelah setiap lompatan. Berapa lompatan minimal"
        " sampai puncak (tidak tergelincir saat sudah sampai)?",
        "a": "5",
    },
    {
        "id": "e10",
        "q": "Dua jam tangan mulai bersamaan pukul 12:00. Jam A melesu 2 menit"
        " per jam, jam B maju 3 menit per jam. Setelah 6 jam, berapa selisih"
        " menit pembacaan A dan B?",
        "a": "30",
    },
    {
        "id": "e11",
        "q": "A password: 4 distinct letters from ABCDE. First letter is not A."
        " Last letter is E. The second letter comes alphabetically right after"
        " the first. How many valid passwords are possible? (angka saja)",
        "a": "3",
    },
    {
        "id": "e12",
        "q": "Rata-rata 5 bilangan adalah 18. Jika satu bilangan dikeluarkan,"
        " rata-rata sisanya 16. Berapa nilai bilangan yang dikeluarkan?",
        "a": "26",
    },
]


def _prompt(question: str) -> list[dict[str, Any]]:
    """Prompt satu soal: kerjakan langkah demi langkah, tutup dengan JAWABAN:."""
    return [
        {
            "role": "user",
            "content": (
                "Kerjakan soal berikut langkah demi langkah dengan teliti.\n\n"
                f"SOAL: {question}\n\n"
                "Tutup jawabanmu dengan SATU baris berformat persis:\n"
                "JAWABAN: <jawaban final singkat — angka saja / satu kata>"
            ),
        }
    ]


def extract_answer(content: str) -> str | None:
    """Ambil jawaban setelah penanda JAWABAN terakhir (ternormalisasi)."""
    matches = ANSWER_RE.findall(content)
    if not matches:
        return None
    answer = matches[-1].strip().strip('`"*\'').rstrip(".,;!")
    return answer.strip().lower()


def _norm(text: str | None) -> str:
    """Normalisasi pembanding: lowercase, buang titik pemisah ribuan/spasi."""
    if text is None:
        return ""
    return (
        text.strip().lower().replace(" ", "").replace(".", "").replace(",", "")
    )


@dataclass
class ModeResult:
    """Skor satu mode: akurasi + jumlah panggilan + detail per item."""

    mode: str
    correct: int = 0
    total: int = 0
    calls: int = 0
    items: list[dict[str, Any]] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        return self.correct / self.total if self.total else 0.0


class _CallCounter:
    """Menghitung baris llm_calls per mode (satu engine = satu sesi DB)."""

    def __init__(self, engine: NimEngine, db: Any) -> None:
        self.engine = engine
        self.db = db

    async def snapshot(self) -> int:
        row = await self.db.aquery_one("SELECT COUNT(*) AS n FROM llm_calls")
        return int(row["n"]) if row is not None else 0


async def run_mode(
    mode: str,
    items: list[dict[str, str]],
    settings: Settings,
    engine: NimEngine,
    db: Any,
) -> ModeResult:
    """Jalankan satu mode atas seluruh item; return ModeResult."""
    counter = _CallCounter(engine, db)
    result = ModeResult(mode=mode)
    structured = StructuredOutput(engine, settings)
    for item in items:
        before = await counter.snapshot()
        messages = _prompt(item["q"])
        req = ChatRequest(
            model=settings.models.worker[0],
            messages=messages,
            lane="worker_chat",
            max_tokens=MAX_OUTPUT_TOKENS,
            temperature=0.2,
        )
        try:
            if mode == "single":
                chat = await engine.chat(req, settings.models.worker)
                answer = extract_answer(chat.content)
            elif mode == "sc":
                value, _votes, _valid = await self_consistency(
                    structured,
                    AnswerSchema,
                    messages,
                    chain=settings.models.worker,
                    n=SC_SAMPLES,
                    lane="worker_chat",
                    max_tokens=MAX_OUTPUT_TOKENS,
                )
                answer = value.jawaban.strip().lower()
            elif mode == "moa":
                content = await mixture_of_agents(
                    engine,
                    req,
                    [
                        settings.models.orchestrator,
                        settings.models.coder,
                        settings.models.worker,
                    ],
                    settings.models.summarizer,
                )
                answer = extract_answer(content)
            elif mode == "bon":
                # w6.2: best-of-N — 3 draf lintas chain, hakim JudgeDecision
                # memilih draf terbaik (verifier terlatih ala best-of-N).
                content = await best_of_n(
                    engine,
                    req,
                    [
                        settings.models.worker,
                        settings.models.coder,
                        settings.models.orchestrator,
                    ],
                    judge_prompt=(
                        "Pilih draf yang jawaban finalnya (baris JAWABAN:) "
                        "paling mungkin benar secara matematis/logis."
                    ),
                    structured=structured,
                )
                answer = extract_answer(content)
            else:
                raise ValueError(f"mode tidak dikenal: {mode}")
        except Exception as exc:  # noqa: BLE001 — item gagal dihitung salah
            answer = None
            result.items.append(
                {"id": item["id"], "ok": False, "error": f"{type(exc).__name__}"}
            )
            result.total += 1
            result.calls += (await counter.snapshot()) - before
            continue
        after = await counter.snapshot()
        ok = _norm(answer) == _norm(item["a"])
        result.correct += 1 if ok else 0
        result.total += 1
        result.calls += after - before
        result.items.append(
            {
                "id": item["id"],
                "ok": ok,
                "answer": answer,
                "expected": item["a"],
                "calls": after - before,
            }
        )
    return result


def print_table(results: list[ModeResult]) -> None:
    """Cetak tabel skor per mode + ringkasan."""
    print(f"\n=== EVAL MAIS ({now_iso()}) — {len(EVAL_SET)} soal ===")
    print(f"{'mode':<8} {'akurasi':>8} {'benar':>6} {'total':>6} {'panggilan':>9}")
    for r in results:
        pct = f"{r.accuracy * 100:.1f}%"
        print(f"{r.mode:<8} {pct:>8} {r.correct:>6} {r.total:>6} {r.calls:>9}")
    if results:
        best = max(results, key=lambda r: (r.accuracy, -r.calls))
        print(f"\nmode terbaik: {best.mode} ({best.accuracy * 100:.1f}%)")
        print(
            "catatan: ini tolok ukur INTERNAL (bukan Vals Index) — gunakan untuk"
            " membandingkan mode/konfigurasi pada set soal yang sama."
        )


async def main_async(argv: list[str] | None = None) -> int:
    """Entry CLI async: parse argumen, jalankan mode, tulis laporan JSON."""
    parser = argparse.ArgumentParser(prog="mais-eval")
    parser.add_argument(
        "--mode", default="single,sc,moa,bon", help="daftar mode dipisah koma"
    )
    parser.add_argument("--limit", type=int, default=0, help="batasi jumlah soal")
    args = parser.parse_args(argv)

    settings = load_config()
    items = EVAL_SET[: args.limit] if args.limit else EVAL_SET
    from core.state.db import Database

    db = Database(paths.resolve_write(settings.paths.state_db))
    engine = NimEngine(settings, db)
    modes = [m.strip() for m in args.mode.split(",") if m.strip()]
    results: list[ModeResult] = []
    try:
        for mode in modes:
            results.append(await run_mode(mode, items, settings, engine, db))
    finally:
        await engine.close()
        db.close()
    print_table(results)
    report = {
        "checked_at": now_iso(),
        "items": len(items),
        "results": [
            {
                "mode": r.mode,
                "accuracy": r.accuracy,
                "correct": r.correct,
                "total": r.total,
                "calls": r.calls,
                "detail": r.items,
            }
            for r in results
        ],
    }
    rel = f"{settings.paths.reports}eval_{now_iso().replace(':', '')}.json"
    try:
        target = paths.resolve_write(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"laporan: {rel}")
    except paths.PathViolation:
        print("laporan JSON dilewati (di luar jail)")
    return 0


def main() -> int:
    """Sinkron wrapper CLI."""
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
