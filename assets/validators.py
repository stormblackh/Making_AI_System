"""validators — gate media pabrik aset + payload rubrik vision QA.

Dipakai seluruh pabrik di paket assets/ (ARCHITECTURE §6.6, EDGE_CASES §3.2–3.3):
  - `png_jpeg_ok`     : magic bytes PNG/JPEG + ukuran >= png_min_bytes;
  - `image_nonblank`  : deteksi gambar blank via stddev piksel grayscale;
  - `build_vision_rubric_payload` : payload penilaian siap kirim VisionQaWorker;
  - `AssetError`      : kegagalan pabrik setelah seluruh retry/fallback habis.

Semua validator mengembalikan `(ok, reasons)` — kegagalan terkumpul sebagai
daftar alasan (bukan exception) supaya caller bisa memutuskan regenerasi
(protokol E-MED-02/03). pillow/numpy adalah dependensi OPSIONAL: diimpor di
dalam fungsi supaya lingkungan minimal tetap impor-aman.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Konstanta teknis murni (bukan tuning): magic bytes format gambar.
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
# Ambang stddev piksel grayscale: di bawah ini gambar dianggap blank
# (putih/hitam polos). Nilai ambang teknis deteksi per spesifikasi Pabrik Aset.
_BLANK_STDDEV = 3.0


class AssetError(Exception):
    """Kegagalan pabrik aset setelah seluruh percobaan/fallback habis.

    `reason` = kode edge-case (mis. "E-MED-01") untuk kolom `retries.reason`;
    `detail` = keterangan kegagalan terakhir untuk `retries.detail`.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def png_jpeg_ok(path: Path, *, min_bytes: int) -> tuple[bool, list[str]]:
    """Cek murah konten gambar: magic bytes PNG/JPEG + ukuran >= min_bytes.

    Return (ok, reasons); reasons kosong saat ok. Kegagalan baca file
    (hilang/ijin) dilaporkan sebagai alasan, bukan exception.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(8)
        size = path.stat().st_size
    except OSError as e:
        return False, [f"gagal baca file: {e}"]
    reasons: list[str] = []
    if not (head.startswith(_PNG_MAGIC) or head.startswith(_JPEG_MAGIC)):
        reasons.append(f"magic bytes bukan PNG/JPEG (awal: {head[:8].hex()})")
    if size < min_bytes:
        reasons.append(f"ukuran {size} B < min_bytes={min_bytes}")
    return not reasons, reasons


def image_nonblank(path: Path) -> tuple[bool, list[str]]:
    """Deteksi gambar blank: stddev piksel grayscale < 3.0 -> blank.

    Buka via pillow, konversi ke "L", hitung stddev piksel dengan numpy.
    Exception apa pun (file rusak, format asing, dependensi absen) ->
    (False, [str(e)]) supaya caller bisa regenerasi, bukan crash.
    """
    try:
        import numpy as np
        from PIL import Image

        with Image.open(path) as img:
            gray = img.convert("L")
            arr = np.asarray(gray, dtype=np.float64)
        stddev = float(arr.std())
    except Exception as e:  # semua kegagalan parse -> alasan (protokol E-MED-02)
        return False, [str(e)]
    if stddev < _BLANK_STDDEV:
        return False, ["gambar blank"]
    return True, []


def build_vision_rubric_payload(
    prompt: str, images: list[Path], rubric: dict[str, int]
) -> dict[str, Any]:
    """Payload penilaian vision QA: prompt, gambar, rubrik, dan max_score.

    `max_score` = total bobot rubrik (mis. 4 kriteria x 3 = 12) dihitung di
    sini supaya VisionQaWorker tidak perlu membaca config untuk menilai
    lolos/tidaknya `pass_threshold`.
    """
    return {
        "prompt": prompt,
        "images": [str(p) for p in images],
        "rubric": dict(rubric),
        "max_score": sum(rubric.values()),
    }
