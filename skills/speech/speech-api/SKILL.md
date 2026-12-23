---
name: speech-api
version: "0.1.0"
license: MIT
when_to_use: "Gunakan untuk node asset_audio TTS: pilih voice id-ID-ArdiNeural atau en-US-AriaNeural, atur rate dan volume, normalisasi loudnorm, gate RMS."
description: "SOP TTS lokal edge-tts: voice id-ID dan en-US, parameter rate/volume, normalisasi loudnorm ffmpeg, gate RMS audio_rms_floor_db sebelum lolos."
tools: ["edge-tts", "ffmpeg"]
x-mais:
  category: "speech"
  applies_to_nodes: ["asset_audio"]
  trigger_patterns: ["tts", "edge-tts", "voice", "loudnorm", "rms", "narasi"]
---

# Speech API — SOP TTS Lokal

## Kapan dipakai

Node `asset_audio`: narasi, dialog, atau efek suara ucapan yang harus
dihasilkan lokal tanpa API berbayar.

## Langkah

1. Pilih voice dari settings (SSOT), jangan hardcode:
   - Indonesia: `id-ID-ArdiNeural` (default voice_id_id).
   - Inggris: `en-US-AriaNeural` (default voice_id).
2. Siapkan teks: pecah per kalimat <= 250 karakter agar stream stabil;
   hilangkan markdown, emoji, dan karakter yang di-skip TTS.
3. Jalankan `edge-tts` via `core/edge_tts_client.py`: fresh process per job,
   `-nostdin` tidak berlaku di sini tapi hard timeout `tts_s` wajib.
4. Parameter prosodi dari config: `rate` dan `volume` (default "+0%");
   ubah hanya lewat swarm_config.yaml, bukan di kode.
5. Normalisasi loudness dengan ffmpeg:
   `ffmpeg -nostdin -i in.mp3 -af loudnorm=I=-16:TP=-1.5:LRA=11 out.wav`.
6. Gate kualitas: hitung RMS; audio di bawah `audio_rms_floor_db` (-60 dB)
   dianggap hening/siluman -> gagal dan regenerasi (maksimal regen_max).
7. Simpan hasil ke `workspace/assets/audio/<name>/`; catat artifact
   (kind wav/mp3, sha256, bytes) plus durasi untuk cek video_min_duration.
8. Verifikasi durasi dan sample rate dengan ffprobe; sample rate 24 kHz
   cukup untuk narasi, 48 kHz bila disuruh mixing lanjutan.

## Kriteria lolos

- RMS di atas lantai, durasi sesuai naskah, loudness sekitar -16 LUFS.
- File artifact valid (magic bytes audio) dan sha256 tercatat.

## Referensi

- `core/edge_tts_client.py` — wrapper subprocess edge-tts.
- `core/ffmpeg_ctl.py` — encode + loudnorm.
- `config/swarm_config.yaml` `models.edge_tts` — parameter voice.
