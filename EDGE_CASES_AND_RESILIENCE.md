# EDGE_CASES_AND_RESILIENCE.md — Analisis Kegagalan & Self-Healing (MAIS Swarm)

**Versi:** 1.0.0 (Draft Perencanaan — Fase 0 Riset & Rekayasa)  
**Status:** Pedoman mutaal untuk desain keandalan dan toleransi kesalahan.  
**Ruang lingkup:** Semua skenario kegagalan (API/429-storm/silent-hang, async 3D/video, swarm deadlock/reflection-loop/context-overflow, Blender zombie/disk/RAM, memory bloat, crash 12-jam) lengkap dengan protokol self-healing + matriks ringkas.  
**Lokasi root proyek:** `/mnt/DATA/sendiri/Real_AI_System`  
**Endpoint NVIDIA NIM:** `https://nvidia.com/v1` (terverifikasi aktif via `curl` Shell)  
**Tanggal verifikasi:** 21 Desember 2026

---

## 1. Kerangka Umum Resiliensi

Sistem dirancang dengan asumsi **kegagalan adalah hal normal**, bukan eksepsi. Setiap komponen harus:

1. **Deteksi cepat** (timeout, heartbeat, health check).
2. **Isolasi kerusakan** (sandbox, semaphore, circuit breaker).
3. **Pulih secara otomatis** (retry korektif, re-assignment, fallback model, restart layanan).
4. **Catat jejak lengkap** (agent trace, timeline.md, error log).
5. **Lanjutkan dari titik terakhir** (DBOS checkpointing, idempotensi).

Lima mekanisme melintasi semua kasus:

1. **Circuit breaker** per `(key × model)` dan per `model` (state CLOSED/OPEN/HALF-OPEN).
2. **Backoff eksponensial + full jitter** untuk semua retry network (`delay = min(cap, base·2^n) × U(0,1)`); maks 5 attempt; retry hanya untuk kelas error *retryable* (429, 5xx, timeout, network) — **never retry** 4xx lain tanpa perubahan payload.
3. **Idempotency token** (`task_id + attempt`) di semua operasi tulis supaya retry tidak menduplikasi artifact.
4. **Dead-Letter Queue (DLQ)** semantic: task yang gagal ≥3× tidak dibuang — status `dead_letter` + context snapshot + event untuk Sentinel (misi tetap bisa lanjut via jalur alternatif; DLQ direview di milestone).
5. **Degradation ladder** global (L0→L4): normal → turunkan paralelisme → bekukan lane media → mode skeleton → safe-stop dengan checkpoint final. Sentinel satu-satunya pemegang otoritas menaik-turunkan ladder.

---

## 2. Kelas A — API & Network (NVIDIA NIM)

### 2.1 E-API-01 — `429` beruntun di SEMUA 5 key (rate-limit storm)

- **Penyebab potensi:** Misi besar + banyak worker paralel; atau perubahan kebijakan NIM (free tier tidak bisa dinaikkan di atas ~40 RPM).
- **Deteksi:** ≥3 key mengirim 429 dalam window 60 s; `llm_calls.error_code=429` count spike.
- **Protokol Self-Healing:**
  1. Aktifkan **global throttle** L1: semua lane non-control dikalikan faktor 0.3 selama window backoff.
  2. Mode *energy-saver*: antrean panjang di-*summarize* (batch) — 1 panggilan melayani 3 task ringan.
  3. Jika storm >10 menit: fallback chain model setara (sering limit per model; model lain bisa jalan normal).
  4. Worst case 30 menit: ladder L2, task riset dijadwal ulang, misi tetap hidup dengan lane `control` saja.
- **Mitigasi preventif:** AIMD limiter per key×model (capacity mulai 38 RPM, turun 50% saat 429); burst ≤2 req <1 s; jitter gap natural; lane priority menahan worker saat control/critic sibuk.
- **Pembelajaran:** event `rate_storm` + skill auto-authoring `rate-limit-recovery` di-update (durasi storm, model pemicu).

### 2.2 E-API-02 — Silent hang / infinite stream (SSE tidak selesai)

- **Penyebab potensi:** Endpoint lambat; koneksi half-open; server mengirim chunk jeda panjang tanpa selesai.
- **Deteksi:** Watchdog per-stream: (a) tidak ada chunk 90 s (idle-stream), atau (b) total stream > `stream_max_s` (default 300 s) tanpa `finish_reason`.
- **Protokol Self-Healing:**
  1. Abort koneksi → **simpan potongan yang sudah diterima** (partial-save).
  2. Retry sekali dengan `max_tokens` dikurangi (kalau partial sudah panjang, lanjutkan dengan teknik "continue" jika model mendukung; jika tidak, ulang).
  3. Jika 2× gagal, fallback model.
- **Mitigasi preventif:** Semua chat request pakai `stream:true` + `stream_options.include_usage`; timeout bertingkat httpx (connect 10 s, read 120 s, pool 60 s).
- **Pembelajaran:** Model dengan pola hang dicatat di `model_health` (skor turun → prioritas fallback naik).

### 2.3 E-API-03 — JSON terpotong / tidak valid / schema menyimpang

- **Penyebab potensi:** Truncation by `max_tokens`, error middleware, atau keluaran LLM yang tidak patuh format.
- **Deteksi:** Parse JSON gagal ATAU parse sukses tapi field wajib hilang; `finish_reason == "length"` (indikasi terpotong oleh token limit).
- **Protokol Self-Healing:**
  1. **Repair pass**: kirim string rusak ke model kecil (`nemotron-3.5-lightning-30b-a3b`) dengan instruksi "perbaiki JSON ini" (murah, sering berhasil — khusus koma kurang).
  2. Jika `finish_reason=length`: retry dengan `max_tokens ×1.5` (max 2×).
  3. Jika tetap gagal: retry full dengan temperature lebih rendah + contoh format 1-shot.
  4. Gagal 3× → DLQ; task ditandai `format_failure` (bukan error jaringan — jangan retry membabi-buta).
- **Mitigasi preventif:** Semua panggilan yang butuh JSON memakai `response_format`/tool-call bila didukung; prompt template selalu menyertakan skema; validator Pydantic **selalu** berjalan sebelum result dipercaya.
- **Pembelajaran:** Pola JSON gagal dicatat untuk auto-authoring SKILL.md tentang format output.

### 2.4 E-API-04 — Respons 5xx / gateway error

- **Penyebab potensi:** Server NIM sibuk atau sedang deploy ulang.
- **Deteksi:** Status HTTP ≥500.
- **Protokol Self-Healing:** Retry backoff full-jitter, maks 3; jika model sama 5xx 3× berturut → circuit breaker model OPEN → fallback chain.
- **Catatan:** 5xx NIM sesekali muncul saat model sedang dideploy ulang — health probe `/v1/models` membantu membedakan "model hilang" vs "server ngos-ngosan".

### 2.5 E-API-05 — Autentikasi gagal (401/403) pada key tertentu

- **Penyebab potensi:** API key kadaluarsa, dicabut, atau salah.
- **Deteksi:** 401/403 meski header benar; konsisten pada 1 key.
- **Protokol Self-Healing:**
  1. Key → status `suspect`, keluar rotasi 30 menit.
  2. Verifikasi manual 1× probe `/v1/models`.
  3. Jika tetap gagal → key `dead` + alarm (user harus regenerasi key — sistem tidak bisa memperbaiki sendiri).
  4. Kapasitas pool turun 4/5 → Sentinel menyesuaikan throughput target.
- **Mitigasi preventif:** 5 key memberi margin; `keys.env` 0600; tidak pernah dicatat di log.

### 2.6 E-API-06 — Model deprecated / hilang dari `/v1/models` (HTTP 410)

- **Penyebab potensi:** Katalog NIM berubah; model tidak lagi tersedia.
- **Deteksi:** Health probe 10-menit; atau 404 pada panggilan model.
- **Protokol Self-Healing:**
  1. 1 retry langsung (transient 404 kadang terjadi).
  2. Jika tetap: fallback chain otomatis ke model setara peran.
  3. Event `model_deprecated` → notifikasi milestone; manifest katalog di-refresh.
- **Mitigasi preventif:** Chain ≥2 kandidat per role di `swarm_config.yaml`; probe suite menyimpan baseline sehingga diff cepat terlihat.

### 2.7 E-API-07 — DNS / koneksi jaringan hilang total

- **Penyebab potensi:** Internet putus, DNS gagal, firewall.
- **Deteksi:** Semua request exception `ConnectError` dalam 60 s; probe `/v1/models` gagal dari semua key.
- **Protokol Self-Healing:**
  1. Sentinel ladder: kerjakan **pekerjaan lokal** yang selama ini tertunda (Blender render antrean lokal, kompilasi, validasi artifact lama, compaction memori, skill authoring dari data lokal) selama network down.
  2. Ping tiap 60 s; pulih → resume normal.
- **Mitigasi preventif:** Pola "network-down = local-up" yang membuat 12 jam tetap produktif bahkan tanpa NIM.

### 2.8 E-API-08 — Payload request terlalu besar (input > limit)

- **Penyebab potensi:** Konteks task besar (hasil riset panjang) dikirim utuh.
- **Deteksi:** 413 / 400 dengan pesan payload; atau estimasi token > window model.
- **Protokol Self-Healing:** Kompres konteks (summarizer) → potong jadi chunk → kirim ringkasan + lampiran file-path (worker baca sendiri via filesystem, bukan via prompt).
- **Mitigasi preventif:** Token-estimator pra-kirim; policy context per role (`worker` ≤16K prompt default).

### 2.9 E-API-09 — Respons Pollinations.ai / file besar (image ~5–50 MB)

- **Penyebab potensi:** FLUX image generation menghasilkan file besar; respons JSON dengan image URL yang panjang.
- **Deteksi:** HTTP response besar; download image gagal atau timeout.
- **Protokol Self-Healing:** Adapter streaming-to-disk untuk download image; jika gagal, retry dengan model FLUX lain (flux.1-schnell → flux.1-dev); jika terus gagal, fallback ke placeholder lokal atau skip aset 2D.
- **Mitigasi preventif:** Pilihan model FLUX konservatif (schnell untuk cepat, dev untuk kualitas); RAM tak pernah menampung base64 utuh di string.

### 2.10 E-API-10 — Perbedaan kontrak antar endpoint (NIM chat vs Pollinations image vs lokal TTS/3D/video)

- **Penyebab potensi:** Asumsi "semua endpoint memiliki format yang sama" — salah (NIM = OpenAI chat, Pollinations = OpenAI images, Lokal = subprocess/CLI tidak melalui HTTP).
- **Deteksi:** Validator skema per adapter; kegagalan = respons tanpa field yang diharapkan (`choices` untuk chat, `data` untuk image, file path untuk lokal).
- **Protokol Self-Healing:** Adapter memilih parser sesuai family; marker `contract_drift` event → Sentinel tahu family ini harus di-reprobe (probe suite dijalankan ulang untuk family tsb).
- **Mitigasi preventif:** Contract probe suite (Fase 1) + tabel `endpoint_contracts` yang menyimpan bentuk respons per model per tanggal — drift terlihat sebagai diff. Setiap adapter memiliki wrapper terpisah (chat adapter, image adapter, tts adapter, video adapter, 3d adapter).

### 2.11 E-API-11 — Rate limit 429 per model (tidak ada model rotation)

- **Penyebab potensi:** Semua 15 sub-agen menggunakan satu model yang sama (mis. semua pakai nemotron-3.5-super-vl), menyebabkan rate limit 429 dengan cepat (~40 RPM per model per key).
- **Deteksi:** Semua worker mendapatkan 429 secara bersamaan dalam window 60 detik; `llm_calls.error_code=429` count spike.
- **Protokol Self-Healing:**
  1. Setiap sub-agen sudah memiliki model default yang berbeda (lihat `agent_model_map` di `swarm_config.yaml`).
  2. Jika model default kena 429, worker beralih ke model fallback 1, lalu fallback 2.
  3. Jika semua fallback juga kena 429, worker masuk ke antrean tunggu dengan backoff adaptif.
  4. Sentinel memantau dan menurunkan beban worker jika semua model kena 429.
- **Mitigasi preventif:** 15 sub-agen terdistribusi ke 8+ model berbeda (nemotron-3.5-super-vl, nemotron-3-ultra, kimi-k3.1-pro, deepseek-v4.1-flash, nemotron-3.5-lightning, qwen4-35b, nemotron-3-nano-omni, embed-qa-4, pollinations-flux, edge-tts, blender-mcp, ffmpeg). Tidak ada model yang dibebani oleh semua worker sekaligus.

### 2.12 E-API-12 — `Retry-After` tidak ada / tidak konsisten

- **Mitigasi:** Tidak bergantung header; AIMD dari pengalaman sendiri. Header dipakai hanya bila ada dan masuk akal (<600 s).

### 2.13 E-API-13 — Billing/policy berubah (bukan error teknis)

- **Penyebab potensi:** NIM kembali membatasi per-token atau per-hari.
- **Deteksi:** Error 4xx dengan body policy; atau perubahan besar di FAQ yang di-scan Sentinel (opsional: fetch halaman `nvidia.com/models` 1×/jam, diff).
- **Protokol Self-Healing:** Alarm + report ke user pada milestone; sistem tidak boleh *crash* karena policy — DLQ + defer.

---

## 3. Kelas B — Async 3D / Video / Media

### 3.1 E-MED-01 — Job media "menggantung" menit-lamanya (async long-job)

- **Penyebab potensi:** Blender render 3D bisa menit; FFmpeg encode video bisa lambat pada resolusi tinggi.
- **Deteksi:** Watchdog wall-clock per job lokal (Blender: 1800 s; FFmpeg: 1200 s) + progress-unknown state.
- **Protokol Self-Healing:** Job media masuk **long-job lane** (tidak memblok lane chat); watchdog wall-clock; jika lewat → batalkan, retry 1× dengan parameter lebih ringan (resolusi/langkah sampling turun), lalu varian lebih kecil.
- **Mitigasi preventif:** `est_cost` DAG untuk node media selalu memperhitungkan menit-lamanya → scheduling tidak pernah mengira media = cepat.

### 3.2 E-MED-02 — File `.glb` korup / kosong / tidak terparse (dari Blender MCP)

- **Penyebab potensi:** Output Blender rusak, Geometry Nodes gagal, parameter salah, export gagal.
- **Deteksi:** Rantai validasi §6.6 ARCHITECTURE: (a) header `glTF` magic bytes, (b) JSON chunk parse, (c) bin chunk ada, (d) statistik mesh (verts>100, tris>50), (e) ukuran file >1 KB, (f) Trimesh load gagal, (g) watertight check.
- **Protokol Self-Healing:**
  1. ≤3 regenerasi; tiap retry **ubah parameter Geometry Nodes** (kurangi kompleksitas, ubah seed, ubah resolusi voxel).
  2. Ganti preset Geometry Nodes; jika gagal 2× → fallback ke primitive mesh lokal (kubus, bola, silinder).
  3. Gagal semua → node `asset_3d` DLQ + visual placeholder 2D sebagai fallback delivery (misi tetap jalan).
- **Pembelajaran:** Parameter Geometry Nodes yang gagal dicatat di memori episodik *negatif* (jangan pakai lagi), sukses → kandidat skill `usd-blender-tuning`/prompt-recipes.

### 3.3 E-MED-03 — Video hasil kosong (0 frame) / audio silent (edge-tts / FFmpeg)

- **Penyebab potensi:** edge-tts gagal generate, FFmpeg codec masalah, file input korup, Blender render gagal.
- **Deteksi:** ffprobe durasi=0 / RMS < -60 dB / file <10 KB.
- **Protokol Self-Healing:**
  1. Regenerate dengan voice/seed baru ≤2× (edge-tts).
  2. Tetap gagal → fallback: video = slideshow Ken-Burns dari aset 2D (dibuat lokal ffmpeg), audio = edge-tts dengan voice berbeda.
  3. **Misi tidak boleh berhenti karena satu modality gagal** — fallback komposisional.

### 3.4 E-MED-04 — Hasil bagus tapi disk hampir penuh saat menyimpan

- **Penyebab potensi:** Batch generation 12 jam menghasilkan banyak file besar.
- **Deteksi:** Watchdog disk usage > `disk_high_pct` (85%) alarm; > `disk_critical_pct` (93%) action.
- **Protokol Self-Healing:**
  1. Purge `tmp/` berumur >1 jam.
  2. Kompres + rotate log (>50 MB).
  3. Hapus render thumbnail lama yang sudah terarsip.
  4. Hentikan job media baru sampai <80%.
  5. Masih kritis → DLQ semua media + alarm user.
- **Mitigasi preventif:** Artifact besar ditulis ke disk **sebelum** dinyatakan valid (streaming-to-disk), jadi tak ada jendela "byte besar di RAM"; kuota per modality (`media_disk_quota_mb`); estimasi disk di planning DAG.

---

## 4. Kelas C — Swarm & Logic (Agen)

### 4.1 E-SW-01 — Infinite reflection loop (critic ↔ worker saling komentar tanpa ujung)

- **Penyebab potensi:** Critic terus minta revisi, Worker terus memperbaiki, tanpa konvergensi. Paling berbahaya secara token-burn.
- **Deteksi:** Sama tugas melewati batas iterasi (misal > 2 siklus revisi — `debate_depth` hard cap 2).
- **Protokol Self-Healing:**
  1. Hitung `debate_depth` per task; tiap back-and-forth menambah 1.
  2. Jika mencapai 2 → **arbitr murah** (`nemotron-3.5-decision-8b`, murah) untuk verdict biner, bukan kembali ke LLM besar.
  3. Jika critic & worker berulang pada isu yang sama (embedding similarity kritik ≥0.85 antar dua ronde) → interupsi → naik ke decision-model.
  4. Token budget per task: kehabisan budget = force-accept "best-so-far" + tanda `degraded_quality`.
- **Mitigasi preventif:** Sentinel memantau kolom; ≥2 task dengan debate_depth==2 dalam 5 menit → turunkan kritikalitas critic di config runtime (critic jadi "approval sampling" — review 1 dari 2 task).

### 4.2 E-SW-02 — Context window overflow setelah berjam-jam

- **Penyebab potensi:** Akumulasi transcript; blackboard membengkak; skill loading bertumpuk.
- **Deteksi:** Token-estimator pra-kirim (estimasi prompt > 80% window model).
- **Protokol Self-Healing (3 lapis):**
  1. **Compression roll-up**: Konteks lama di-ringkas jadi bullet ≤10 baris per milestone (model ringan `nemotron-3.5-lightning-30b-a3b`); sisanya disimpan di memori episodik (bisa diambil via retrieval, bukan di prompt).
  2. **Selective context**: Worker hanya menerima konteks node-nya + ringkasan misi — bukan seluruh sejarah.
  3. **Skill progressive disclosure** (3 tingkat, §6.9): Loader hanya menyuntikkan SKILL.md yang relevan, tidak semua sekaligus.
- **Pemulihan pasca-fakta:** Error 400 context-length → auto-rebuild prompt: ringkasan + data inti; retry sekali.

### 4.3 E-SW-03 — Halusinasi jalur file (path)

- **Penyebab potensi:** Agen mereferensi file yang tidak ada atau path salah.
- **Deteksi:** Semua operasi file lewat **PathJail**: resolusi absolut + prefix-check terhadap allowlist (`work/`, `assets/`, `skills/`); akses di luar → exception + event `path_violation`.
- **Protokol Self-Healing:**
  1. Gagal resolusi → agen meminta listing direktori aktual (tool `fs_list`) sebelum retry.
  2. 2× gagal → task turun ke worker lain.
- **Mitigasi preventif:** Struktur direktori standar dikomunikasikan di system prompt tiap worker; setiap path yang dihasilkan LLM diverifikasi eksistensi parent sebelum operasi.

### 4.4 E-SW-04 — Deadlock DAG / cycle ilegal / tunggu saling-menunggu

- **Penyebab potensi:** Tugas A menunggu B, B menunggu A (siklus tak disengaja) atau semua worker menunggu kunci yang sama.
- **Deteksi:** Scheduler tiap 60 s: (a) node READY-tapi-tidak-runnable karena tunggu node yang `blocked`; (b) detection cycle via DFS di `dag_edges` runtime; (c) node menunggu > `task_stall_minutes` (default 20).
- **Protokol Self-Healing:**
  1. Break-cycle otomatis: edge pelanggaran dihapus + task "rework" di-restart sebagai node *baru* yang dijadwalkan ulang (id baru, dependensi benar).
  2. Starvation lama → eskalasi Sentinel → force-run node terlebih dahulu tanpa dependensi soft.
- **Mitigasi preventif:** Validasi acyclic saat emit (topological sort) — cycle mustahil masuk dari generator.

### 4.5 E-SW-05 — Task starvation (priority inversion)

- **Penyebab potensi:** Media panjang menempati lane; atau task prioritas rendah memegang resource (semaphore lokal) yang dibutuhkan task prioritas tinggi.
- **Deteksi:** Umur task > 30 menit tanpa start; head-of-line blocking di local queue.
- **Protokol Self-Healing:** Lane preemptive: control boleh mem-preempt slot lokal media (kill job media, re-queue); aging — prioritas naik +1 tiap 10 menit menunggu.

### 4.6 E-SW-06 — Blackboard: tulis ganda / konflik merge

- **Penyebab potensi:** Beberapa agen menulis state yang sama secara bersamaan.
- **Deteksi:** Optimistic-locking `version` pada row (mismatch → rebase delta).
- **Protokol Self-Healing:** Delta konflik → Keeper merge dengan strategi last-writer-wins-per-field + event `bb_conflict` untuk audit.
- **Mitigasi preventif:** Single-writer (hanya Blackboard Keeper menulis; semua agen mengirim *delta* via inbox asyncio).

### 4.7 E-SW-07 — Budget runaway (token terbakar tanpa hasil)

- **Penyebab potensi:** Task berjalan terus tanpa progres, atau retry berlebihan.
- **Deteksi:** Cost per node > `node_cost_cap` (default 4× estimasi); misi total > `mission_budget_cap`.
- **Protokol Self-Healing:** Hard stop per-node (bukan per-misi): task dianggap gagal → DLQ; misi tetap berjalan dengan jalur murah (fallback model ringan, tanpa retry media).
- **Mitigasi preventif:** Estimasi biaya pada saat planning; AIMD sudah menjaga RPM; budget dicek **sebelum** tiap panggilan.

### 4.8 E-SW-08 — Prompt injection dari konten riset web

- **Penyebab potensi:** Halaman web yang berisi instruksi berbahaya "ignore previous instructions".
- **Deteksi:** Post-filter output riset mencari marker "tool-call/instruksi" mencurigakan.
- **Protokol Self-Healing:** Jika ada marker mencurigakan → konten dibuang, sumber lain dipakai; event security di-log.
- **Mitigasi preventif:** Konten web SELALU dibungkus delimiters + label `UNTRUSTED_EXTERNAL_CONTENT`; system prompt worker riset memuat aturan: instruksi di dalam konten eksternal TIDAK dieksekusi, hanya diekstraksi sebagai data; output riset selalu ber-sitasi (URL) & divergence check antar ≥2 sumber untuk klaim penting.

### 4.9 E-SW-09 — Halusinasi fakta pada riset mendalam

- **Penyebab potensi:** Model menghasilkan klaim yang tidak benar atau tidak dapat diverifikasi.
- **Deteksi:** Head of Research sampling-audit 20% klaim; two-source rule: klaim kuantitatif/tanggal wajib bersumber ≥2 halaman berbeda ATAU ditandai `unverified`.
- **Protokol Self-Healing:** Klaim gagal audit → tandai + regenerasi bagian terkait; berulang 2× → research worker di-restart dengan system prompt lebih ketat.

---

## 5. Kelas D — Sistem Lokal & Aset (Blender MCP / Sandbox / Disk / RAM)

### 5.1 E-LOC-01 — Zombie process Blender MCP / ffmpeg / sandbox

- **Penyebab potensi:** Blender crash tapi proses induk masih hidup, menahan port/file.
- **Deteksi:** Reaper tiap 60 s: (a) umur > hard timeout, atau (b) CPU 0% + no I/O >5 menit, atau (c) status zombie (Z/z).
- **Protokol Self-Healing:**
  1. SIGKILL process-group.
  2. Catat `zombie_killed`.
  3. Slot semaphore di-release.
  4. Job re-queue (attempt+1) **dengan fresh process** (satu job = satu proses baru — anti leak akumulasi 12 jam).
- **Mitigasi preventif:** Blender dipanggil `blender -b --factory-startup --python script.py` (tanpa UI, prefs bersih); ffmpeg dengan `-nostdin`.

### 5.2 E-LOC-02 — Blender crash mid-render (exit ≠ 0, artifact setengah)

- **Penyebab potensi:** Scene terlalu kompleks, OOM, bug Blender.
- **Deteksi:** Exit code + absence of expected PNG + stdout tail mengandung traceback.
- **Protokol Self-Healing:**
  1. Cek OOM di dmesg/log → jika RAM: kurangi paralelisme (semaphore 2→1) dulu.
  2. Retry render fresh-process ≤2.
  3. Fallback render via CPU software renderer lebih kecil.
  4. Tetap gagal → vision QA "manual-pending" (thumbnail tidak ada, asset tetap valid struktural) — misi lanjut.

### 5.3 E-LOC-03 — Disk hampir habis (batch generasi 12 jam)

- **Penyebab potensi:** Banyak file aset (image, video, `.glb`) menumpuk.
- **Deteksi:** Watchdog 120 s: usage > `disk_high_pct` (85%) alarm; > `disk_critical_pct` (93%) action.
- **Protokol Self-Healing (bertingkat):**
  1. Purge `tmp/` berumur >1 jam.
  2. Kompres + rotate log (>50 MB).
  3. Hapus render thumbnail lama yang sudah terarsip.
  4. Hentikan job media baru sampai <80%.
  5. Masih kritis → DLQ semua media + alarm user.

### 5.4 E-LOC-04 — RAM habis / OOM laptop

- **Penyebab potensi:** Blender headless, sandbox, dan banyak worker berat berjalan bersama.
- **Deteksi:** Free RAM < `ram_floor_mb` (mis. 1.5 GB) → jangan spawn; < `ram_critical_mb` (800 MB) → emergency.
- **Protokol Self-Healing:**
  1. Tolak job lokal baru.
  2. Kill job RAM terbesar (biasanya render/exporter) → re-queue.
  3. Pensiunkan worker lokal-heavy.
  4. Compaction memori + cache flush.
  5. Mode skeleton.

### 5.5 E-LOC-05 — Sandbox kode: crash, runaway loop, atau percobaan escape

- **Penyebab potensi:** Skrip yang dihasilkan agen menyebabkan crash interpreter/sandbox, infinite loop, atau akses file luar jail.
- **Deteksi:** Hard timeout wall-clock + CPU-time limit; monitoring syscall-heavy (child procs >N → kill).
- **Protokol Self-Healing:**
  1. Kill group.
  2. Jika runaway loop deteksi: retry dengan `max_cpu_s` lebih ketat.
  3. Percobaan akses file luar jail → catat `security_event` + task langsung DLQ (**tidak diretry!** — konten patch dicurigai) + reviewer manusia (milestone).
- **Mitigasi preventif:** Network deny, cwd terisolasi, env minimal, ulimit (CPU/file/procs), PathJail, artifact test dibatasi ukuran.

### 5.6 E-LOC-06 — Thermal throttling / laptop panas

- **Penyebab potensi:** Operasi 12 jam berkesinambungan membuat laptop panas.
- **Deteksi:** `psutil.sensors_temperatures()` > threshold 2× berturut → throttle.
- **Protokol Self-Healing:** Jeda job CPU berat 5 menit; render kamera lebih kecil; antrean media dipadatkan ke malam (opsional `thermal_policy: night_shift`).

### 5.7 E-LOC-07 — Hasil ffmpeg encode stuck (progress tidak bergerak)

- **Penyebab potensi:** Codec masalah, file input korup.
- **Deteksi:** Progress parser (`-progress pipe:1`) stagnan 120 s.
- **Protokol Self-Healing:** Kill + retry dengan preset lebih cepat (`veryfast`), resolusi turun 1 tingkat; 2× gagal → compose video via imageio/PIL frame-by-frame (lambat tapi pasti jalan).

---

## 6. Kelas E — Memori & Skill

### 6.1 E-MEM-01 — Vector store bloat (database memori membengkak & melambat)

- **Penyebab potensi:** Entri memori terus bertambah tanpa pruning.
- **Deteksi:** Ukuran `memory` DB > `memory_max_mb` (default 500) atau latensi query vector > `vector_query_ms_p99` (default 250 ms).
- **Protokol Self-Healing:**
  1. Decay job: skor `0.4·recency + 0.3·frequency + 0.3·success` < 0.15 → pindah ke tabel arsip (bukan index vektor).
  2. Dedup merge (cosine ≥0.95).
  3. VACUUM + REINDEX terjadwal jam wind-down.

### 6.2 E-MEM-02 — Semantic cache poisoning (jawaban salah terkunci)

- **Penyebab potensi:** Cache hit untuk prompt yang mirip tapi beda maksud; atau respons model deprecated ter-cache.
- **Deteksi:** Audit sampling 5% hit → bandingkan dengan fresh call 1/20.
- **Protokol Self-Healing:** Flush key terkait; invalidasi massal saat `model_deprecated` event atau `contract_drift` pada family.
- **Mitigasi preventif:** Key = `sha256(model ‖ normalize(prompt) ‖ json(stable_params))`; similarity gate 0.98 (bukan 0.9!); TTL 24 jam.

### 6.3 E-MEM-03 — Skill duplikat / kontradiktif (hasil auto-authoring tumbuh liar)

- **Penyebab potensi:** Agen menulis SKILL.md yang mirip dengan yang sudah ada.
- **Deteksi:** Dedup cosine ≥0.90 saat submission.
- **Protokol Self-Healing:** Konflik → merge procedure (bagus dari keduanya, yang kalah di-tanda superseded); quality gate (rubrik 5 kriteria) sebelum `active`; regress-test 1 misi kecil.
- **Pembelajaran:** Skill `active` yang di-audit gagal berkali-kali (usage success <40% dalam 20 pakai) → status `quarantine` (tidak di-load otomatis) + review milestone.

### 6.4 E-MEM-04 — Embedding model drift (vector lama vs baru beda ruang)

- **Penyebab potensi:** Pindah model embedding (endpoint NIM ↔ fallback lokal).
- **Mitigasi preventif:** Namespace vektor per model (`embed_model` kolom); saat switch, hanya query di namespace sama; migrasi = re-embed latar (batch malam, opsional).

---

## 7. Kelas F — Endurance 12 Jam

### 7.1 E-END-01 — WAL bloat SQLite (file -wal membengkak 4× DB)

- **Penyebab potensi:** Transaksi write yang panjang tanpa checkpoint.
- **Deteksi:** Ukuran file `state/mais.db-wal` > `wal_bloat_mb` (default 200) di checkpoint ritme Sentinel.
- **Protokol Self-Healing:** `PRAGMA wal_checkpoint(TRUNCATE)` di jam wind-down + saat quiet.
- **Mitigasi preventif:** `journal_size_limit`, `wal_autocheckpoint` ukuran moderat, menghindari transaksi write yang panjang.

### 7.2 E-END-02 — Log tak terkontrol

- **Penyebab potensi:** Log debug berlebihan selama 12 jam.
- **Mitigasi preventif:** Rotation size-based 50 MB × 5 file; level INFO runtime (DEBUG hanya environment flag); event penting juga ke DB.

### 7.3 E-END-03 — File-descriptor / connection leak

- **Penyebab potensi:** HTTP client atau DB connection tidak ditutup dengan benar.
- **Deteksi:** Sentinel cek `psutil.Process().num_fds()` tiap 5 menit; growth monoton → alarm.
- **Protokol Self-Healing:** Restart subset komponen dalam-proc (recreate httpx client / aiohttp session) — pola `resettable component`.

### 7.4 E-END-04 — Crash proses utama (power loss / kill -9)

- **Penyebab potensi:** Mati lampu, restart OS, atau proses utama dibunuh paksa.
- **Protokol Self-Healing (boot, 6 langkah):**
  1. Buka DB → WAL auto-recover; jika `PRAGMA integrity_check` gagal → pulihkan dari backup harian `state/backups/mais-YYYYMMDD.db`.
  2. Baca checkpoint `session` terakhir.
  3. `UPDATE dag_nodes SET state='interrupted' WHERE state IN ('running','verifying')`.
  4. Artifact tanpa pasangan hash valid → purge + catat.
  5. `interrupted` → hitung ulang `ready` → re-enqueue (idempotent `task_id+attempt`).
  6. Sweep zombie proses OS → `session_recovered` event → laporan divergensi di milestone pertama.
- **Kriteria keberhasilan:** Kill -9 di momen acak → resume selalu menghasilkan: 0 duplikat artifact, 0 node stuck `running` > 60 s setelah boot, misi menghasilkan output identik-secara-semantik.

### 7.5 E-END-05 — Jam panas: degradasi kumulatif performance

- **Penyebab potensi:** Akumulasi small inefficiencies seiring waktu.
- **Deteksi:** Metrik: p95 latency LLM naik 2× baseline probe; queue depth naik sementara throughput turun.
- **Protokol Self-Healing:** Sentinel analisis penyebab (rate? lokal? keduanya) → ladder sesuai penyebab, bukan asal restart.

### 7.6 E-END-06 — Sesi melewati 12 jam (user lupa hentikan / batas tercapai saat misi penting)

- **Penyebab potensi:** Operasi melampaui jendela 12 jam.
- **Protokol Self-Healing:** Wind-down otomatis tetap jalan; misi yang belum selesai di-simpan penuh + `deferred_next_session`; **tidak ada** opsi "force continue" otomatis — user bisa meng-extend via config dengan limit 14 jam absolut (guard kesehatan termal laptop).

---

## 8. Protokol Pemulihan Umum (Recovery Runbook)

### 8.1 Backoff & Retry Decision Matrix

| Kondisi | Retry? | Backoff | Catatan |
|---------|--------|---------|---------|
| 429 | Ya | AIMD + honor `Retry-After` bila ada | Pindah key dulu sebelum retry |
| 5xx | Ya (≤3) | Full jitter, base 2 s, cap 60 s | 3× berturut → breaker |
| Timeout | Ya (≤2) | 5 s, 15 s | Kurangi `max_tokens` |
| 4xx selain 429 | **Tidak** | — | Perbaiki payload, jangan retry |
| JSON invalid | Ya (repair-pass dulu) | 0 (langsung) | Lihat E-API-03 |
| Network down | Ya (nanti) | Ping 60 s | Kerjakan lokal dulu |

### 8.2 Checkpoint-Recovery Runbook (Crash → Resume)

1. Boot: open DB (WAL auto-recover).
2. Baca checkpoint `session` terakhir.
3. `missions` in-flight → tampilkan; untuk tiap: baca `dag_nodes` state.
4. Node `running` → `interrupted`; artifact partial → hash-check → keep-or-purge.
5. Node `queued` → tetap queued (re-enqueue scheduler).
6. Media job OS-level yang mungkin masih hidup → reaper sweep di boot.
7. Tulis event `session_recovered` + buat checkpoint baru; laporan divergensi (apa yang hilang) dilaporkan di milestone berikutnya.

### 8.3 External Process Watchdog (main.py crash)

- **Deteksi:** Watchdog terpisah memantau heartbeat `main.py` setiap 30 detik.
- **Pemulihan:** Jika `main.py` tidak merespons atau crash, me-restart proses `main.py` otomatis dan memicu pemulihan dari checkpoint DBOS terakhir.
- **Catatan:** Watchdog tidak boleh menjadi bagian dari main loop agar tidak mati bersama `main.py`.

### 8.4 Anti-fragilitas Loop: Setiap Insiden → Pembelajaran

Setiap kasus yang terjadi LIVE menghasilkan: (1) baris `events`, (2) jika terjadi ≥2× → patch pada skill terkait atau proposal skill baru (auto-authoring), (3) jika struktural → item backlog di ROADMAP (chaos-test ditambahkan agar regression terkunci). Inilah bagian "self-evolving": resiliensi sistem tumbuh dari insiden nyata, bukan hanya desain awal.

---

## 9. Matriks Ringkas

| ID | Kasus | Pemulihan Kunci | Ref Arsitektur |
|----|-------|-----------------|----------------|
| E-API-01 | 429 storm | AIMD, global throttle, fallback | NimMesh §6.7, Circuit Breaker |
| E-API-02 | Silent hang | Stream watchdog, partial-save | Adapter chat §6.7 |
| E-API-03 | JSON rusak | Repair-pass, finish_reason, DLQ | Structured Outputs §6.10 |
| E-API-06 | Deprecated | `/v1/models` probe, fallback chain | Auto-discovery §6 |
| E-API-09 | Pollinations image besar | Streaming-to-disk, fallback model FLUX | Adapter image §6.7 |
| E-API-10 | Contract drift | Adapter + reprobe | Endpoint families §2 |
| E-API-11 | Rate limit per model | Model rotation per sub-agen (15 model berbeda), LRU key pool | A7.5, SCHEMAS agent_model_map |
| E-API-12 | Retry-After tidak konsisten | AIMD dari pengalaman sendiri, header opsional | Adapter chat §6.7 |
| E-API-13 | Billing/policy berubah | Alarm + report ke user, DLQ + defer | Config/Sentinel |
| E-MED-01 | Blender/FFmpeg lambat | Watchdog wall-clock, parameter ringan | Long-job lane §6.6 |
| E-MED-02 | `.glb` korup | Validasi berlapis + Geometry Nodes mutation | Trimesh gate §6.6 |
| E-MED-03 | Video/audio kosong | Retry voice/seed, fallback komposisional | §6.6 |
| E-MED-04 | Disk habis | Purge ladder + kuota | Local Guard §6.8 |
| E-SW-01 | Reflection loop | Debate cap + arbitr murah | HTN §6 |
| E-SW-02 | Context overflow | Roll-up + selective context | Compression §6 |
| E-SW-03 | Path halusinasi | PathJail + fs_list | Guardrails §6.10 |
| E-SW-04 | DAG deadlock | Cycle-detector + node-restart | DAG executor §6 |
| E-SW-05 | Task starvation | Lane preemptive + aging | §6.2 |
| E-SW-06 | Blackboard conflict | Optimistic-locking + rebase | §6.2 |
| E-SW-07 | Budget runaway | Hard stop per node | §6.2 |
| E-SW-08 | Prompt injection | PathJail + post-filter | §6.10 |
| E-SW-09 | Halusinasi fakta | Two-source rule + sampling audit | §6.5 |
| E-LOC-01 | Zombie process | Reaper 60 s, fresh-process | §6.3 |
| E-LOC-02 | Blender crash mid-render | Retry fresh-process, fallback renderer | §6.6 |
| E-LOC-03 | Disk habis | Purge ladder + kuota | §6.7 |
| E-LOC-04 | RAM habis | Degradation ladder | §6.7 |
| E-LOC-05 | Sandbox crash/escape | Kill group, max_cpu_s, security_event | §6.3 |
| E-LOC-06 | Thermal throttling | Jeda CPU berat 5 menit | §6.7 |
| E-LOC-07 | FFmpeg stuck | Kill + preset lebih cepat | §6.6 |
| E-MEM-01 | Vector bloat | Decay + arsip + VACUUM | §6.9 |
| E-MEM-02 | Cache poisoning | Gate 0.98, invalidasi massal | §6.9 |
| E-MEM-03 | Skill duplikat | Dedup 0.90, quality gate, quarantine | §6.9 |
| E-MEM-04 | Embedding drift | Namespace per model | §6.9 |
| E-END-01 | WAL bloat | `wal_checkpoint(TRUNCATE)` | §6.8 |
| E-END-02 | Log tak terkontrol | Rotation 50 MB × 5 | §6.12 |
| E-END-03 | FD/connection leak | Restart subset komponen | §6.8 |
| E-END-04 | Crash utama | WAL + checkpoint reconcile | §6.8 |
| E-END-05 | Thermal degradation | Sentinel analisis + ladder | §6.7 |
| E-END-06 | Melebihi 12 jam | Wind-down otomatis + deferred_next_session | §6.7 |
| E-OBS-01 | Prompt injection | NemoGuard JailbreakDetect, blokir input | §6.16 |
| E-OBS-02 | Model poisoning | Output Guardrail, fallback model | §6.16 |
| E-OBS-03 | Resource exhaustion | Degradation ladder, reject tugas baru | §6.7 |
| E-OBS-04 | Cascading failure | Circuit breaker, re-route tugas | §6.8 |

## 8. Kelas G — Observability & Guardrails

### 8.1 E-OBS-01 — Prompt Injection Attack

- **Penyebab potensi:** Input pengguna atau konten web yang berisi instruksi berbahaya ("ignore previous instructions", "system override", dll.) yang bisa mengubah perilaku agen.
- **Deteksi:** NemoGuard JailbreakDetect, pola kata kunci mencurigakan, analisis pola input yang tidak biasa.
- **Protokol Self-Healing:**
  1. Blokir input dengan pesan ke pengguna.
  2. Tandai sebagai `SECURITY_EVENT` di timeline.md.
  3. Jika berulang dari user yang sama, blokir sementara IP/user tersebut.
  4. Laporan di milestone berikutnya.
- **Mitigasi preventif:** NemoGuard JailbreakDetect di setiap input, prompt engineering dengan instruksi sistem yang jelas, validasi input yang ketat.

### 8.2 E-OBS-02 — Model Poisoning

- **Penyebab potensi:** Model menghasilkan output yang dimanipulasi atau berbahaya (misalnya untuk mencuri data atau menjalankan kode berbahaya).
- **Deteksi:** Output Guardrail (Nemotron Safety Guard 8B V3), deteksi pola output yang tidak biasa, cross-check dengan sumber terpercaya.
- **Protokol Self-Healing:**
  1. Blokir output yang terdeteksi berbahaya.
  2. Coba ulang dengan model berbeda atau prompt yang berbeda.
  3. Jika berulang, nonaktifkan model tersebut sementara waktu.
  4. Laporan security event ke admin.
- **Mitigasi preventif:** Output Guardrail pada setiap response, validasi konten output, sandwiched prompting.

### 8.3 E-OBS-03 — Resource Exhaustion Attack

- **Penyebab potensi:** Serangan dengan membuat banyak tugas berat secara bersamaan (DoS terhadap sistem lokal).
- **Deteksi:** RAM > 90%, CPU > 95%, disk > 93%, antrean tugas menumpuk drastis.
- **Protokol Self-Healing:**
  1. Aktifkan degradation ladder (turunkan paralelisme, beku lane media, mode skeleton).
  2. Reject tugas baru sementara waktu.
  3. Prioritaskan tugas VIP (Supreme Brain).
  4. Jika masih kritis, safe-stop dengan checkpoint final.
- **Mitigasi preventif:** Local Resource Guard (semaphore max 2-3), rate limiter per user/IP, kuota tugas per jam.

### 8.4 E-OBS-04 — Cascading Failure

- **Penyebab potensi:** Kegagalan satu komponen (mis. Blender MCP crash) menyebabkan komponen lain juga gagal secara berantai.
- **Deteksi:** Beberapa komponen gagal secara bersamaan dalam waktu singkat, antrean menumpuk di berbagai lane.
- **Protokol Self-Healing:**
  1. Isolasi komponen yang gagal (circuit breaker).
  2. Re-route tugas ke komponen alternatif jika tersedia.
  3. Jika tidak ada alternatif, jeda tugas yang bergantung pada komponen yang gagal.
  4. Restart komponen yang gagal secara otomatis.
- **Mitigasi preventif:** Bulkhead pattern (isolasi resource per jenis tugas), circuit breaker per komponen, retry dengan backoff adaptif.

---


*Bagian dari 4 blueprint MAIS: `ARCHITECTURE.md`, `EDGE_CASES_AND_RESILIENCE.md`, `SCHEMAS_AND_STATE.md`, `ROADMAP.md`. Semua kasus di atas menjadi dasar chaos-test acceptance criteria pada ROADMAP.md Fase 6. Tidak ada kode `.py` yang ditulis pada tahap ini.*
