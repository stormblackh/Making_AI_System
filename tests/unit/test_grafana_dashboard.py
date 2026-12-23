"""Test unit core/observability/grafana_dashboard (Fase 8, W5-B).

Offline: dashboard digenerate dari Settings fixture; konsistensi expr PromQL
dicek silang terhadap katalog metrik PrometheusExporter pada DB kosong.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from core.config_loader import Settings
from core.observability.grafana_dashboard import (
    DASHBOARD_FILE,
    DATASOURCE_UID,
    generate_dashboard,
    write_dashboard,
)
from core.observability.prometheus_client import PrometheusExporter
from core.state.db import Database

# Judul → tipe panel yang dijanjikan spesifikasi W5-B.
EXPECTED_PANELS = {
    "LLM RPM per model": "timeseries",
    "Latency p99 per model": "timeseries",
    "Error rate %": "gauge",
    "Queue depth per lane": "timeseries",
    "RAM/disk/CPU proses": "timeseries",
    "Ladder level / breaker open": "stat",
    "Guardrail events per type": "timeseries",
    "Cache hit / missions completed": "stat",
}


def test_generate_dashboard_structure(settings: Settings) -> None:
    dash = generate_dashboard(settings)
    assert dash["uid"]
    assert dash["title"].startswith("MAIS Swarm")
    assert dash["refresh"] == f"{settings.observability.grafana.refresh_s}s"
    assert dash["timezone"] == settings.meta.timezone
    panels = dash["panels"]
    assert len(panels) >= 8
    ids = [p["id"] for p in panels]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    for panel in panels:
        assert panel["title"]
        assert panel["type"] in {"timeseries", "gauge", "stat"}
        assert "fieldConfig" in panel and "defaults" in panel["fieldConfig"]
        assert panel["fieldConfig"]["overrides"] == []
        grid = panel["gridPos"]
        assert 0 < grid["w"] <= 24 and 0 <= grid["x"] <= 23 and grid["h"] > 0
        assert panel["datasource"]["uid"] == DATASOURCE_UID
        targets = panel["targets"]
        assert targets, f"panel {panel['title']} tanpa target"
        for target in targets:
            assert target["expr"].strip(), f"expr kosong di {panel['title']}"
            assert target["datasource"]["uid"] == DATASOURCE_UID
            assert target["refId"]
    kinds = {p["title"]: p["type"] for p in panels}
    for title, ptype in EXPECTED_PANELS.items():
        assert kinds[title] == ptype, f"panel {title} harusnya {ptype}"


def test_dashboard_grid_24_columns(settings: Settings) -> None:
    """Grid 24 kolom: setiap baris (y sama) total lebar panel <= 24."""
    panels = generate_dashboard(settings)["panels"]
    rows: dict[int, int] = {}
    for panel in panels:
        rows.setdefault(panel["gridPos"]["y"], 0)
        rows[panel["gridPos"]["y"]] += panel["gridPos"]["w"]
    assert rows and all(width <= 24 for width in rows.values())


def test_dashboard_json_roundtrip(settings: Settings) -> None:
    dash = generate_dashboard(settings)
    text = json.dumps(dash, ensure_ascii=False)
    assert json.loads(text) == dash  # serializable & round-trip identik


def test_exprs_target_exported_metrics(settings: Settings, db: Database) -> None:
    """Semua metrik mais_ di expr panel HARUS diekspor prometheus_client.

    DB kosong dipakai sengaja: katalog famili statis tetap muncul di output
    collect() walau tanpa sampel.
    """
    body = PrometheusExporter(settings, db).collect()
    families = {
        m.group(1) for m in re.finditer(r"^# TYPE (mais_[a-z0-9_]+) gauge$", body, re.M)
    }
    assert len(families) >= 30  # sanity: katalog ikut ter-render
    for panel in generate_dashboard(settings)["panels"]:
        for target in panel["targets"]:
            for metric in re.findall(r"mais_[a-z0-9_]+", target["expr"]):
                assert metric in families, (
                    f"{metric} (panel {panel['title']}) tidak diekspor exporter"
                )


def test_write_dashboard_custom_dir(settings: Settings, tmp_path: Path) -> None:
    out = write_dashboard(settings, out_dir=tmp_path / "dash")
    assert out == tmp_path / "dash" / DASHBOARD_FILE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert len(data["panels"]) >= 8


def test_write_dashboard_default_dir(settings: Settings, tmp_root: Path) -> None:
    """Default: <dashboard_dir>/dashboards/mais.json di bawah root settings."""
    out = write_dashboard(settings)
    assert out == tmp_root / "deploy" / "grafana" / "dashboards" / DASHBOARD_FILE
    assert out.exists()
    # tulis ulang tetap valid (idempoten + atomic replace).
    assert write_dashboard(settings) == out
    assert len(json.loads(out.read_text(encoding="utf-8"))["panels"]) == 8
