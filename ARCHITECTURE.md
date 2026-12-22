# ARCHITECTURE.md — Blueprint Sistem AI Multi-Agent Swarm (Produksi Lokal 12 Jam/Hari)

**Versi:** 2.0.0 (Draft Perencanaan — Fase 0 Riset & Rekayasa)  
**Status:** Siap menjadi pedoman mutaal fase coding.  
**Bahasa implementasi:** Python 3.11+ (terdeteksi Python 3.15.2 di lingkungan ini)  
**Lokasi root proyek:** `/mnt/DATA/sendiri/Real_AI_System`  
**Endpoint NVIDIA NIM terverifikasi:** `https://nvidia.com/v1` (HTTP 200, diverifikasi via `curl` Shell dengan API Key)  
**Endpoint alternatif gratis:** `https://gen.pollinations.ai` (OpenAI-compatible, FLUX, TTS, Video, 3D, Embedding)  
**Tanggal verifikasi:** 21 Desember 2026  
**Peringatan:** JANGAN menggunakan endpoint GenAI `nvidia.com` maupun model `trellis.2`, `FLUX.1-schnell`, `cosmos3-nano`, atau `magpie-tts` di server NIM (sudah diverifikasi mengembalikan HTTP 404 / self-host only).

---

## 1. Ringkasan Eksekutif

Sistem ini adalah **AI Multi-Agent Swarm otonom tingkat produksi** yang berjalan **lokal di satu laptop**, beroperasi **nonstop 12 jam/hari**, dan memproduksi tiga kelas output: **kode**, **riset mendalam**, dan **aset game (2D, 3D, video, audio)**.

Sistem menggandeng **NVIDIA NIM** (untuk LLM/VLM/Embedding via `https://nvidia.com/v1`) dengan **Pollinations.ai** (untuk 2D image gratis via FLUX), serta **edge-tts** dan **FFmpeg** (untuk audio/video lokal 100% gratis), dan **Blender MCP + Geometry Nodes** (untuk 3D presisi tanpa mengandalkan GenAI 3D yang error 404).

16 Pilar Kapabilitas Wajib:

1. Zero-Manual Auto-Abstraction, Penalaran & Chain-of-Thought Dinamis
2. Hierarki Komando Swarm Fleksibel (`config/swarm_config.yaml`)
3. Autonomous Software Engineering & Isolated Sandbox
4. Visual & Computer Use Engine (`Observe → Decide → Act → Verify`)
5. Deep Research & Multi-Modal Document Intelligence
6. Full-Stack Game & Multimedia Asset Factory (100% Gratis & Bebas 404)
7. Manajemen 5-Key Pool & 12-Hour Endurance Engine
8. Durable Execution & Crash Recovery (`DBOS` + SQLite + Session Memory)
9. 3-Layer Self-Evolving Memory & Dynamic Skill System (`SKILL.md`)
10. Strict Structured Outputs & Guardrails
11. Git Auto-Checkpoint & Rollback Safety Net
12. Telemetry, Executive Summary & Storage Garbage Collection
13. Decoupled Visual UI (Streamlit Dashboard) & External IDE MCP Server
14. Comprehensive Edge-Case Engineering

---

## 2. Hasil Verifikasi Teknikal (Shell + API Key + Dokumentasi Resmi)

### 2.1 Endpoint NVIDIA NIM (Terverifikasi via curl + API Key)

| Item | Nilai |
|------|-------|
| Base URL chat (OpenAI-compatible) | `https://nvidia.com/v1` |
| Path utama | `/chat/completions`, `/embeddings`, `/models` |
| Base URL embeddings | `https://nvidia.com/v1` |
| Auth | `Authorization: Bearer <NVIDIA_API_KEY>` |
| Status koneksi | HTTP 200 (terverifikasi via `curl` dengan API Key) |
| Rate limit free tier | ~40 RPM per model per key |
| Billing | Tanpa per-token billing; tanpa kredit |
| Discovery endpoint | `GET /models` (OpenAI-compatible) |

> ⚠️ **Penting:** Base URL adalah `https://nvidia.com` (bukan `integrate.api.nvidia.com/v1`). Model GenAI (trellis.2, FLUX.1-schnell, cosmos3-nano, magpie-tts) **TIDAK tersedia** sebagai hosted endpoint gratis via NIM (HTTP 404). Diganti dengan solusi lokal + Pollinations.ai.

### 2.2 Model Aktif via NVIDIA NIM (Terverifikasi via curl + API Key)

| Model ID | Pemilik | Konteks | Tipe | Peran di Sistem |
|----------|---------|---------|------|-----------------|
| `nvidia/nemotron-3-ultra-550b-a55b` | nvidia | 1M | LLM | Supreme Brain (Otak Utama) |
| `nvidia/nemotron-3.5-super-vl-120b-a12b` | nvidia | 1M | VLM | Division Critic VLM (Inspeksi visual 4 sudut 3D/UI) |
| `moonshotai/kimi-k3.1-pro` | moonshotai | 1,048,576 | VLM | Worker Coding & Blender utama |
| `qwen/qwen4-35b-a3b` | qwen | 1,048,576 | VLM | Worker Coding & Blender / Critic kode |
| `nvidia/nemotron-3.5-lightning-30b-a3b` | nvidia | — | LLM | Worker swarm umum / Adaptive Reasoning Routing ringan |
| `nvidia/nemotron-3.5-decision-8b` | nvidia | — | LLM | Router / Dispatcher / Arbitr murah |
| `nvidia/embed-qa-4` | nvidia | — | Embedding | Embedding utama |
| `nvidia/cosmos-reason2-8b` | nvidia | — | Video reasoning | Alternatif video reasoning (jika diperlukan) |
| `nvidia/riva-translate-4b-instruct-v2` | nvidia | — | Translation | Alternatif audio/terjemahan (jika diperlukan) |

### 2.3 Model TIDAK Tersedia sebagai Hosted Endpoint Gratis (HTTP 404)

| Model yang Direncanakan | Status via NIM | Solusi Alternatif |
|-------------------------|----------------|------------------|
| `microsoft/trellis.2` | ❌ HTTP 404 | Blender MCP + Geometry Nodes (3D presisi, game-ready) |
| `black-forest-labs/flux_1-schnell` | ❌ HTTP 404 | Pollinations.ai API (FLUX gratis, OpenAI-compatible) |
| `nvidia/cosmos3-nano` | ❌ HTTP 404 | Blender MCP + FFmpeg (video 1080p/60fps) |
| `nvidia/magpie-tts-multilingual` | ❌ HTTP 404 | edge-tts (Microsoft Edge Neural TTS, 100% lokal, gratis) |

**Keputusan arsitektural:** Endpoint GenAI NIM (2D/3D/Video/Audio) **TIDAK digunakan**. Diganti dengan solusi lokal + Pollinations.ai yang stabil dan gratis.

### 2.4 NVIDIA Blueprints Referensi

Berikut blueprint resmi NVIDIA yang menjadi referensi arsitektur sistem ini:

| Blueprint | Deskripsi | Relevansi untuk MAIS Swarm |
|-----------|-----------|---------------------------|
| **NemoClaw for Hermes Agent** | Deploy Hermes agents that learn from team workflows, create reusable skills, and get better with every interaction | **Dasar Dynamic Skill System** - agen menulis SKILL.md baru dari solusi yang terbukti |
| **NemoClaw for LangChain Deep Agents Code** | Run open-source Deep Agents Code, tuned for Nemotron 3 Ultra, to plan, edit and test code with enterprise governance | Referensi untuk Autonomous Software Engineering & Isolated Sandbox |
| **NVIDIA NemoClaw for Agent Optimization** | Find agent failures in agent traces, build task-specific evaluations, and validate harness changes | Basis untuk trace recorder dan self-healing |
| **Nsight Copilot - AI Code Assistant** | Deploy a self-hosted MCP server that grounds AI coding assistants in authoritative documentation | Referensi untuk MCP Server Mode (untuk OpenCode/Kilo Code) |
| **NVIDIA Deep Researcher Agent** | AI agents that connect, retrieve, and reason on enterprise data | Referensi untuk Deep Research & Multi-Modal Document Intelligence |
| **Nemotron Voice Agent** | Build Real-Time, Multimodal Voice Agents with NVIDIA Nemotron NIM | Referensi untuk Audio & NPC Voice Factory |
| **NVIDIA Omniverse DSX Blueprint** | Design, simulate, and optimize AI factory infrastructure with digital twins | Referensi untuk 3D Asset Factory & Blender MCP |
| **Build a RAG Pipeline Blueprint** | Semantic search across multimodal enterprise data with NVIDIA NeMo Retriever | Referensi untuk Memori Vektor & Semantic Caching |
| **Build a Video Search and Summarization (VSS) Agent** | Ingest massive volumes of video and extract insights | Referensi untuk Video & Cutscene Factory |

---

## 3. Arsitektur Tinggi (Diagram Mermaid)

```mermaid
flowchart TD
    subgraph USER ["👤 Pengguna (Lokal)"]
        U1[Input: 1 kalimat ide kasar / tugas]
        U2[Streamlit Dashboard\nChat, Preview, Monitor]
    end

    subgraph CONFIG ["⚙️ Konfigurasi (Config-Driven)"]
        CFG[config/swarm_config.yaml]
        KEYS[5x NVIDIA NIM API Key Pool\n.env — DIAMkan]
        POLL[Pollinations.ai API Key\n.env — DIAMkan]
    end

    subgraph NIM ["☁️ Dual-Endpoint NVIDIA NIM\nhttps://nvidia.com/v1"]
        NIM1[Endpoint A — LLM/VLM/Embedding\n/chat/completions, /embeddings, /models\nTimeout: 60–120s]
    end

    subgraph POLL ["🌸 Pollinations.ai\nhttps://gen.pollinations.ai/v1"]
        POLL1[Endpoint B — 2D Image (FLUX)\nOpenAI-compatible, gratis tier]
        POLL2[Embeddings, Text, Audio, Video, 3D\nOpenAI-compatible API]
    end

    subgraph LOKAL ["🏠 Lokal 100% Gratis"]
        L1[edge-tts\nMicrosoft Edge Neural TTS\nBahasa Indonesia + Inggris]
        L2[FFmpeg\nVideo encode, audio process, mixing]
        L3[Blender MCP + Geometry Nodes\n3D modeling, PBR material, render 4 sudut]
        L4[MoviePy / Manim\nMotion graphics, animasi matematis]
    end

    subgraph SUPREME ["🧠 Supreme Orchestrator (Otak Utama / CEO)"]
        S1[Model: nemotron-3-ultra-550b-a55b\nFallback: moonshotai/kimi-k3.1-pro]
        S2[Auto-Abstraction: Tree-of-Thoughts\n3 opsi arsitektur → Self-Consistency Voting]
        S3[Hierarchical Task Decomposition (HTN) → DAG]
        S4[Adaptive Reasoning Routing\nRingan → decision-8b/lightning-30b; Berat → ultra-550b/kimi-k3.1-pro]
        S5[Evidence-Based Reflection Loop\nBukti eksekusi nyata, bukan asumsi teks]
        S6[Auto-Replanning jika sub-agen buntu]
        S7[Shared Blackboard State Monitor]
        S8[Eskalasi darurat hanya (~5% total token)]
    end

    subgraph CRITICS ["⚖️ Division Heads / Critics (4 agen)"]
        C1[nemotron-3.5-super-vl-120b-a12b\nInspeksi visual 4 sudut 3D/UI]
        C2[moonshotai/kimi-k3.1-pro\nAudit kode & logika]
        C3[qwen/qwen4-35b-a3b\nAudit kode & logika alternatif]
        C4[nemotron-3.5-super-vl-120b-a12b\nAudit aset multimedia]
    end

    subgraph WORKERS ["👷 Specialist Worker Swarm (12 agen)"]
        W1[Coding & Blender\nkimi-k3.1-pro, qwen4-35b-a3b]
        W2[Pabrik Aset 2D\nPollinations FLUX (gratis)]
        W3[Pabrik Aset 3D\nBlender MCP + Geometry Nodes\nKimi K3.1 Pro mengendalikan]
        W4[Pabrik Video\nBlender Camera Rig + FFmpeg\n1080p/60fps]
        W5[Pabrik Audio\nedge-tts (Microsoft Edge Neural)\n100% lokal, gratis]
        W6[Riset\nnemotron-3.5-super-vl-120b-a12b]
        W7[Computer Use\nPlaywright + PyAutoGUI + MSS + VLM]
        W8[Memory\nEmbedding + Vector Store]
        W9[Sandbox\nIsolated code execution]
        W10[Blender MCP\nObjek, material, kamera, render]
        W11[Filesystem MCP\nPath-traversal guardrails]
        W12[Auto-Authoring\nMenulis SKILL.md dari solusi sukses]
    end

    subgraph INFRA ["🏠 Infrastruktur Lokal"]
        DBOS[DBOS + SQLite WAL\nTransactional Checkpointing]
        INST[Instructor + Pydantic\nStrict Structured Outputs]
        SANDBOX[NemoClaw Sandbox\nEksekusi kode terisolasi]
        MCPB[Blender MCP\nRender 4 sudut, auto-rigging, Geo Nodes]
        MCPF[Filesystem MCP\nPath-traversal guardrails]
        TRI[Trimesh\nFast Headless 3D Pre-Validation]
        LRG[Local Resource Guard\nSemaphore max 2–3 worker berat]
        PLAY[Playwright\nHeadless browser]
        AUTO[PyAutoGUI + MSS\nDesktop/GUI control]
        EDGE[edge-tts\nTTS lokal]
        FFM[FFmpeg\nVideo/Audio encode, mixing]
    end

    subgraph SKILL ["📚 Dynamic Skill System"]
        SK[skills/<kategori>/SKILL.md\nDynamic Loader + Auto-Authoring]
        IDX[skills/index.yaml]
    end

    subgraph MEM ["🧠 Memori 3 Lapis (nemo-rl-session-memory)"]
        M1[session_state.md]
        M2[timeline.md]
        M3[files.md]
        M4[handoff.md]
        VM[Vector Store\nsqlite-vec / ChromaDB / SQLite fallback]
    end

    subgraph UI ["🖥️ UI & External Integration"]
        ST[Streamlit Dashboard\nDAG graph, key quota, chat, preview galeri 3D/video/audio]
        MCP[MCP Server Mode\nOpenCode / Kilo Code integration]
    end

    subgraph OBS ["📊 Observability & Guardrails"]
        OBS1[Prometheus\nMetrics: RPM, latency, error rate, RAM, disk]
        OBS2[Grafana\nDashboard real-time 12 jam operasi]
        OBS3[OpenTelemetry\nDistributed tracing, trace_id, span_id]
        OBS4[NemoGuard Guardrails\nPrompt injection, content safety, topic control]
    end

    U1 --> SUPREME
    U2 --> ST
    ST --> SUPREME
    CFG --> KEYS
    CFG --> POLL
    KEYS --> NIM1
    POLL --> POLL1
    POLL --> POLL2
    SUPREME --> NIM1
    SUPREME --> POLL1
    SUPREME --> CRITICS
    SUPREME --> WORKERS
    CRITICS --> NIM1
    CRITICS --> POLL1
    WORKERS --> NIM1
    WORKERS --> POLL1
    WORKERS --> L1
    WORKERS --> L2
    WORKERS --> L3
    WORKERS --> L4
    WORKERS --> SKILL
    WORKERS --> MCPB
    WORKERS --> MCPF
    WORKERS --> TRI
    WORKERS --> SANDBOX
    WORKERS --> LRG
    WORKERS --> MEM
    WORKERS --> PLAY
    WORKERS --> AUTO
    WORKERS --> EDGE
    WORKERS --> FFM
    WORKERS --> OBS1
    WORKERS --> OBS3
    WORKERS --> OBS4
    SUPREME --> OBS1
    SUPREME --> OBS3
    SUPREME --> OBS4
    CRITICS --> OBS1
    CRITICS --> OBS3
    CRITICS --> OBS4
    NIM1 --> OBS1
    NIM1 --> OBS3
    POLL1 --> OBS1
    POLL1 --> OBS3
    BLIZZARD --> OBS1
    BLIZZARD --> OBS3
    SUPREME --> MEM
    INFRA --> MEM
    SKILL --> IDX
    INST -.->|Validasi semua JSON| SUPREME
    INST -.->|Validasi semua JSON| CRITICS
    INST -.->|Validasi semua JSON| WORKERS
    SUPREME --> ST
    SUPREME --> MCP
    ST -.->|WebSocket real-time| SUPREME
    MCP -.->|MCP protocol| SUPREME

    style SUPREME fill:#1f2937,color:#fff,stroke:#f59e0b,stroke-width:3px
    style CRITICS fill:#374151,color:#fff,stroke:#10b981,stroke-width:2px
    style WORKERS fill:#4b5563,color:#fff,stroke:#3b82f6,stroke-width:2px
    style NIM fill:#0ea5e9,color:#fff
    style POLL fill:#10b981,color:#fff
    style LOKAL fill:#f59e0b,color:#fff
    style INFRA fill:#8b5cf6,color:#fff
    style UI fill:#6366f1,color:#fff
    style OBS fill:#dc2626,color:#fff,stroke:#ef4444,stroke-width:2px
```

---

## 4. Diagram Alur Data (Mermaid Sequence)

```mermaid
sequenceDiagram
    autonumber
    participant U as Pengguna
    participant ST as Streamlit UI
    participant S as Supreme Orchestrator
    participant C as Division Critics
    participant W as Specialist Workers
    participant N as NVIDIA NIM (LLM/VLM/Embed)
    participant P as Pollinations.ai (2D Image FLUX)
    participant B as Blender MCP + Geo Nodes
    participant F as Filesystem MCP
    participant T as Trimesh
    participant D as DBOS + SQLite WAL
    participant M as Memori 3 Lapis
    participant E as edge-tts (TTS Lokal)
    participant X as FFmpeg
    participant G as Playwright / PyAutoGUI

    U->>ST: Input ide kasar (1 kalimat)
    ST->>S: Kirim tugas via WebSocket/REST
    S->>S: Auto-Abstraction (Tree-of-Thoughts)
    S->>S: HTN Decomposition → DAG
    S->>D: Simpan DAG & checkpoint (transactional WAL)
    S->>M: Tulis session_state.md, timeline.md
    loop Setiap node DAG
        S->>W: Assign via Priority Queue (VIP/TINGGI/MENENGAH/RENDAH)
        W->>M: Muat SKILL.md relevan (Dynamic Loader T1)
        alt Tugas Computer Use
            W->>G: Playwright navigasi / PyAutoGUI desktop
            G-->>W: Hasil layar, form terisi, unduhan
        end
        alt Teks / Kode / Logika / Riset
            W->>N: Endpoint A (/chat/completions)
            N-->>W: Respons terstruktur (Instructor/Pydantic)
        end
        alt Generasi 2D Image (FLUX via Pollinations)
            W->>P: Pollinations.ai /v1/images/generations
            P-->>W: Image URL / file
        end
        alt Generasi 3D (Blender MCP)
            W->>B: Kimi K3.1 Pro mengendalikan Blender\nGeometry Nodes + Shader Nodes PBR
            B-->>W: .glb dengan topologi bersih, UV map, material PBR
            W->>T: Pre-validasi .glb (Trimesh)
            T-->>W: Lolos / Rejected
        end
        alt Generasi Video (Blender + FFmpeg)
            W->>B: Render adegan 3D, camera rig
            B-->>W: Frame render
            W->>X: FFmpeg encode 1080p/60fps MP4
            X-->>W: Video file
        end
        alt Generasi Audio (edge-tts)
            W->>E: TTS neural Microsoft Edge\nBahasa Indonesia / Inggris
            E-->>W: .wav / .mp3 audio
        end
        W->>D: Checkpoint hasil tugas (COMMITTED)
        W->>M: Catat timeline.md, files.md
        W->>C: Kirim untuk QA / evaluasi
        C->>N: Audit kode / inspeksi visual
        C-->>W: Hasil evaluasi (lolos / revisi)
        alt Revisi diperlukan (debate_depth ≤ 2)
            W->>W: Perbaiki sesuai evaluasi (bukti eksekusi)
        else Eskalasi ke Supreme
            S->>S: Auto-Replanning
        end
    end
    S->>M: Simpan session_state.md & handoff.md
    S-->>ST: Hasil akhir (kode, riset, aset game)
    ST-->>U: Tampilkan chat, preview 3D/video/image/audio, log DAG
```

---

## 5. Pemetaan Dual-Endpoint & Model

### 5.1 Endpoint A — LLM / VLM / Embedding (NVIDIA NIM)

| Item | Nilai |
|------|-------|
| Base URL | `https://nvidia.com/v1` |
| Path utama | `/chat/completions`, `/embeddings`, `/models` |
| Auth | `Authorization: Bearer <NVIDIA_API_KEY>` |
| Model utama (Supreme Brain) | `nvidia/nemotron-3-ultra-550b-a55b` |
| Fallback Supreme | `moonshotai/kimi-k3.1-pro` |
| Model VLM / Inspeksi | `nvidia/nemotron-3.5-super-vl-120b-a12b` |
| Model coding/Blender | `kimi-k3.1-pro`, `qwen/qwen4-35b-a3b` |
| Model riset | `nvidia/nemotron-3.5-super-vl-120b-a12b` |
| Model routing ringan | `nvidia/nemotron-3.5-decision-8b`, `nvidia/nemotron-3.5-lightning-30b-a3b` |
| Model embedding | `nvidia/embed-qa-4` |
| Timeout rekomendasi | 60–120 detik per panggilan |

### 5.2 Endpoint B — 2D Image (Pollinations.ai)

| Item | Nilai |
|------|-------|
| Base URL | `https://gen.pollinations.ai/v1` |
| Auth | `Authorization: Bearer <POLLINATIONS_API_KEY>` |
| Model utama | `black-forest-labs/flux.1-schnell` |
| Alternatif | `black-forest-labs/flux.1-dev`, `qwen/qwen-image` |
| Format | OpenAI-compatible `/v1/images/generations` |
| Timeout | 60–120 detik |
| Catatan | Gratis tier dengan quota; x402 prepaid key tersedia |

### 5.3 Lokal — 3D / Video / Audio (100% Gratis, Tanpa API NIM)

| Sub-divisi | Teknologi | Output | Keuntungan |
|------------|-----------|--------|------------|
| 3D Mesh | Blender MCP + Geometry Nodes | `.glb`, `.fbx` | Topologi bersih, PBR material, UV map rapi |
| 2D Texture | Pollinations FLUX + Blender Shader Nodes | PNG, JPG | Tekstur siap pakai, tidak kacau |
| Video | Blender Camera Rig + FFmpeg | `.mp4` 1080p/60fps | Tidak ada distorsi, kontrol kamera penuh |
| Audio | edge-tts + FFmpeg | `.wav`, `.mp3` | Suara neural natural, bahasa Indonesia/Inggris |

---

## 6. 16 Pilar Kapabilitas — Detail Arsitektur

### 6.1 Pilar 1: Zero-Manual Auto-Abstraction, Penalaran & Chain-of-Thought Dinamis

Supreme Orchestrator menggunakan `nvidia/nemotron-3-ultra-550b-a55b` (fallback `moonshotai/kimi-k3.1-pro`):

1. **Auto-Abstraction via Tree-of-Thoughts (ToT):** Mengubah ide kasar menjadi 3 opsi arsitektur candidate, masing-masing dengan node konsep dan relasi.
2. **Self-Consistency Voting:** Division Critics menilai 3 opsi dan memilih yang terbaik berdasarkan konsistensi dan kelayakan.
3. **Hierarchical Task Decomposition (HTN):** Ide yang dipilih diuraikan menjadi DAG (Directed Acyclic Graph) tugas terstruktur dengan dependensi dan acceptance criteria terukur.
4. **Adaptive Reasoning Routing:** Model ringan (`nemotron-3.5-decision-8b` / `lightning-30b`) menangani klasifikasi dan routing cepat; model berat (`nemotron-3-ultra-550b` / `kimi-k3.1-pro`) menangani arsitektur dan pemecahan bug rumit.
5. **Evidence-Based Reflection Loop:** Kritik wajib didasarkan pada bukti eksekusi nyata (hasil unit test sandbox, linter, atau render visual), bukan asumsi teks semata.
6. **Auto-Replanning:** Jika sub-agen mengalami kebuntuan, Supreme Orchestrator secara otomatis merencanakan ulang subtugas yang tersisa.
7. **Milestone Review:** Setiap 5 node selesai atau 30 menit, Otak Utama meninjau konteks ringkas (bukan full transcript) untuk mencegah context overflow.

### 6.2 Pilar 2: Hierarki Komando Swarm Fleksibel (`config/swarm_config.yaml`)

Semua konfigurasi di `config/swarm_config.yaml`. Tidak ada hardcode di kode `.py`.

- Jumlah agen: 13–21 (default 17: 1 Supreme + 4 Critics + 12 Workers)
- ID model: semuanya dari config, tidak hardcode
- Auto-Discovery & Health Check: Ping berkala ke `https://nvidia.com/v1` untuk mendeteksi model deprecated (HTTP 410) atau degraded, lalu alihkan ke fallback chain
- Cegah bottleneck Supreme Brain: Shared Blackboard State + delegasi pengawasan mikro ke Division Heads / Critics

**Role-Based Priority Queue:**

| Prioritas | Peran | Contoh Tugas |
|-----------|-------|--------------|
| VIP | Supreme Brain | Auto-Abstraction, eskalasi |
| TINGGI | Division Critics | QA, evaluasi render |
| MENENGAH | Specialist Workers | Generate aset, kode |
| RENDAH | Memory / Background | Kompresi konteks, pruning |

### 6.3 Pilar 3: Autonomous Software Engineering & Isolated Sandbox

- **AST Indexing:** Pemetaan struktur kode repositori menggunakan Abstract Syntax Tree untuk memahami dependensi antar-file.
- **Multi-file Editing:** Pengeditan terstruktur di banyak file sekaligus dengan validasi sintaks.
- **Git Otomatis:** Commit, branch, dan push otomatis ke repositori lokal setelah kode lolos uji.
- **Sandbox Terisolasi:** Eksekusi kode di subprocess terisolasi dengan hard timeout, cwd terisolasi, env minimal, network default-DENY, resource limit (CPU, file-size, max-procs).
- **Self-Healing Test Loop:** Kode diuji ulang secara otomatis hingga lolos semua uji unit/integrasi atau mencapai batas retry.

### 6.4 Pilar 4: Visual & Computer Use Engine (`Observe → Decide → Act → Verify`)

- **Playwright:** Kontrol browser headless untuk navigasi web, pengisian formulir, unduhan referensi, dan screenshot.
- **PyAutoGUI + MSS:** Kontrol desktop/GUI untuk klik, ketik, dan gerakan mouse pada aplikasi lokal, serta tangkapan layar cepat.
- **Model Vision:** `nvidia/nemotron-3.5-super-vl-120b-a12b` menganalisis screenshot untuk audit UI visual.
- **Observe → Decide → Act → Verify:** Siklus pengambilan keputusan visual yang terstruktur dengan verifikasi hasil.

### 6.5 Pilar 5: Deep Research & Multi-Modal Document Intelligence

- **Pencarian web multi-langkah:** Otomatis menelusuri sumber, mengevaluasi kredibilitas, dan menyintesis.
- **Ekstraksi halaman bersih:** `httpx` + `BeautifulSoup4` untuk membersihkan HTML dari iklan/navigasi.
- **Pembacaan PDF/tabel:** Pipeline ekstraksi lokal; `nemotron-3.5-parse` jika tersedia.
- **Sintesis laporan terstruktur:** Output dengan pelacakan sumber (citasi) untuk verifikasi kebenaran.
- **Pemahaman gabungan:** Audio, video, dan dokumen diproses secara bersama-sama untuk konteks lengkap.

### 6.6 Pilar 6: Full-Stack Game & Multimedia Asset Factory (100% Gratis & Bebas 404)

| Sub-divisi | Teknologi | Output | Alasan |
|------------|-----------|--------|--------|
| 2D Concept & Textures | Pollinations.ai FLUX.1-schnell | PNG, JPG, tekstur | Gratis, OpenAI-compatible, tidak 404 |
| 3D Mesh Generation | Blender MCP + Geometry Nodes | `.glb` mesh | Topologi bersih, PBR material, UV map rapi |
| Instant 3D Geometry Gate | `trimesh` 5.2.5 | Validasi watertight, polycount, bounding box, korup | Cek sebelum render ke Blender |
| Blender Automation | Blender MCP (protokol MCP) | Clean topology, auto-rigging, pencahayaan, render 4 sudut | Kontrol penuh objek 3D |
| Physics Video | Blender Camera Rig + FFmpeg | `.mp4` video 1080p/60fps | Tidak ada distorsi, kontrol kamera penuh |
| NPC Audio | `edge-tts` (Microsoft Edge Neural) | `.wav`, `.mp3` audio | Suara natural, bahasa Indonesia/Inggris, gratis |

### 6.7 Pilar 7: Manajemen 5-Key Pool & 12-Hour Endurance Engine

#### 5-Key Pool & LRU Rotation

| Key | Prioritas | Status Awal |
|-----|-----------|-------------|
| key_1 | 1 | ACTIVE |
| key_2 | 2 | ACTIVE |
| key_3 | 3 | ACTIVE |
| key_4 | 4 | ACTIVE |
| key_5 | 5 | ACTIVE |

- Kapasitas: ~40 RPM/model/key
- Mekanisme: LRU Rotation untuk distribusi beban merata
- Random Jitter: 0.5–2 detik antara panggilan

#### Role-Based Priority Queue

| Lane | Isi | Bobot |
|------|-----|-------|
| `control` | Orchestrator, Sentinel, eskalasi | 5 |
| `critic` | review, verdict vision QA | 3 |
| `worker_chat` | panggilan worker LLM biasa | 2 |
| `worker_media` | genai/cosmos (mahal, menit) | 1 tapi slot khusus long-job |

#### Adaptive Rate Limiter & Circuit Breaker

- AIMD per `(key, model)`: capacity mulai 38 RPM, turun 50% saat 429.
- Circuit breaker: CLOSED → OPEN → HALF-OPEN → CLOSED.
- Health probe tiap 10 menit via `GET /models`.

#### Local Resource Guard (Semaphore)

- Maksimal 2–3 worker berat paralel (Blender MCP, sandbox compiler, FFmpeg).
- Mencegah RAM/CPU laptop membeku selama 12 jam.

#### 13a. External Process Watchdog

- **Tujuan:** Memastikan proses utama `main.py` tidak mati secara diam-diam selama sesi 12 jam.
- **Mekanisme:** Proses watchdog terpisah (tidak bagian dari main loop) memantau heartbeat file atau socket dari `main.py` setiap interval (default 30 detik).
- **Aksi:** Jika `main.py` tidak merespons atau crash, watchdog secara otomatis me-restart proses `main.py` dan memicu pemulihan dari checkpoint DBOS terakhir.
- **Lokasi:** `core/watchdog.py` (external process watchdog terpisah dari swarm watchdog internal).

#### 13b. Async Concurrency & SQLite WAL Lock

- **Masalah:** 17 agen berjalan secara async dan dapat menulis ke SQLite serta file session memory (`session_state.md`, `timeline.md`, `files.md`, `handoff.md`) secara bersamaan.
- **Solusi SQLite:** Mode WAL (Write-Ahead Logging) diaktifkan; semua penulisan melalui **single-writer discipline** — hanya modul `blackboard` yang menulis tabel state. Semua agen mengirim *delta* via inbox asyncio, kemudian diserialisasi oleh Keeper secara berurutan.
- **Solusi File Session:** Semua operasi tulis file markdown dilakukan secara **atomik** (tulis ke file temp, lalu `os.replace`). Tidak ada dua agen yang menulis ke file yang sama secara bersamaan.
- **Locking:** `asyncio.Lock` per file markdown untuk mencegah race condition saat multiple agen ingin menulis `timeline.md` atau `files.md` bersamaan.

#### 13c. Human-in-the-Loop Pause & Steering

- **Mekanisme:** Streamlit Dashboard menyediakan tombol **Pause** dan input teks **Steering Instruction**.
- **Pause:** Saat diklik, semua worker berhenti mengambil tugas baru dari antrean, tetapi tugas yang sedang berjalan diselesaikan. Status diubah menjadi `PAUSED` dan dicatat di `timeline.md`.
- **Steering:** Pengguna dapat mengetik instruksi (mis. "ubah prioritas tugas aset 3D menjadi tinggi" atau "hentikan generasi video, fokus pada kode"). Instruksi ini dikirim ke Supreme Orchestrator sebagai pesan prioritas tinggi melalui lane `control`.
- **Resume:** Setelah instruksi diproses atau pengguna klik **Resume**, antrean dilanjutkan dari titik terakhir tanpa kehilangan progres.
- **Implementasi:** `core/sentinel.py` memantau status pause dan steering instructions dari `session_state.md` atau file control terpisah.


#### Model Rotation per Sub-Agen (Untuk Menghindari Rate Limit 429)

Setiap sub-agen (worker) di-assign dengan **model yang berbeda-beda** berdasarkan jenis tugasnya, bukan semua menggunakan satu model yang sama.

| Sub-Agen | Model Default | Model Fallback 1 | Model Fallback 2 | Jenis Tugas |
|----------|---------------|------------------|------------------|-------------|
| Supreme Orchestrator | nemotron-3.5-super-vl-120b-a12b | nemotron-3-ultra-550b-a55b | — | VIP, Auto-Abstraction |
| Blackboard Keeper | nemotron-3.5-lightning-30b-a3b | kimi-k3.1-pro | — | VIP, State |
| Sentinel | nemotron-3.5-decision-8b | perplexity-ai/pplx-decider-v1.3 | — | VIP, Watchdog |
| Head Research | nemotron-3.5-super-vl-120b-a12b | qwen/qwen4-35b-a3b | — | Riset |
| Head Engineering | kimi-k3.1-pro | deepseek-ai/deepseek-v4.1-flash | — | Arsitektur |
| Head Game Assets | nemotron-3.5-super-vl-120b-a12b | qwen/qwen4-35b-a3b | — | Aset game |
| Head QA & SRE | qwen/qwen4-35b-a3b | nemotron-3.5-lightning-30b-a3b | — | QA |
| Worker Research 1–2 | nemotron-3.5-super-vl-120b-a12b / qwen4-35b-a3b | nemotron-3.5-lightning-30b-a3b | — | Riset |
| Worker Coder 1–2 | kimi-k3.1-pro / deepseek-v4.1-flash | nemotron-3.5-lightning-30b-a3b | — | Kode |
| Worker Asset 2D | pollinations:flux.1-schnell | pollinations:flux.1-dev | — | Image |
| Worker Asset 3D | local:blender_mcp_geometry_nodes | local:primitive_mesh | — | 3D Mesh |
| Worker Asset Video | local:blender_camera_rig_ffmpeg | local:ffmpeg_slideshow | — | Video |
| Worker Asset Audio | local:edge-tts | local:ffmpeg_normalize | — | Audio |
| Worker Vision QA | nemotron-3-nano-omni-30b-a3b-reasoning | nemotron-3.5-super-vl-120b-a12b | — | Inspeksi visual |
| Worker Librarian | nemotron-3.5-lightning-30b-a3b | nvidia/embed-qa-4 | — | Memori |
| Worker Skill Author | kimi-k3.1-pro | nemotron-3.5-lightning-30b-a3b | — | Auto-authoring SKILL.md |

**Mekanisme Rotasi:**
- Jika model default kena 429 → beralih ke fallback 1
- Jika fallback 1 juga kena 429 → beralih ke fallback 2
- Jika semua kena 429 → antrean tunggu dengan backoff adaptif
- Supreme Brain selalu prioritas VIP, tidak terpengaruh beban worker lain

### 6.8 Pilar 8: Durable Execution & Crash Recovery (`DBOS` + SQLite + Session Memory)

- **DBOS + SQLite WAL:** Transactional checkpointing dengan status `PENDING`, `IN_PROGRESS`, `COMMITTED`, `ROLLED_BACK`, `FAILED`.
- **Idempotensi:** Setiap tugas memiliki `task_id` unik; jika sudah `COMMITTED`, tidak dieksekusi ulang.
- **Resume dari langkah terakhir:** Setelah restart, DBOS melanjutkan DAG dari node terakhir `COMMITTED`.
- **Session Memory:** `session_state.md`, `timeline.md`, `files.md`, `handoff.md` di `memory/session/<run_id>/`.

**Crash-Recovery (6 langkah boot):**
1. Buka DB → WAL auto-recover
2. Baca checkpoint `session` terakhir
3. `UPDATE dag_nodes SET state='interrupted' WHERE state IN ('running','verifying')`
4. Artifact tanpa pasangan hash valid → purge
5. `interrupted` → hitung ulang `ready` → re-enqueue (idempotent)
6. Sweep zombie proses OS → event `session_recovered`

### 6.9 Pilar 9: 3-Layer Self-Evolving Memory & Dynamic Skill System (`SKILL.md`)

| Lapis | Media | Isi | Umur |
|-------|-------|-----|------|
| Working | RAM + Blackboard row | Konteks task aktif, di-kompres | Sesi |
| Episodic | SQLite + vektor | Jejak misi, keputusan, outcome | Decay τ=14 hari |
| Procedural | SQLite + vektor + **SKILL.md** | Resep sukses → jadi file skill | Permanen (git) |

**Dynamic Skill Loader & Auto-Authoring:**
- Agen hanya memuat `SKILL.md` yang relevan (progressive disclosure 3 tingkat: registry index → body on demand → references on demand).
- Setelah bug terselesaikan atau skrip sukses, agen menulis `SKILL.md` baru di `skills/_auto/`.
- `skills/index.yaml` terdaftar semua skill untuk pemuatan dinamis.
- Format kompatibel repo resmi `github.com/NVIDIA/skills`.

### 6.10 Pilar 10: Strict Structured Outputs & Guardrails

- **Strict Structured Outputs:** 100% komunikasi JSON via `Instructor` + `Pydantic` dengan auto-retry korektif.
- **Blast-Radius Guardrails:** Semua operasi file melalui Filesystem MCP dengan PathJail (resolusi absolut + prefix-check terhadap allowlist `work/`, `assets/`, `skills/`). Akses di luar → exception + event `path_violation`.
- **Kunci izin baca/tulis file dan eksekusi terminal hanya di dalam workspace proyek** (blokir keras akses ke `.env` dan direktori sistem luar).

### 6.11 Pilar 11: Git Auto-Checkpoint & Rollback Safety Net

- Setiap modul kode yang lolos uji sandbox otomatis di-`git commit` ke repositori lokal.
- Otomatis di-`git reset` (rollback) jika percobaan perbaikan gagal 3 kali berturut-turut.
- Kode stabil tidak rusak karena percobaan perbaikan yang gagal.

### 6.12 Pilar 12: Telemetry, Executive Summary & Storage Garbage Collection

- Pencatatan metrik performa tiap model/key ke SQLite dan pembuatan laporan ringkasan harian otomatis (`handoff.md`).
- **Storage Garbage Collection:** Pembersihan otomatis file render sementara dan artifact gagal setelah aset final dinyatakan lolos oleh Critic.
- Ruang disk tidak penuh saat batch 12 jam.

### 6.13 Pilar 13: Decoupled Visual UI (Streamlit Dashboard) & External IDE MCP Server

**Streamlit Dashboard (`ui/dashboard.py`):**
- Tampilan visual untuk memantau grafik DAG
- Status kuota 5 API key (RPM digunakan, status aktif/invalid/cooldown)
- Chat ke Supreme Brain
- Galeri pratinjau interaktif file 3D `.glb`, gambar, audio, video
- Timeline dan log eksekusi real-time via WebSocket

**MCP Server Mode:**
- Mengekspos sistem swarm sebagai server MCP untuk OpenCode, Kilo Code, Cursor.
- Endpoint MCP: file operations, code generation, asset creation, DAG status.

### 6.14 Pilar 14: Comprehensive Edge-Case Engineering

Lihat `EDGE_CASES_AND_RESILIENCE.md` untuk matriks lengkap. Ringkasan protokol self-healing:

| Kegagalan | Deteksi | Pemulihan |
|-----------|---------|-----------|
| `429`/`410`/`503` | HTTP response | Rotasi key, fallback model, backoff adaptif |
| Silent hang / timeout | Watchdog idle-stream | Batalkan request, coba ulang dengan fallback |
| JSON terpotong | Pydantic validation error | Repair-pass, auto-retry korektif (max 3x) |
| Infinite reflection loop | debate_depth ≥ 2 | Arbitr murah (decision-8b) |
| Context overflow | >80% window model | Context compression + memory pruning |
| DAG deadlock | Tidak berprogresi >20 menit | Break siklus, re-assign ke worker lain |
| Zombie Blender MCP | Tidak merespons >60 detik | Kill paksa process-group, restart layanan |
| File korup / 0-byte | Trimesh gagal / magic bytes salah | Hapus, re-generate max 3x |
| Disk/RAM penuh | Threshold 85%/93% | Jeda generasi, pembersihan batch |

### 6.15 Pilar 15: Observability & Distributed Tracing

**Komponen Observability:**
- **Prometheus** — Metrics collection untuk semua agen (CPU, RAM, disk, RPM per key, latency, error rate)
- **Grafana** — Dashboard real-time untuk monitoring 12 jam operasi
- **OpenTelemetry** — Distributed tracing untuk melacak alur tugas antar agen (trace ID, span ID, parent-child relationship)
- **Jaeger** — Visualisasi distributed trace untuk debugging deadlock dan bottleneck
- **Metrics yang dipantau:**
  - LLM call rate per model per key (RPM)
  - Token usage per agent per hour
  - Error rate per agent per hour
  - Latency p95 per endpoint
  - Queue depth per lane (VIP/TINGGI/MENENGAH/RENDAH)
  - Resource utilization (CPU, RAM, disk, GPU jika tersedia)
  - Circuit breaker state (CLOSED/OPEN/HALF-OPEN per model)
  - Zombie process count
  - Disk usage percentage
  - Memory usage percentage

**Distributed Tracing Alur:**
```
User Request → Supreme Orchestrator → Division Critic → Worker → NIM → MCP/Blender → Trimesh → Result
      ↓           ↓               ↓           ↓       ↓     ↓        ↓        ↓
   trace_id   trace_id       trace_id   trace_id trace_id trace_id trace_id trace_id
```

Setiap span mencatat: operation name, start time, duration, status, error message, tags (model, key_idx, agent_id, task_id).

### 6.16 Pilar 16: Advanced Guardrails & NemoGuard

**NemoGuard Guardrails Layer:**
- **Nemoguard 8B TopicControl** — Kontrol topologi obrolan, mencegah topik tidak relevan atau berbahaya
- **Nemoguard 8B ContentSafety** — Deteksi konten berbahaya (CSAM, terorisme, kekerasan, speech hate)
- **Nemotron Safety Guard 8B V3** — Guardrails untuk LLM output, deteksi halusinasi dan konten tidak aman
- **Nemoguard JailbreakDetect** — Deteksi prompt injection dan jailbreak attempts

**Implementasi Guardrails:**
```
Input User → Prompt Injection Detector → Topic Control → Content Safety → LLM → Output Safety → Result
     ↓           ↓                    ↓             ↓           ↓     ↓
   block   block/allow          allow/block   allow/block   allow   allow/block
```

**Ketika guardrail terdeteksi:**
- Input berbahaya → Ditolak dengan pesan ke pengguna, tidak dikirim ke model
- Output berbahaya → Diblokir, tidak diteruskan ke worker, ditandai sebagai `SECURITY_EVENT`
- Prompt injection terdeteksi → Sesi ditangguhkan, alert ke administrator, log security event

**Ketiga Lapisan Guardrails:**
1. **Input Guardrail** — Sebelum request mencapai model
2. **Output Guardrail** — Sebelum respons dikirim ke worker atau pengguna
3. **Context Guardrail** — Saat riwayat obrolan dikompres atau diganti, memastikan tidak ada informasi sensitif yang bocor

---

## 7. Tumpukan Teknologi (Tek Stack)

| Lapisan | Teknologi | Versi / Catatan |
|---------|-----------|-----------------|
| Bahasa | Python | 3.15.2 (terdeteksi) |
| Inferensi LLM/VLM/Embed | NVIDIA NIM | `https://nvidia.com/v1` |
| Inferensi 2D Image | Pollinations.ai | `https://gen.pollinations.ai/v1` |
| HTTP Client | `httpx` / `aiohttp` | 0.28.1 / 3.14.3 |
| Structured Output | `instructor` + `pydantic` | instructor v1.18.0 (PyPI), pydantic 2.14.4 |
| Durable Execution | Custom SQLite WAL state machine | Tidak perlu dbos-transact-py |
| IPC / Alat Eksternal | `mcp` Python client | 2.4.0 |
| 3D Pre-Validation | `trimesh` | 5.2.5 |
| 3D Modeling | Blender MCP + Geometry Nodes | Blender 5.3 |
| TTS Lokal | `edge-tts` | 7.4.2 (Microsoft Edge Neural) |
| Video/Audio | `ffmpeg` | Encode, decode, process |
| Browser Automation | `playwright` | 1.66.0 |
| Desktop Automation | `pyautogui` | Perlu cek ketersediaan |
| Konfigurasi | `PyYAML` | 6.0.3 |
| Memori Sesi | File markdown + SQLite | `session_state.md`, `timeline.md`, `files.md`, `handoff.md` |
| Vector Store | SQLite + sqlite-vec / numpy fallback | Tidak perlu ChromaDB |
| Rate Limiter | Custom (LRU + AIMD + Circuit Breaker + Jitter) | 5-key pool |
| Local Guard | `asyncio.Semaphore` | Max 2–3 worker berat |
| Backend API | `fastapi` + `uvicorn` | 0.165.2 / 0.55.0 |
| UI Dashboard | `streamlit` | Belum terpasang |
| HTML Parsing | `beautifulsoup4` | 4.15.0 |
| Env Loader | `python-dotenv` | 1.2.4 |
| Observability | `prometheus` + `grafana` | Metrics: CPU, RAM, disk, RPM per key, latency, error rate |
| Distributed Tracing | `opentelemetry` + `jaeger` | Trace ID, span ID, parent-child relationship |
| Guardrails | `nemo-guardrails` / `nemotron-safety-guard-8b-v3` | Prompt injection, content safety, topic control |
| FastAPI | `fastapi` + `uvicorn` | 0.165.2 / 0.55.0 |

---

## 8. Struktur Folder Logis

```
Real_AI_System/
├─ ARCHITECTURE.md              # <-- dokumen ini
├─ EDGE_CASES_AND_RESILIENCE.md
├─ SCHEMAS_AND_STATE.md
├─ ROADMAP.md
├─ .env                         # NVIDIA_API_KEY, POLLINATIONS_API_KEY (DIAMKAN)
├─ .env.example
├─ .gitignore
├─ config/
│   └─ swarm_config.yaml        # SSOT topologi
├─ core/
│   ├─ config_loader.py
│   ├─ nim_client.py            # Klien NVIDIA NIM (Endpoint A)
│   ├─ pollinations_client.py   # Klien Pollinations.ai (Endpoint B: 2D image)
│   ├─ edge_tts_client.py       # Klien edge-tts (TTS lokal)
│   ├─ blender_ctl.py           # Blender MCP controller (Geometry Nodes, PBR)
│   ├─ ffmpeg_ctl.py            # FFmpeg encode/decode video & audio
│   ├─ key_pool.py              # 5-key pool, LRU, circuit breaker
│   ├─ priority_queue.py        # Role-based priority
│   ├─ resource_guard.py        # Semaphore max 2-3
│   ├─ structured_output.py     # Instructor + Pydantic
│   ├─ dbos_engine.py           # SQLite WAL checkpointing
│   ├─ dag_executor.py          # DAG execution + resume
│   ├─ supreme_orchestrator.py  # GoT + HTN + Auto-Abstraction
│   ├─ division_critic.py       # QA & evaluasi
│   ├─ worker_base.py           # Base class worker
│   ├─ skill_loader.py          # Dynamic SKILL.md loader
│   ├─ skill_author.py          # Auto-authoring SKILL.md
│   ├─ session_memory.py        # 4 file memori sesi
│   ├─ vector_memory.py         # 3-layer memory
│   ├─ mcp_client.py            # Blender + Filesystem MCP
│   ├─ trimesh_validator.py     # 3D pre-validation
│   ├─ sandbox_executor.py      # Isolated code execution
│   ├─ trace_recorder.py        # Agent traces
│   ├─ self_healing.py          # Protokol pemulihan
│   ├─ watchdog.py              # Deteksi zombie process
│   ├─ health_check.py          # Auto-discovery model
│   ├─ endurance_monitor.py     # RAM, disk, context monitor
│   └─ main_entry.py            # Titik masuk utama
├─ assets/                      # Pabrik aset
│   ├─ art2d.py                   # Pollinations FLUX adapter → PNG
│   ├─ three_d.py                 # Blender MCP controller
│   ├─ video.py                   # Blender Camera Rig + FFmpeg
│   ├─ audio.py                   # edge-tts + FFmpeg
│   ├─ blender_ctl.py             # Blender headless controller
│   └─ validators.py              # Magic bytes/mesh stats/rubrik
├─ localguard/
│   ├─ guard.py
│   ├─ reaper.py
│   ├─ sandbox.py
│   └─ reswatch.py
├─ ui/
│   └─ dashboard.py             # Streamlit dashboard
├─ mcp/
│   ├─ blender_mcp_server.py
│   └─ filesystem_mcp_server.py
├─ skills/
│   ├─ index.yaml
│   └─ <kategori>/SKILL.md
├─ memory/
│   └─ session/<run_id>/
├─ workspace/
├─ logs/
├─ tests/
├─ requirements.txt
└─ docker-compose.yml
```

---

## 9. Catatan Verifikasi & Pembalikan Model

Sebelum fasa coding:

1. **Base URL NIM:** `https://nvidia.com/v1` (terverifikasi HTTP 200 via `curl` dengan API Key).
2. **Base URL Pollinations:** `https://gen.pollinations.ai/v1` (OpenAI-compatible, perlu API key dari enter.pollinations.ai/keys).
3. **Model genai NIM (trellis.2, flux, cosmos3-nano, magpie-tts):** **TIDAK tersedia sebagai hosted gratis** (HTTP 404 via NIM). Diganti dengan solusi lokal + Pollinations.
4. **Model tidak ada di katalog NIM:** `deepseek-v4.1-flash`, `mistral-large-4-1t-a52b` — tidak digunakan.
5. **Library yang perlu diinstall:** `instructor`, `streamlit`, `edge-tts`, `ffmpeg` (system), `blender` (system).

---

## 10. Kriteria Keandalan (Reliability Targets)

| Metrik | Target |
|--------|--------|
| Uptime selama 12 jam operasi | ≥ 99% |
| Tugas selesai tanpa intervensi manual | ≥ 95% |
| Pulih otomatis dari crash Blender MCP | < 30 detik |
| Pulih otomatis dari restart sistem (DBOS) | < 60 detik |
| Gagal parsing JSON di tengah jalan | 0% (100% Pydantic/Instructor) |
| Tugas diulang dari nol setelah crash | 0% (idempotensi via DBOS) |
| Biaya API per 12 jam | $0 (semua gratis tier + lokal) |

---

*Dokumen ini adalah blueprint arsitektur. Tidak ada kode `.py` yang ditulis pada tahap ini. Selanjutnya: `EDGE_CASES_AND_RESILIENCE.md`.*
