"""structured_output — JSON ketat + repair-pass untuk semua output JSON model (E-API-03).

Satu-satunya gerbang output terstruktur MAIS (CONVENTIONS §4.4). Implementasi
sendiri TANPA paket `instructor` (README §Deviasi-7, prinsip dependensi minimal):

  (a) skema Pydantic disuntik sebagai instruksi sistem (JSON compact);
  (b) jawaban model via NimEngine.chat (fallback chain, limiter, breaker);
  (c) kandidat JSON diekstrak: blok fenced ```json pertama, atau kurung kurawal
      seimbang pertama (string-aware); kandidat terpotong tetap diteruskan;
  (d) JSON terpotong / tidak tertutup diperbaiki LOKAL oleh repair_json
      (murni python): tutup string terbuka, buang koma menggantung,
      seimbangkan bracket/brace yang belum tertutup;
  (e) json.loads lalu model_cls.model_validate — validator Pydantic SELALU
      berjalan sebelum hasil dipercaya;
  (f) gagal -> repair-pass: percakapan diperpanjang dengan jawaban salah +
      pesan koreksi, lalu panggil ulang; maks tambahan
      settings.nim.limits.structured_repair_attempts ronde;
  (g) tiap percobaan gagal tercatat ke tabel retries (reason E-API-03,
      action repair_pass);
  (h) seluruh percobaan habis -> StructuredOutputError (caller menentukan DLQ).
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ValidationError

from core.config_loader import Settings
from core.contracts import RetryAction
from core.ids import new_id, now_iso
from core.nimmesh import ChatRequest, NimEngine

REASON_E_API_03 = "E-API-03"  # kode edge-case JSON rusak (EDGE_CASES §2.3)
ACTION_REPAIR_PASS = RetryAction.REPAIR_PASS  # nilai kolom retries.action
DETAIL_MAX_CHARS = 500  # batas ringkasan error pada kolom retries.detail
_FENCE = "```json"


class StructuredOutputError(Exception):
    """Seluruh percobaan (awal + repair-pass) gagal menghasilkan JSON valid.

    Atribut:
      errors: ringkasan error per percobaan gagal (satu string per percobaan).
      attempts: total panggilan model yang sudah dilakukan.
      last_raw: konten jawaban mentah percobaan terakhir (bisa None).
    """

    def __init__(
        self, errors: list[str], attempts: int, last_raw: str | None = None
    ) -> None:
        super().__init__(f"output terstruktur gagal setelah {attempts} percobaan: {errors}")
        self.errors = errors
        self.attempts = attempts
        self.last_raw = last_raw


class StructuredResult(BaseModel):
    """Hasil generate() yang lolos validasi Pydantic.

    value: instance model Pydantic hasil model_validate (bukan dict liar).
    chat_result: ChatResult percobaan yang sukses (metrik lengkap).
    raw: konten mentah jawaban model percobaan yang sukses.
    """

    value: Any
    attempts: int
    chat_result: Any
    raw: str


def extract_json_block(text: str) -> str | None:
    """Ekstrak kandidat blok JSON pertama dari jawaban model.

    Urutan (spec E-API-03 langkah-c):
      1. blok fenced ```json ...``` PERTAMA — tanpa penutup berarti terpotong,
         kandidat diambil sampai akhir teks;
      2. tanpa fence: kurung kurawal seimbang pertama ```{...}``` dengan
         pemindai string-aware (menghormati escape dan tanda kutip di string);
      3. '{' ada tapi tak pernah seimbang (terpotong): kandidat dari '{' pertama
         sampai akhir teks — akan diberikan ke repair_json oleh pemanggil.
    Return None hanya jika tidak ada kandidat sama sekali (tidak ada fence/'{').
    """
    fence_at = text.lower().find(_FENCE)
    if fence_at != -1:
        content_start = fence_at + len(_FENCE)
        close_at = text.find("```", content_start)
        block = text[content_start:] if close_at == -1 else text[content_start:close_at]
        block = block.strip()
        return block or None
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    tail = text[start:].strip()
    return tail or None


def repair_json(text: str) -> str:
    """Repair lokal JSON terpotong (murni python, tanpa panggilan LLM).

    Operasi (spec E-API-03 langkah-d):
      - tutup string yang belum ditutup (escape terpotong ikut dibuang);
      - buang koma menggantung sebelum bracket penutup / di akhir teks;
      - seimbangkan bracket/brace yang masih terbuka (LIFO).
    Teks yang sudah valid dikembalikan apa adanya (idempoten).
    """
    out: list[str] = []
    stack: list[str] = []  # penutup yang ditunggu, LIFO: '}' atau ']'
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
            out.append(ch)
        elif ch in "}]":
            _drop_trailing_comma(out)
            out.append(ch)
            if stack and stack[-1] == ch:
                stack.pop()
        else:
            out.append(ch)
    if in_string:
        if escaped and out and out[-1] == "\\":
            out.pop()  # escape terpotong: backslash menggantung dibuang
        out.append('"')
    _drop_trailing_comma(out)
    while stack:
        out.append(stack.pop())
    return "".join(out)


def _drop_trailing_comma(out: list[str]) -> None:
    """Buang koma menggantung di ujung buffer (dipakai repair_json)."""
    i = len(out)
    while i > 0 and out[i - 1] in " \t\r\n":
        i -= 1
    if i > 0 and out[i - 1] == ",":
        del out[i - 1 :]


def _system_instruction(model_cls: type[BaseModel]) -> str:
    """Instruksi sistem: skema JSON compact + perintah satu blok JSON saja."""
    schema = json.dumps(model_cls.model_json_schema(), separators=(",", ":"))
    return (
        "Tugasmu: hasilkan SATU objek JSON yang PATUH penuh pada skema berikut.\n"
        f"Skema JSON: {schema}\n"
        "BALAS HANYA SATU BLOK JSON VALID, tanpa teks lain."
    )


def _parse_and_validate(
    model_cls: type[BaseModel], raw: str
) -> tuple[Any | None, list[str]]:
    """Ekstrak -> (repair lokal bila perlu) -> json.loads -> model_validate.

    Return (instance model, []) saat sukses, atau (None, [ringkasan error]).
    """
    candidate = extract_json_block(raw)
    if candidate is None:
        return None, ["blok JSON tidak ditemukan dalam jawaban model"]
    try:
        parsed: Any = json.loads(candidate)
    except json.JSONDecodeError as e:
        repaired = repair_json(candidate)  # (d): repair lokal murni-python
        try:
            parsed = json.loads(repaired)
        except json.JSONDecodeError as e2:
            return None, [
                f"JSON invalid ({e.msg}, posisi {e.pos}); "
                f"repair lokal gagal ({e2.msg}, posisi {e2.pos})"
            ]
    try:
        value = model_cls.model_validate(parsed)
    except ValidationError as e:
        detail = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
            for err in e.errors()
        )
        return None, [f"skema tidak cocok: {detail}"]
    return value, []


def _repair_pass_message(errors: list[str]) -> str:
    """Pesan koreksi repair-pass (spec E-API-03 langkah-f)."""
    return (
        "JSON-mu tidak valid. Error: "
        + "; ".join(errors)
        + ". Balas ULANG hanya JSON valid untuk skema yang sama."
    )


class StructuredOutput:
    """Gerbang output terstruktur: skema-in-prompt + validasi + repair-pass."""

    def __init__(self, engine: NimEngine, settings: Settings) -> None:
        self.engine = engine
        self.settings = settings

    async def generate(
        self,
        model_cls: type[BaseModel],
        messages: list[dict[str, Any]],
        *,
        chain: list[str],
        lane: str = "control",
        task_id: str | None = None,
        mission_id: str | None = None,
        max_tokens: int = 2048,
        temperature: float = 0.2,
    ) -> StructuredResult:
        """Panggil model hingga jawaban valid sebagai ``model_cls``.

        Maks total percobaan = settings.nim.limits.structured_repair_attempts + 1
        (panggilan pertama). Setiap percobaan gagal tercatat ke tabel retries
        dengan reason E-API-03; kehabisan percobaan -> StructuredOutputError.
        """
        req_messages: list[dict[str, Any]] = [
            {"role": "system", "content": _system_instruction(model_cls)},
            *messages,
        ]
        max_attempts = self.settings.nim.limits.structured_repair_attempts + 1
        errors: list[str] = []
        last_raw: str | None = None
        for attempt in range(1, max_attempts + 1):
            req = ChatRequest(
                model=chain[0] if chain else "",
                messages=req_messages,
                lane=lane,
                max_tokens=max_tokens,
                temperature=temperature,
                task_id=task_id,
                mission_id=mission_id,
            )
            chat_result = await self.engine.chat(req, chain)
            last_raw = chat_result.content
            value, attempt_errors = _parse_and_validate(model_cls, chat_result.content)
            if value is not None:
                return StructuredResult(
                    value=value,
                    attempts=attempt,
                    chat_result=chat_result,
                    raw=chat_result.content,
                )
            errors.extend(attempt_errors)
            if attempt >= max_attempts:
                break  # (h): budget percobaan habis
            await self._record_retry(task_id, attempt, attempt_errors)
            # (f): perpanjang percakapan lalu ulangi panggilan model.
            req_messages.append({"role": "assistant", "content": chat_result.content})
            req_messages.append(
                {"role": "user", "content": _repair_pass_message(attempt_errors)}
            )
        raise StructuredOutputError(errors=errors, attempts=max_attempts, last_raw=last_raw)

    async def _record_retry(
        self, task_id: str | None, attempt: int, attempt_errors: list[str]
    ) -> None:
        """(g): catat percobaan gagal ke tabel retries (via async wrapper DB)."""
        detail = "; ".join(attempt_errors)[:DETAIL_MAX_CHARS]
        await self.engine.db.aexecute(
            "INSERT INTO retries(id, task_id, attempt, reason, action, detail, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (
                new_id("retry_"),
                task_id or "",
                attempt,
                REASON_E_API_03,
                ACTION_REPAIR_PASS,
                detail,
                now_iso(),
            ),
        )


__all__ = [
    "ACTION_REPAIR_PASS",
    "REASON_E_API_03",
    "StructuredOutput",
    "StructuredOutputError",
    "StructuredResult",
    "extract_json_block",
    "repair_json",
]
