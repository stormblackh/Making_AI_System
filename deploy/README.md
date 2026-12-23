# deploy/ — Stack Observability Eksternal MAIS (Fase 8)

Tumpukan kontainer untuk memantau MAIS dari luar proses utama:

| Service    | Image                              | Port host | Fungsi                                                        |
|------------|------------------------------------|-----------|---------------------------------------------------------------|
| prometheus | `prom/prometheus:v3.1.0`           | 9090      | Scrape endpoint `/metrics` exporter MAIS, simpan time-series  |
| grafana    | `grafana/grafana:11.4.0`           | 3000      | Dashboard `mais.json` (provisioning otomatis, admin/`mais`)   |
| jaeger     | `jaegertracing/all-in-one:1.62.0`  | 16686 + 4318 | Terima OTLP/HTTP span MAIS + UI pencarian trace            |

Dashboard Grafana (`grafana/dashboards/mais.json`) digenerate programmatically
dari `core/observability/grafana_dashboard.py` — jangan edit manual; regenerate
dengan:

```bash
python -c "from core.config_loader import load_config; from core.observability.grafana_dashboard import write_dashboard; print(write_dashboard(load_config()))"
```

## 1. Menjalankan stack

```bash
cd deploy
docker compose up -d          # tarik image + start prometheus/grafana/jaeger
docker compose ps             # pastikan ketiganya running/healthy
```

Akses: Grafana `http://localhost:3000` (login `admin` / `mais`), Prometheus
`http://localhost:9090/targets`, Jaeger `http://localhost:16686`.

## 2. Mengaktifkan observability di sisi MAIS

Flag default **off**. Edit `config/swarm_config.yaml` (bagian `observability`),
lalu jalankan ulang `mais run`:

```yaml
observability:
  prometheus:
    enabled: true            # exporter /metrics di 127.0.0.1:9101
  otel:
    enabled: true            # export span ke http://127.0.0.1:4318/v1/traces
  grafana:
    dashboard_dir: "deploy/grafana/"
```

- `prometheus.enabled` → `PrometheusExporter` menyajikan text format v0.0.4 di
  `host:port` + `path` (default `127.0.0.1:9101/metrics`).
- `otel.enabled` → `OtlpExporter` mengirim span `distributed_traces` ke
  endpoint OTLP/HTTP (default port 4318 milik Jaeger di atas).

## 3. Peta port

| Port | Pemakai                | Keterangan                                    |
|------|------------------------|-----------------------------------------------|
| 9101 | MAIS (host)            | Endpoint `/metrics` yang di-scrape Prometheus |
| 9090 | prometheus (kontainer) | UI/API Prometheus                             |
| 3000 | grafana (kontainer)    | UI Grafana                                    |
| 4318 | jaeger (kontainer)     | Collector OTLP/HTTP (`/v1/traces`)            |
| 16686| jaeger (kontainer)     | UI Jaeger (cari trace `service.name=mais`)    |

## 4. Troubleshooting singkat

1. **Prometheus target DOWN (`host.docker.internal` tidak resolve)** — default
   di Docker Desktop (macOS/Windows). Di Docker Engine Linux, pilih salah satu:
   - `extra_hosts`: tambahkan pada service `prometheus` di `docker-compose.yml`:
     ```yaml
     extra_hosts:
       - "host.docker.internal:host-gateway"
     ```
   - atau `network_mode: host` pada service `prometheus` (hapus `ports:`, ganti
     target di `prometheus.yml` menjadi `127.0.0.1:9101`).
2. **Grafana kosong / "No data"** — pastikan (a) exporter MAIS jalan
   (`curl http://127.0.0.1:9101/metrics | head`), (b) target Prometheus UP di
   `http://localhost:9090/targets`, (c) rentang waktu dashboard mencakup
   aktivitas swarm (`now-6h` default).
3. **Jaeger tidak menerima trace** — cek `settings.observability.otel.enabled:
   true`, endpoint menunjuk `http://127.0.0.1:4318/v1/traces`, dan log MAIS
   (warning `export OTLP` berarti span tetap pending & akan dikirim ulang).
4. **Port bentrok** — ubah sisi kiri mapping (mis. `"31000:3000"`) di
   `docker-compose.yml`; port kanan adalah port kontainer dan tidak boleh diubah.
5. **Dashboard tidak muncul di Grafana** — pastikan path volume
   `./grafana/dashboards` berisi `mais.json` (regenerate via perintah di atas)
   lalu `docker compose restart grafana`.
