# RESEARCH_DEEP_DIVE.md — Riset Mendalam Teknik Optimasi & Arsitektur Sistem

**Versi:** 1.0.0 (Draft Perencanaan — Fase 0 Riset & Rekayasa)  
**Status:** Pedoman teknis untuk optimasi sistem AI Multi-Agent Swarm.  
**Lokasi root proyek:** `/mnt/DATA/sendiri/Real_AI_System`  
**Tanggal:** 21 Desember 2026

---

## 1. Kimi K3.1 Pro — Optimasi untuk 3D Asset Generation Massive & Detailed

### 1.1 Spesifikasi Model (Terverifikasi via build.nvidia.com)

| Spesifikasi | Nilai |
|-------------|-------|
| Developer | Moonshot AI |
| Total Parameters | 2.8 × 10¹² (2.8T) |
| Active Parameters | 1.04 × 10¹¹ (104B) |
| Context Window | 1,048,576 tokens (1M) |
| Model Type | VLM (Vision-Language Model) |
| Structured Output | ✅ Supported |
| Function Calling | ✅ Supported |
| Reasoning | ✅ Supported |
| Benchmark (Terminal-Bench 4.0) | 65.7% |
| Benchmark (BenchCAD 1,000-file) | 92.7% Voxel IoU with tools; 72.8% without tools |
| Benchmark (OfficeQA Pro v2) | 64.4 |
| License | Kimi K3.1 Pro License (commercial/non-commercial) |

### 1.2 Mengapa Kimi K3.1 Pro untuk 3D Asset?

Kimi K3.1 Pro adalah model yang **didesain khusus untuk agentic coding dan 3D modeling**. Hal ini membuatnya ideal untuk mengendalikan Blender MCP melalui Python API. Keunggulan utama:

1. **1M token context window** — dapat memuat skrip Blender yang besar, dokumentasi Geometry Nodes lengkap, dan riwayat eksekusi tanpa overflow.
2. **Structured Output** — output JSON terstruktur yang valid via Instructor + Pydantic, tidak ada parsing JSON mentah.
3. **Function Calling** — dapat memanggil fungsi Blender MCP secara terstruktur (create_object, set_material, render, dll.).
4. **Reasoning mode** — dapat merencanakan langkah demi langkah pembuatan aset 3D kompleks sebelum dieksekusi.
5. **BenchCAD 92.7% Voxel IoU** — terbukti mampu menghasilkan geometri 3D yang akurat.

### 1.3 Teknik Optimasi Kimi K3.1 Pro untuk 3D Asset

#### 1.3.1 Prompt Engineering untuk 3D Asset

Kimi K3.1 Pro harus menerima prompt yang terstruktur dengan komponen berikut:

```
<system>
Anda adalah ahli Blender 3D Artist dengan keahlian Geometry Nodes, Shader Nodes PBR, dan Python API Blender.
Tugas Anda: Membuat aset 3D game-ready dengan topologi bersih, UV map rapi, dan material PBR realistis.

Panduan Output:
1. Hasilkan skrip Python Blender yang lengkap dan dapat dieksekusi langsung.
2. Gunakan Geometry Nodes untuk generasi geometris prosedural.
3. Gunakan Shader Nodes PBR untuk material (Principled BSDF).
4. Pastikan mesh watertight, polycount optimal, dan UV map tidak overlapping.
5. Output harus dalam format JSON yang valid sesuai skema yang diberikan.
6. Sertakan kompen pada setiap blok kode untuk dokumentasi.
</system>

<user>
Buat aset 3D: [nama aset]
Spesifikasi:
- Jenis: [crate/barrel/tree/rock/chest/dll]
- Polycount target: [max 5000 tris untuk aset kecil, 20000 untuk aset besar]
- Material: [logam/kayu/batu/kaca/kain]
- Warna utama: [hex code]
- Detail tambahan: [korosi/kotak/kerusakan/dll]
- Output: .glb dengan texture PBR (albedo, normal, roughness, metallic)
</user>
```

#### 1.3.2 Dynamic Prompt Compiler

Sistem harus memiliki Dynamic Prompt Compiler yang merakit prompt mikro berdasarkan:
- Tipe aset (crate, barrel, tree, rock, chest, building, vehicle, character)
- Tingkat detail (low-poly, mid-poly, high-poly)
- Target platform (mobile, PC, console, VR)
- Style guide (realistic, stylized, cartoon, pixel-art)

#### 1.3.3 Auto-Replanning untuk 3D Asset

Jika Blender MCP mengembalikan error atau Trimesh menolak mesh:
1. Kimi K3.1 Pro menerima pesan error dan detail validasi Trimesh.
2. Model merencanakan ulang langkah pembuatan mesh.
3. Jika gagal 3 kali, dialihkan ke worker lain atau alternative asset generator.

---

## 2. Blender Geometry Nodes — Teknik untuk Aset 3D Massive & Detailed

### 2.1 Arsitektur Geometry Nodes Pipeline

Berdasarkan dokumentasi Blender 5.3, Geometry Nodes memungkinkan manipulasi geometris prosedural. Pipeline yang direkomendasikan:

```
Input Mesh/Primitive
    ↓
[Set Position] → Deformasi bentuk dasar
    ↓
[Subdivide Mesh] → Tingkatkan resolusi mesh
    ↓
[Displace Geometry] → Tambahkan detail permukaan menggunakan noise texture
    ↓
[Mesh to Points] → Konversi ke titik untuk instancing
    ↓
[Instance on Points] → Tambahkan detail kecil (batu, daun, kerusakan)
    ↓
[Set Material] → Assign material PBR
    ↓
Output → .glb
```

### 2.2 Node-node Geometry Nodes yang Wajib Digunakan

| Node | Fungsi | Use Case |
|------|--------|----------|
| `Mesh to Points` | Konversi mesh ke titik | Instancing detail kecil |
| `Instance on Points` | Instance objek pada titik | Menambahkan batu, daun, kerusakan |
| `Distribute Points in Volume` | Distribusi titik dalam volume | Pengaturan objek dalam ruang |
| `Distribute Points on Faces` | Distribusi titik pada wajah | Tekstur permukaan |
| `Displace Geometry` | Geser posisi berdasarkan texture | Detail permukaan (batu, kayu) |
| `Subdivide Mesh` | Tingkatkan resolusi mesh | Mesh lebih halus |
| `Merge by Distance` | Gabungkan titik terdekat | Optimasi mesh, hapus duplikasi |
| `Set Material` | Assign material | Material PBR per bagian |
| `Set Shade Smooth` | Shading halus | Tampilan realistik |
| `Capture Attribute` | Tangkap atribut untuk digunakan kemudian | Kontrol detail berdasarkan lokasi |
| `Store Named Attribute` & `Named Attribute` | Simpan dan ambil atribut | Data kustom per vertex/edge/face |

### 2.3 Teknik Optimasi Mesh untuk Game

| Teknik | Deskripsi | Target |
|--------|-----------|--------|
| **Decimate Modifier** | Kurangi polygon tanpa kehilangan bentuk | Max 5000 tris (aset kecil), 20000 (aset besar) |
| **Merge by Distance** | Hapus vertex duplikat | Mesh clean, tidak ada artifact |
| **Shade Smooth** | Shading halus tanpa menambah polygon | Tampilan realistik dengan polycount rendah |
| **Normal Map** | Detail permukaan tanpa geometri tambahan | Detail tinggi, performa baik |
| **LOD (Level of Detail)** | Beberapa versi mesh dengan detail berbeda | Optimalisasi performa game |
| **UV Unwrapping** | Pemetaan UV yang efisien | Tidak ada overlapping, texel density konsisten |

### 2.4 Shader Nodes PBR untuk Material Realistik

| Node | Fungsi | Parameter Penting |
|------|--------|-------------------|
| `Principled BSDF` | Shader utama PBR | Base Color, Metallic, Roughness, Normal, IOR |
| `Image Texture` | Tekstur dari file | Albedo, Normal, Roughness, Metallic, AO |
| `Mix RGB` | Campur dua tekstur | Layering tekstur (korosi, kotak) |
| `Color Ramp` | Kontrol kontras tekstur | Masking detail |
| `Noise Texture` | Noise prosedural | Detail permukaan alami |
| `Bump` / `Normal` | Detail permukaan tanpa geometri | Detail mikro |
| `Mapping` | Transformasi UV | Skala, rotasi, lokasi tekstur |

### 2.5 Pipeline Pembuatan Aset 3D Lengkap

```
1. Kimi K3.1 Pro merencanakan aset (bentuk, detail, material)
2. Kimi K3.1 Pro menghasilkan skrip Python Blender dengan Geometry Nodes
3. Blender MCP mengeksekusi skrip:
   a. Buat primitif dasar (kubus, silinder, bola, dll.)
   b. Terapkan Geometry Nodes untuk detail geometris
   c. Terapkan Subdivision Surface untuk resolusi
   d. Terapkan Displace Geometry untuk detail permukaan
   e. Buat UV map otomatis (Smart UV Project)
   f. Buat material PBR dengan Shader Nodes
   g. Render pratinjau 4 sudut (azimut 45/135/225/315)
4. Trimesh memvalidasi .glb (watertight, polycount, bounding box)
5. Agen Vision (nemotron-3.5-super-vl) menilai hasil render
6. Jika lolos → aset final; jika gagal → Kimi K3.1 Pro merevisi skrip
```

---

## 3. Teknik Optimasi Sistem Lainnya

### 3.1 2D Image & Tekstur — Pollinations.ai FLUX

| Teknik | Deskripsi |
|--------|-----------|
| **Prompt Engineering** | Prompt spesifik untuk tekstur (seamless, tileable, PBR-ready) |
| **Negative Prompt** | Hindari artefak, watermark, teks, blur |
| **Upscaling** | Tingkatkan resolusi tekstur untuk detail tinggi |
| **Seamless Tiling** | Tekstur yang dapat diulang tanpa terlihat join |
| **PBR Map Generation** | Albedo, Normal, Roughness, Metallic dari satu prompt |

### 3.2 Video & Animasi — Blender Camera Rig + FFmpeg

| Teknik | Deskripsi |
|--------|-----------|
| **Camera Rig** | Kamera dengan path animasi untuk shot cinematic |
| **Keyframe Animation** | Animasi objek dan kamera |
| **Render Layers** | Pisahkan objek untuk komposisi nanti |
| **FFmpeg Encode** | H.264/H.265, 1080p/60fps, bitrate optimal |
| **Proxy Workflow** | Render rendah resolusi untuk preview, tinggi untuk final |

### 3.3 Audio & TTS — edge-tts + FFmpeg

| Teknik | Deskripsi |
|--------|-----------|
| **Voice Selection** | Pilih suara yang sesuai karakter (priawan, pria, anak, tua) |
| **SSML** | Kontrol jeda, intonasi, kecepatan bicara |
| **Audio Normalization** | Volume konsisten antar klip |
| **Background Noise Removal** | Bersihkan audio dari noise |
| **Spatial Audio** | Pemanen suara untuk game 3D |

---

## 4. Aspek Sistem yang Perlu Diperhatikan

### 4.1 Memori dan Konteks

| Masalah | Solusi |
|---------|--------|
| Context window overflow (1M token) | Context compression, memory pruning, selective context |
| Memory bloat selama 12 jam | Decay job, archive entri lama, VACUUM SQLite |
| Vector store bloat | Dedup cosine ≥0.95, decay score <0.15 → arsip |

### 4.2 Sumber Daya Lokal

| Masalah | Solusi |
|---------|--------|
| RAM habis | Semaphore max 2-3 worker, stream-to-disk, jangan muat base64 utuh |
| Disk penuh | Purge tmp, kompres log, kuota per modality |
| Thermal throttling | Jeda job CPU berat, night-shift media opsional |
| Zombie process | Watchdog reaper 60 detik, SIGKILL process-group |

### 4.3 Keandalan 12 Jam

| Metrik | Target |
|--------|--------|
| Uptime | ≥ 99% |
| Tugas selesai tanpa intervensi | ≥ 95% |
| Pemulihan crash Blender MCP | < 30 detik |
| Pemulihan restart sistem | < 60 detik |
| JSON parsing error | 0% |
| Tugas diulang dari nol | 0% |

---

## 5. Rekomendasi Implementasi

### 5.1 Urutan Prioritas

1. **Fase 0-1:** Fondasi (config, NIM client, Pollinations client, edge-tts client)
2. **Fase 2-3:** Orchestrator, DAG, Blackboard, Worker base
3. **Fase 4:** Pabrik aset (2D Pollinations, 3D Blender MCP, Video Blender+FFmpeg, Audio edge-tts)
4. **Fase 5-7:** Memori, skill system, endurance, testing

### 5.2 Dependensi Sistem (Tanpa Kode .py)

| Dependensi | Versi | Fungsi |
|------------|-------|--------|
| Python | 3.15.2 | Bahasa implementasi |
| Blender | 5.3+ | 3D modeling, Geometry Nodes, Shader Nodes |
| FFmpeg | 6.0+ | Video/audio encode |
| edge-tts | 7.4.2 | TTS neural Microsoft Edge |
| httpx | 0.28.1 | HTTP client async |
| pydantic | 2.14.4 | Structured output validation |
| instructor | 1.18.0 | Auto-retry structured output |
| trimesh | 5.2.5 | 3D mesh validation |
| mcp | 2.4.0 | Model Context Protocol |
| playwright | 1.66.0 | Browser automation |
| pyautogui | - | Desktop automation |
| fastapi | 0.165.2 | Backend API |
| uvicorn | 0.55.0 | ASGI server |
| streamlit | - | UI dashboard |
| sqlite-vec | - | Vector store dalam SQLite |
| pillow | - | Image processing |
| psutil | - | System monitoring |
| python-dotenv | 1.2.4 | .env loader |
| PyYAML | 6.0.3 | Config YAML |

---

## 6. Kesimpulan

Arsitektur yang diusulkan mengganti GenAI NIM yang error 404 dengan solusi lokal yang stabil dan gratis. Kimi K3.1 Pro sebagai otak utama dengan 1M context window dan kemampuan coding/3D yang terverifikasi (BenchCAD 92.7%) adalah pilihan yang tepat untuk mengendalikan Blender MCP. Geometry Nodes + Shader Nodes PBR memungkinkan pembuatan aset 3D game-ready dengan topologi bersih dan material realistis. edge-tts memberikan TTS berkualitas berbayar secara gratis. FFmpeg memberikan encode video yang konsisten. Semua ini terintegrasi dalam arsitektur multi-agent swarm yang dirancang untuk stabilitas 12 jam/hari.

---

*Dokumen ini adalah riset teknis mendalam yang mendukung ARCHITECTURE.md. Tidak ada kode .py yang ditulis.*

---

## 7. Riset w6 (28 Des 2026) — Verifikasi NIM + Gap GPT-6.3 Astra + Lapisan Ensemble

### 7.1 Verifikasi Langsung Katalog build.nvidia.com (28 Des 2026)

Seluruh slug dikonfirmasi langsung ke halaman model + katalog publik + agregator
free-tier (itsfree.ai). Hasil per 28 Des 2026:

| Slug | Status hosted gratis | Catatan |
|------|---------------------|---------|
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | ✅ Free Endpoint | VLM agentic/coding/tool-call; early-access reasoning |
| `nvidia/nemotron-3-ultra-550b-a55b` | ✅ Free Endpoint | 561B hybrid Mamba-Transformer MoE, 1M ctx; **structured output TIDAK didukung**; sampel resmi `chat_template_kwargs {"thinking": true}` + `max_tokens 16384`; stream memuat `reasoning_content` |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | ✅ Free Endpoint | MoE 30B-A3B tercepat; structured output ✅ |
| `nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` | ✅ Free Endpoint | omni (video+audio+image+text); sampel `reasoning_budget 16384`, `max_tokens 65536`; structured output TIDAK didukung |
| `moonshotai/kimi-k3.1-pro` | ✅ Free Endpoint | Terminal-Bench 4.0 65.7% (§1) |
| `minimaxai/minimax-m3.1-flash` | ✅ Free Endpoint | cepat, hemat |
| `perplexity-ai/perplexity-decider-v1.3` | ✅ Free Endpoint | model keputusan/routing |
| `nvidia/nemotron-3.5-decision-8b` | ✅ Free Endpoint | klasifikasi/routing/scoring terstruktur |
| `nvidia/llama-3.2-nv-embedqa-1b-v2` | ✅ Free Endpoint | embedding retrieval — **primary embed w6** |
| `snowflake/arctic-embed-l` | ✅ Free Endpoint | fallback embed |
| `qwen/qwen4-35b-a3b` | ✅ **Diverifikasi panggilan nyata oleh pemilik repo** (29 Des 2026) | structured output + function calling + reasoning, 1M ctx; workhorse w6.1 (render tag halaman tidak konsisten — panggilan sukses menang) |
| `nvidia/embed-qa-4` | ❌ Halaman 404 | **dibuang** (slug lama mati) |
| `nvidia/nemotron-3.5-embed-8b` / `-1b` | ❌ Download-only (tanpa hosted gratis) | **dibuang** — inilah salah-konfigurasi w5: memori 3-lapis selalu jatuh diam-diam ke hashing 512-dim lokal |
| `nvidia/nemoguard-jailbreak-detect-v1` | ❌ Tidak ditemukan | diganti `nvidia/llama-3.1-nemoguard-8b-content-safety` — slug yang BENAR-BENAR ada di katalog (koreksi w6.2: klaim awal "content-control" ternyata 404; Free Endpoint ADA namun berstatus deprecated — heuristik tetap primus) |

Batas free tier (forum NVIDIA, Des 2026): **40 RPM/key/model, tanpa billing per
token**; kenaikan RPM tidak bisa diminta di free tier. Implikasi: 5 key → 200
RPM agregat; limiter AIMD + gap jitter tetap primer.

**Kesalahan interpretasi lama yang DIPERBAIKI w6:**
1. "Ada di katalog = bisa dipakai" → SALAH: `nemotron-3.5-embed-8b` terdaftar
   tetapi download-only. Solusi: `tools.probe_endpoints --live` melakukan 1
   panggilan nyata per model (chat 1-token + embed ping) — manifest saja tidak
   cukup. Exit code 2 = manifest OK tapi panggilan nyata gagal.
2. "Timeout = model jelek" → SALAH: model thinking (Ultra/Omni) menghasilkan
   `reasoning_content` menit-jumlah. Solusi: adapter mengumpulkan
   `reasoning_content` (keepalive stream + data diagnostik) dan timeout
   disesuaikan (read 240 s, idle 120 s, max 420 s).
3. `max_tokens` besar = lebih baik → SALAH: 24000 melampaui batas beberapa
   model (400). Solusi: `models.model_params` per-model `max_tokens_cap` +
   merge kwargs (thinking/budget) — nilai dari sampel resmi tiap model.

### 7.2 Target Gap: GPT-6.3 Astra (OpenAI, 11 Des 2026)

Model pembanding frontier: rank #1 Vals Index 71.74% (28 benchmark), Artificial
Analysis Intelligence Index 61 (Max), LLM Leaderboard ~57.24 medium-effort /
64.03 max. Multi-agent gratis TIDAK akan mengalahkannya pada benchmark
reasoning murni — tetapi pada **tugas komposit produksi** (kode terverifikasi
sandbox + aset multi-modality + riset + 12 jam daya tahan) sistem ini punya
keunggulan struktural yang model tunggal tidak miliki: eksekusi nyata,
verifikasi nyata, memori lintas-sesi, dan self-healing.

### 7.3 Teknik Test-Time-Compute yang Diimplementasikan (lapisan `ensembles`)

Landasan riset: Self-Consistency (Wang et al. 2022) — mayoritas jawaban setara
   > satu jawaban greedy; Mixture-of-Agents (Wang et al. 2024) — agregasi lintas
   model terbuka menaikkan AlpacaEval/MMLU signifikan; best-of-N + verifier;
   Reflexion (Shinn et al. 2023) — umpan balik kegagalan verbal memperbaiki
   percobaan berikutnya.

| Teknik | Implementasi w6 | Pemakai |
|--------|------------------|---------|
| Cross-model GoT | 3 cabang dekomposisi pakai chain orchestrator/coder/worker | `got_decompose._branch_chains` |
| Multi-judge vote | 3 hakim chain beda → mayoritas, seri→index terkecil | `got_decompose.vote` |
| Self-consistency | n sampel terstruktur → mayoritas hash kanonik | `ensembles.self_consistency` |
| Best-of-N | n draf paralel → hakim JudgeDecision / heuristik utuh-terpanjang | `ensembles.best_of_n` |
| MoA | layer-1 model beda → synthesizer gabung; gagal synth → layer-1 terpanjang | `ensembles.mixture_of_agents` |
| Complexity routing | decision-8b klasifikasi easy/medium/hard/critical → kebijakan n_samples/debate/moa | `ensembles.classify_complexity` + `policy_for` |
| Reflexion coder | kegagalan pytest → prompt kritik-diri → regen in-worker (sebelum requeue pool) | `coder._run` loop |
| Reasoning capture | `delta.reasoning_content` dikumpulkan + keepalive watchdog | `adapters.chat._consume_sse` |

Prinsip gagal-aman: semua jalur ensemble menurun ke panggilan tunggal bila
gate off / model gagal / hasil kosong — perilaku pra-w6 tetap sah.

### 7.4 Bug produksi yang ditemukan (dan dipangkas) oleh test w6

1. **Stale `__pycache__`** — reflexion menulis ulang file berukuran sama dalam
   detik yang sama → pyc lama dianggap valid (invalidasi mtime+size) →
   sandbox menjalankan bytecode LAMA → "perbaikan tidak pernah lulus".
   Perbaikan: `sys.dont_write_bytecode` di runner + pembersihan `__pycache__`
   di bawah workdir node sebelum tiap run sandbox.
2. **Test tergantung lingkungan** — test "tanpa blender" gagal di laptop yang
   MEMILIKI blender (pemilik repo!). Perbaikan: injeksi `BlenderCtl` binary
   mati (`/tidak-ada/...`) — deterministik di mesin mana pun.
3. **Test mem-hardcode nilai SSOT** — 16 file test rusak karena tuning manual
   config. Perbaikan: seluruh assertion ambang diturunkan dari `settings`
   (anti-brittle); E-OBS-03 memakai cermin murni `evaluate()` untuk menghitung
   tally harapan.


### 7.5 Addendum w6.1 (29 Des 2026) — jalan menuju "god of AI" yang jujur

Batas fisis: **tidak ada rekayasa software yang menjamin skor benchmark pihak
ketiga 100%** (soalnya dibuat pihak lain; model gratis punya langit-langkat
masing-masing). Yang BISA dimaksimalkan: test-time-compute + verifikasi nyata
+ pengukuran. w6.1 melengkapi rantai penuhnya:

```
kompleksitas diklasifikasi (decision-8b, saat plan)
  -> disimpan permanen (migrasi 003)
  -> kebijakan per worker (SSOT ensembles.policy)
       hard/critical: auditor = voting mayoritas n-sampel
                      riset   = MoA terstruktur 3-model + synthesizer
                      coder   = best-of-N lintas model, sandbox = juri nyata
  -> diukur (tools/eval.py: single vs sc vs moa, akurasi + biaya)
```

Momentum kualitas datang dari komponen yang model tunggal frontier tidak
punya: **verifikasi eksekusi nyata** (pytest/sandbox), gerbang kritis yang
divote, dan agregasi lintas model. `python -m tools.eval` mengubah klaim
menjadi angka — jalankan sebelum/sesudah setiap tuning policy.


### 7.6 Addendum w6.2 (29 Des 2026) — eskalasi adaptif & koreksi slug

1. **Eskalasi adaptif**: kebijakan ensemble kini fungsi dari (kompleksitas misi,
   attempt node). Gagal sekali -> +1 sampel; dua kali -> +2 (cap 4, hormati 40
   RPM). Ini padanan "verifier-escalation": compute ditambah justru pada titik
   yang terbukti sulit.
2. **Konsensus visual**: rubrik VLM via self-consistency untuk misi sulit —
   VLM tunggal mudah halusinasi; mayoritas lintas sampel jauh lebih stabil.
3. **Koreksi jujur**: slug `content-control` yang saya klaim di w6 ternyata
   404 — slug terverifikasi adalah `nvidia/llama-3.1-nemoguard-8b-content-
   safety` (deprecated tapi hidup). Dokumentasi dikalibrasi ulang; default
   tetap OFF karena heuristik offline-lah yang memutuskan (by design).
