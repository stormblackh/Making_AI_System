"""grafana_dashboard — bangun dashboard Grafana JSON v10 programmatically (Fase 8).

Mapping panel → metrik ``mais_`` yang diekspor ``core/observability/prometheus_client.py``
(uid datasource = ``mais-prom``, diprovision deploy/grafana/provisioning):

  1. LLM RPM per model (timeseries)      → mais_llm_rpm_1h, mais_hourly_rpm
  2. Latency p99 per model (timeseries)  → mais_llm_latency_p99_ms,
                                            mais_llm_latency_p50_ms
  3. Error rate % (gauge)                → max(mais_llm_error_rate_1h),
                                            avg(mais_model_error_rate_15m)
  4. Queue depth per lane (timeseries)   → mais_queue_depth
  5. RAM/disk/CPU proses (timeseries)    → mais_process_virtual_memory_percent,
                                            mais_process_disk_percent,
                                            mais_process_cpu_percent
  6. Ladder level / breaker open (stat)  → mais_ladder_level,
                                            sum(mais_model_breaker_open)
  7. Guardrail events per type (timeseries) → mais_guardrail_events_24h
  8. Cache hit / missions completed (stat)  → mais_cache_hits_total,
                                              mais_missions_completed

Semua panel grid 24 kolom (2 panel per baris, masing-masing lebar 12) dan
punya fieldConfig + targets ber-expr PromQL non-kosong. Refresh mengikuti
``settings.observability.grafana.refresh_s``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.config_loader import Settings
from core.paths import atomic_write_text

# Uid datasource Prometheus (harus sama dengan provisioning deploy/).
DATASOURCE_UID = "mais-prom"
DASHBOARD_UID = "mais-overview"
DASHBOARD_FILE = "mais.json"

_DS = {"type": "prometheus", "uid": DATASOURCE_UID}


def _panel(
    panel_id: int,
    title: str,
    ptype: str,
    grid: tuple[int, int, int, int],
    targets: list[tuple[str, str]],
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bangun satu panel Grafana; grid = (x, y, w, h) dalam grid 24 kolom."""
    x, y, w, h = grid
    options: dict[str, Any]
    if ptype == "timeseries":
        options = {
            "legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
            "tooltip": {"mode": "multi", "sort": "desc"},
        }
    else:  # gauge / stat
        options = {
            "colorMode": "value",
            "graphMode": "area",
            "justifyMode": "auto",
            "orientation": "auto",
            "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
            "textMode": "auto",
            "wideLayout": True,
        }
    return {
        "id": panel_id,
        "title": title,
        "type": ptype,
        "datasource": dict(_DS),
        "gridPos": {"h": h, "w": w, "x": x, "y": y},
        "fieldConfig": {"defaults": dict(defaults or {}), "overrides": []},
        "options": options,
        "targets": [
            {
                "datasource": dict(_DS),
                "expr": expr,
                "legendFormat": legend,
                "refId": chr(65 + idx),  # A, B, C ...
            }
            for idx, (expr, legend) in enumerate(targets)
        ],
    }


def generate_dashboard(settings: Settings) -> dict[str, Any]:
    """Bangun dict dashboard Grafana lengkap dari Settings (tanpa menulis file)."""
    grafana = settings.observability.grafana
    panels = [
        _panel(
            1, "LLM RPM per model", "timeseries", (0, 0, 12, 8),
            [("mais_llm_rpm_1h", "{{model}} (1 jam)"),
             ("mais_hourly_rpm", "agregat jam {{hour}}")],
            defaults={"unit": "reqps"},
        ),
        _panel(
            2, "Latency p99 per model", "timeseries", (12, 0, 12, 8),
            [("mais_llm_latency_p99_ms", "p99 {{model}}"),
             ("mais_llm_latency_p50_ms", "p50 {{model}}")],
            defaults={"unit": "ms"},
        ),
        _panel(
            3, "Error rate %", "gauge", (0, 8, 12, 8),
            [("max(mais_llm_error_rate_1h)", "LLM 1 jam (max)"),
             ("avg(mais_model_error_rate_15m)", "model_health 15 m (avg)")],
            defaults={"unit": "percent", "min": 0, "max": 100},
        ),
        _panel(
            4, "Queue depth per lane", "timeseries", (12, 8, 12, 8),
            [("mais_queue_depth", "lane {{lane}}")],
        ),
        _panel(
            5, "RAM/disk/CPU proses", "timeseries", (0, 16, 12, 8),
            [("mais_process_virtual_memory_percent", "RAM %"),
             ("mais_process_disk_percent", "disk %"),
             ("mais_process_cpu_percent", "CPU %")],
            defaults={"unit": "percent"},
        ),
        _panel(
            6, "Ladder level / breaker open", "stat", (12, 16, 12, 8),
            [("mais_ladder_level", "ladder (0=L0)"),
             ("sum(mais_model_breaker_open)", "breaker open")],
        ),
        _panel(
            7, "Guardrail events per type", "timeseries", (0, 24, 12, 8),
            [("mais_guardrail_events_24h", "{{type}} (24 jam)")],
        ),
        _panel(
            8, "Cache hit / missions completed", "stat", (12, 24, 12, 8),
            [("mais_cache_hits_total", "cache hits"),
             ("mais_missions_completed", "misi selesai")],
        ),
    ]
    return {
        "annotations": {"list": []},
        "editable": True,
        "fiscalYearStartMonth": 0,
        "graphTooltip": 1,
        "id": None,
        "links": [],
        "liveNow": False,
        "panels": panels,
        "refresh": f"{grafana.refresh_s}s",
        "schemaVersion": 39,  # Grafana v10/v11
        "tags": ["mais", "swarm", "observability"],
        "templating": {"list": []},
        "time": {"from": "now-6h", "to": "now"},
        "timepicker": {},
        "timezone": settings.meta.timezone,
        "title": f"MAIS Swarm — {settings.meta.name}",
        "uid": DASHBOARD_UID,
        "version": 1,
        "weekStart": "",
    }


def write_dashboard(settings: Settings, out_dir: Path | None = None) -> Path:
    """Tulis dashboard JSON ke ``<dashboard_dir>/dashboards/mais.json`` (atomik).

    ``out_dir`` meng-OVERRIDE direktori tujuan (dipakai test); return path file.
    """
    if out_dir is None:
        base = Path(settings.observability.grafana.dashboard_dir)
        if not base.is_absolute():
            base = settings.root / base
        out_dir = base / "dashboards"
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / DASHBOARD_FILE
    payload = generate_dashboard(settings)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return path
