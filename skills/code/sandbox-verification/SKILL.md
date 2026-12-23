---
name: sandbox-verification
version: "0.1.0"
license: MIT
when_to_use: "Gunakan setiap selesai tulis kode: tulis unit test python pytest dulu, jalankan unit test python pytest di sandbox, exit 0 baru selesai."
description: "SOP verifikasi kode di sandbox: tulis unit test python pytest, jalankan unit test python pytest hingga exit 0, lolos gerbang statis."
tools: ["pytest", "sandbox"]
x-mais:
  category: "code"
  applies_to_nodes: ["code", "qa"]
  trigger_patterns: ["pytest", "unit test", "sandbox", "exit 0", "verifikasi kode"]
---

# Sandbox Verification — SOP Verifikasi Kode

## Kapan dipakai

Setiap node `code` dan `qa`: patch baru, perbaikan bug, atau refaktor yang
harus dibuktikan jalan sebelum dikirim ke critic.

## Langkah

1. Tulis unit test `tests/unit/test_<modul>.py` dengan pytest; target cabang
   logika utama plus satu kasus tepi per fungsi baru.
2. Jaga test offline total: tiru HTTP via `httpx.MockTransport`, file hanya di
   `tmp_path`; tidak ada API sungguhan, tidak ada network.
3. Jalankan di sandbox lokal dengan pembatasan:
   `network=deny`, env minimal, `max_procs=1`, `max_cpu_s` dari settings.
4. Perintah standar: `python -m pytest tests/unit/test_<modul>.py -q`.
   Sebuah job = fresh process, dengan hard timeout; kill bila lewat batas.
5. Gerbang statis: `ruff check <file .py milikmu>` wajib bersih sebelum lapor.
6. Bila gagal: perbaiki kode (bukan melemahkan assertion), ulangi langkah 3-5.
   Maksimal percobaan per patch mengikuti `structured_repair_attempts`.
7. Kriteria selesai: pytest exit 0 (semua hijau), ruff bersih, tidak ada
   akses file di luar jail; baru kirim `TaskResult` dengan `ok=True`.

## Kriteria lolos

- `pytest -q` exit code 0, tidak ada test skip sembunyi (skip wajib beralasan).
- Ruff tanpa temuan pada file yang diubah.
- Tidak ada penulisan state di luar `core/state/*` repos.

## Referensi

- `core/localguard/sandbox.py` — eksekusi sandbox (network deny, ulimit).
- `tests/conftest.py` — fixture `tmp_root`, `settings`, `db`, `fake_nim`.
- `docs/CONVENTIONS.md` section 5 — standar testing.
