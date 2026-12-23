---
name: rate-limit-recovery
version: "0.1.0"
license: MIT
when_to_use: "Gunakan saat HTTP 429 atau rate storm dari NIM: jalankan pemulihan AIMD, rotasi key LRU, cooldown, dan ladder degradasi agar misi tetap berjalan."
description: "SOP pemulihan 429 rate limit NIM: AIMD limiter, rotasi key LRU, cooldown per key, circuit breaker, ladder degradasi reduce_parallelism sampai safe_stop."
tools: ["nimmesh"]
x-mais:
  category: "nim-api"
  applies_to_nodes: []
  trigger_patterns: ["429", "rate storm", "cooldown", "rotasi key", "aimd", "degradasi"]
---

# Rate Limit Recovery — SOP Pemulihan 429

## Kapan dipakai

Respons 429 dari NIM, event `rate_storm` (3 key atau lebih throttled), atau
lampu merah kuota RPM di dashboard.

## Langkah

1. Deteksi: engine menandai 429 per (key_idx, model) -> `KeyPool.mark_429`
   dan `AimdLimiter.on_429` (kapasitas x decrease_factor, lantai floor_rpm).
2. Rotasi key LRU: `KeyPool.pick()` memilih key aktif paling lama tak dipakai;
   jangan pernah memakai key yang status-nya cooldown/suspect/dead.
3. Key kena 429 beruntun `SUSPECT_AFTER_429` kali -> status suspect;
   habis cooldown `cooldown_s` -> `revive_expired()` mengembalikan ke aktif.
4. Sukses panggilan -> `AimdLimiter.on_success` (additive increase) dan
   `KeyPool.mark_ok`; kapasitas naik bertahap, jangan lompat drastis.
5. 5xx/network error berbeda dari 429: itu wilayah circuit breaker
   (backoff full-jitter 2s..60s), jangan menghukum key.
6. Bila semua key throttled -> `PoolExhausted`: naikkan event, tunda lane
   worker_chat, dan naiki satu anak tangga ladder degradasi:
   reduce_parallelism -> freeze_media -> skeleton -> safe_stop.
7. Catat metrik: `llm_calls.http_status=429` dan `metrics_hourly.calls_429`
   otomatis; verifikasi err_rate_15m turun sebelum menormalkan kapasitas.
8. Selama storm: matikan semantic cache audit sampling dan gabungkan
   permintaan serupa (hit cache >= gate 0.98 memotong RPM).

## Kriteria pulih

- Tidak ada 429 baru dalam jendela 5 menit; breaker state closed semua model.
- Kapasitas AIMD kembali naik bertahap; tidak ada key stuck suspect.

## Referensi

- `core/nimmesh/keypool.py` — LU pool + cooldown + suspect.
- `core/nimmesh/limiter.py` — AIMD per (key, model).
- `EDGE_CASES_AND_RESILIENCE.md` — kode E-API-02 (throttle).
