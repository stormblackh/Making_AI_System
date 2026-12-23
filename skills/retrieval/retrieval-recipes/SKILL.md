---
name: retrieval-recipes
version: "0.1.0"
license: MIT
when_to_use: "Gunakan saat mencari memori misi lama sebelum memutuskan: episodic search, gate semantic cache 0.98, namespace embed anti-drift, dan resep query hemat token."
description: "SOP pencarian memori 3 lapis: episodic search semantik, gate semantic cache 0.98, namespace embed anti-drift, filter kind episodic/procedural/negative."
tools: ["memory"]
x-mais:
  category: "retrieval"
  applies_to_nodes: ["research"]
  trigger_patterns: ["episodic", "semantic cache", "namespace", "pencarian memori", "decay"]
---

# Retrieval Recipes — SOP Pencarian Memori

## Kapan dipakai

Sebelum riset/keputusan berat: cek apakah swarm sudah pernah menyelesaikan
hal serupa; juga saat menyusun context pack untuk worker.

## Langkah

1. Susun query natural language padat istilah (nama domain + intent),
   bukan kalimat panjang; embedding hashing dan NIM sama-sama lebih tajam
   pada query pendek kaya kata kunci.
2. Cari memori: `EpisodicMemory.search(query, k=3, min_cos=0.60)`; kandidat
   diurut cosine menurun; naikkan `use_count` otomatis untuk yang kena.
3. Filter kind sesuai kebutuhan:
   - `episodic` — jejak misi dan outcome.
   - `procedural` — resep/solusi terbukti (pasangan skill system).
   - `negative` — kegagalan yang harus dihindari.
4. Namespace anti-drift (E-MEM-04): hasil pencarian hanya valid bila vektor
   query dan vektor episode satu namespace; simpan `embedder.last_namespace`
   ke kolom `memory_vectors.embed_model` setiap upsert.
5. Semantic cache gate 0.98 (bukan fuzzy lebar): hanya prompt yang praktis
   identik yang boleh hit; beda satu kata berarti miss dan fresh call.
6. Bila hasil lemah (cosine semua < min_cos): jangan paksai; tulis memori
   baru setelah task selesai supaya index vektor makin kaya.
7. Decay menjaga kualitas: episode skor rendah usia tua terarsip otomatis;
   jangan bergantung pada memori ber-skor decay di bawah archive_below.
8. Hemat token: hasil pencarian dipangkas jadi bullet di `ContextPack.
   memory_hits` (judul + satu kalimat), isi penuh dibaca on-demand.

## Kriteria lolos

- Query berulang menemukan episode relevan pada percobaan pertama.
- Tidak pernah mencampur vektor lintas namespace dalam satu hasil.

## Referensi

- `core/memory/episodic.py` — search + bump use_count.
- `core/memory/cache.py` — semantic cache gate 0.98.
- `SCHEMAS_AND_STATE.md` section 9-10 — decay dan cache.
