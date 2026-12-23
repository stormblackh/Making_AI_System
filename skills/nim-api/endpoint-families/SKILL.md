---
name: endpoint-families
version: "0.1.0"
license: MIT
when_to_use: "Gunakan saat memilih family model NIM (chat atau embeddings), mem-probe slug model, atau memperbaiki error slug tidak dikenal di integrate.api.nvidia.com/v1."
description: "SOP probe dan pemilihan family model NIM: chat vs embeddings, base URL integrate.api.nvidia.com/v1, koreksi slug model via tools/probe_endpoints.py."
tools: ["httpx", "probe_endpoints"]
x-mais:
  category: "nim-api"
  applies_to_nodes: ["research", "code"]
  trigger_patterns: ["nim", "chat", "embeddings", "slug", "404 model", "probe"]
---

# NIM Endpoint Families — SOP Probe dan Pemilihan Model

## Kapan dipakai

Permintaan model NIM baru, error `404 model not found`, atau verifikasi
manifest sebelum fallback chain dipakai misi.

## Langkah

1. Base URL tunggal NIM: `https://integrate.api.nvidia.com/v1`.
   Dua family endpoint: `POST /chat/completions` (SSE stream) dan
   `POST /embeddings` (batch, maksimum 32 teks per permintaan).
2. Cek manifest dulu: `GET /v1/models` memakai key indeks-1; simpan hasil ke
   tabel `model_health.present_in_manifest`.
3. Pilih family sesuai kebutuhan:
   - Generasi teks/reasoning -> chat; kirim `messages`, `max_tokens`,
     `temperature`; respons SSE dikonsumsi streaming.
   - Vektor semantik -> embeddings; kirim `input` (list), `input_type`
     (`passage` untuk konten, `query` untuk pencarian).
4. Bila slug model gagal (404/410):
   - Jalankan `python tools/probe_endpoints.py --family <chat|embeddings>`.
   - Bandingkan slug manifest dengan chain di `config/swarm_config.yaml`.
   - Perbaiki slug di konfigurasi (SSOT), jangan hardcode di kode agen.
   - Catat event `model_deprecated` bila model benar-benar hilang.
5. Aturan anti-campur: jangan pernah kirim `messages` ke `/embeddings` atau
   `input` ke `/chat/completions`; family salah = error keluarga E-API.
6. Semua panggilan wajib lewat `core/nimmesh/engine.py` (limiter, breaker,
   key pool); larangan httpx langsung ke NIM dari agen.

## Kriteria lolos

- Slug pada chain ada di manifest atau fallback jalan tanpa 404 berulang.
- `model_health.last_probe_at` terbarui; probe terjadwal tiap interval_min.

## Referensi

- `core/nimmesh/adapters/` — chat.py dan embeddings.py (HTTP murni).
- `tools/probe_endpoints.py` — probe CLI manifest vs chain.
- `config/swarm_config.yaml` `models:` — SSOT chain per role.
