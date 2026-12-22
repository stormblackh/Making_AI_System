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
