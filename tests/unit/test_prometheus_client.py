"""Test unit core/observability/prometheus_client (Fase 8, W5-B).

Semua offline: data sample ditanam langsung ke DB fixture (meniru pencatatan
engine/Sentinel), server HTTP dites pada port ephemeral (config port=0) lalu
di-GET via httpx.AsyncClient — tidak ada jaringan sungguhan.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from core.config_loader import Settings
from core.ids import new_id, now_iso
from core.observability.prometheus_client import CONTENT_TYPE, PrometheusExporter
from core.state.db import Database

# "Sekarang" diambil saat modul dimuat; seed memakai offset relatif darinya.
NOW = datetime.now(UTC)
HOUR = NOW.strftime("%Y-%m-%dT%H:00:00")
SAMPLE_RE = re.compile(r"^(mais_[a-zA-Z0-9_]+)(\{.*\})? (\S+)$")


def _iso(dt: datetime) -> str:
    """Format datetime → ISO gaya now_iso (milidetik + Z)."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _insert_call(
    db: Database,
    *,
    ts: str,
    model: str = "test-model",
    key_idx: int = 1,
    status: int = 200,
    latency_ms: int = 120,
) -> None:
    """Tanam satu baris llm_calls (meniru pencatatan NimEngine)."""
    db.execute(
        """INSERT INTO llm_calls
               (id, task_id, mission_id, key_idx, model, family, prompt_tokens,
                output_tokens, http_status, error_code, latency_ms, attempt,
                started_at, finished_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (new_id("call_"), None, None, key_idx, model, "chat", 10, 5,
         status, None, latency_ms, 0, ts, ts),
    )


def _seed(db: Database) -> None:
    """Data sample lintas sumber: llm_calls, queue, mesh, guardrail, dsb."""
    now = now_iso()
    # --- llm_calls: 4 call dalam 1 jam terakhir (latency 100/200/300/1000,
    # satu berstatus 500) + 1 call 2 jam lalu (hanya terhitung di total key).
    _insert_call(db, ts=_iso(NOW - timedelta(minutes=5)), latency_ms=100)
    _insert_call(db, ts=_iso(NOW - timedelta(minutes=4)), latency_ms=200)
    _insert_call(db, ts=_iso(NOW - timedelta(minutes=3)), latency_ms=300)
    _insert_call(db, ts=_iso(NOW - timedelta(minutes=2)), status=500, latency_ms=1000)
    _insert_call(db, ts=_iso(NOW - timedelta(hours=2)), latency_ms=999)
    # --- task_queue (perlu misi + node karena FK): 2 worker_chat + 1 control.
    db.execute(
        "INSERT INTO missions(id, raw_input, mission_spec, status, budget_tokens,"
        " created_at, session_id) VALUES(?,?,?,?,?,?,?)",
        ("m_1", "misi uji", "{}", "completed", 1000, now, "run_1"),
    )
    db.execute(
        """INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,
               state, attempt, est_cost, debate_depth, version, created_at, updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
        ("n_1", "m_1", "code", "judul", "[]", "pending", 0, "{}", 0, 1, now, now),
    )
    for lane in ("worker_chat", "worker_chat", "control"):
        db.execute(
            "INSERT INTO task_queue(id, node_id, lane, priority, ready_at,"
            " enqueued_at, runner) VALUES(?,?,?,?,?,?,?)",
            (new_id("task"), "n_1", lane, 5.0, now, now, "network"),
        )
    # --- key pool & model health.
    db.execute(
        "INSERT INTO key_pool_state(key_idx, status, capacity_rpm, last_used_at,"
        " last_429_at, consecutive_429) VALUES(?,?,?,?,?,?)",
        (1, "active", 38, now, None, 0),
    )
    db.execute(
        "INSERT INTO key_pool_state(key_idx, status, capacity_rpm, last_used_at,"
        " last_429_at, consecutive_429) VALUES(?,?,?,?,?,?)",
        (2, "cooldown", 20, now, now, 3),
    )
    db.execute(
        "INSERT INTO model_health(model, breaker, err_rate_15m, p95_latency,"
        " present_in_manifest, last_probe_at) VALUES(?,?,?,?,?,?)",
        ("test-model", "open", 12.5, 950, 1, now),
    )
    db.execute(
        "INSERT INTO model_health(model, breaker, err_rate_15m, p95_latency,"
        " present_in_manifest, last_probe_at) VALUES(?,?,?,?,?,?)",
        ("other-model", "closed", 0.0, 100, 1, now),
    )
    # --- guardrail events 24 jam: 2 prompt_injection + 1 content_safety
    #     (+1 prompt_injection 25 jam lalu → di luar jendela).
    for guard_type, ts in (
        ("prompt_injection", now),
        ("prompt_injection", now),
        ("content_safety", now),
        ("prompt_injection", _iso(NOW - timedelta(hours=25))),
    ):
        db.execute(
            "INSERT INTO guardrail_events(id, guardrail_type, input_hash, output_hash,"
            " action_taken, confidence, agent_id, mission_id, timestamp, details)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (new_id("gr_"), guard_type, None, None, "block", 0.9, None, None, ts, None),
        )
    # --- agregat per jam + cekpoin heartbeat ladder freeze_media (indeks 2).
    db.execute(
        "INSERT INTO metrics_hourly(hour, rpm_avg, total_calls, calls_429, tokens_in,"
        " tokens_out, tasks_done, tasks_dlq, media_generated, disk_free_mb, ram_free_mb)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (HOUR, 2.5, 150, 3, 1000, 500, 7, 1, 2, 4096, 8192),
    )
    db.execute(
        "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json, wal_lsn,"
        " created_at) VALUES(?,?,?,?,?,?,?)",
        (new_id("ckpt"), "heartbeat", None, None,
         json.dumps({"level": "freeze_media", "paused": False}), None, now),
    )
    # --- cache + passthrough observability_metrics (nilai terbaru menang).
    db.execute(
        "INSERT INTO semantic_cache(cache_key, model, response, prompt_hash, hits,"
        " created_at, expires_at) VALUES(?,?,?,?,?,?,?)",
        ("k1", "test-model", "{}", "h1", 5, now, now),
    )
    for value, ts in ((0.42, _iso(NOW - timedelta(seconds=30))), (0.9, now)):
        db.execute(
            "INSERT INTO observability_metrics(id, metric_name, metric_value,"
            " model_name, key_idx, agent_id, timestamp, tags) VALUES(?,?,?,?,?,?,?,?)",
            (new_id("om_"), "worker_utilization", value, None, None,
             "agent_x", ts, json.dumps({"division": "code"})),
        )


def _sample(body: str, name: str, labels: str = "") -> float:
    """Nilai sampel metrik (float) dari body text format; raise bila tak ada."""
    prefix = f"{name}{{{labels}}} " if labels else f"{name} "
    for line in body.splitlines():
        if line.startswith(prefix):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"sampel tidak ditemukan: {prefix.strip()}")


# ------------------------------------------------------------------ format umum


def test_collect_empty_db_still_lists_catalog(settings: Settings, db: Database) -> None:
    """DB kosong: semua famili statis tetap punya header HELP/TYPE."""
    body = PrometheusExporter(settings, db).collect()
    lines = body.splitlines()
    helps = [ln for ln in lines if ln.startswith("# HELP mais_")]
    types = [ln for ln in lines if ln.startswith("# TYPE mais_")]
    assert len(helps) >= 30
    assert len(helps) == len(types)
    assert "# TYPE mais_llm_rpm_1h gauge" in lines
    assert "# TYPE mais_ladder_level gauge" in lines
    assert "# TYPE mais_process_cpu_percent gauge" in lines
    assert "# TYPE mais_guardrail_events_24h gauge" in lines


def test_collect_format_valid(settings: Settings, db: Database) -> None:
    """Format v0.0.4 valid: HELP/TYPE berpasangan, sampel parseable float."""
    _seed(db)
    body = PrometheusExporter(settings, db).render()  # alias collect
    lines = body.splitlines()
    samples = [ln for ln in lines if ln and not ln.startswith("#")]
    assert samples
    for line in samples:
        match = SAMPLE_RE.match(line)
        assert match, f"baris sampel ilegal: {line!r}"
        float(match.group(3))  # angka float parseable
    for name in re.findall(r"^# TYPE (mais_\S+) gauge$", body, re.M):
        assert re.fullmatch(r"mais_[a-z0-9_]+", name), name


# ------------------------------------------------------------------ nilai dari DB


def test_collect_llm_aggregates(settings: Settings, db: Database) -> None:
    _seed(db)
    body = PrometheusExporter(settings, db).collect()
    assert _sample(body, "mais_llm_calls_1h", 'model="test-model"') == 4.0
    assert _sample(body, "mais_llm_rpm_1h", 'model="test-model"') == pytest.approx(4 / 60)
    assert _sample(body, "mais_llm_error_rate_1h", 'model="test-model"') == 25.0
    # nearest-rank: p50 → 200, p99 → 1000 dari [100, 200, 300, 1000].
    assert _sample(body, "mais_llm_latency_p50_ms", 'model="test-model"') == 200.0
    assert _sample(body, "mais_llm_latency_p99_ms", 'model="test-model"') == 1000.0
    # call 2 jam lalu hanya terhitung di total histori per key.
    assert _sample(body, "mais_llm_calls_key_total", 'key="1"') == 5.0


def test_collect_queue_mesh_ladder_guardrail(settings: Settings, db: Database) -> None:
    _seed(db)
    body = PrometheusExporter(settings, db).collect()
    assert _sample(body, "mais_queue_depth", 'lane="worker_chat"') == 2.0
    assert _sample(body, "mais_queue_depth", 'lane="control"') == 1.0
    assert _sample(body, "mais_key_status_code", 'key="1"') == 0.0
    assert _sample(body, "mais_key_status_code", 'key="2"') == 1.0
    assert _sample(body, "mais_key_consecutive_429", 'key="2"') == 3.0
    assert _sample(body, "mais_model_breaker_state", 'model="test-model"') == 2.0
    assert _sample(body, "mais_model_breaker_open", 'model="test-model"') == 1.0
    assert _sample(body, "mais_model_breaker_open", 'model="other-model"') == 0.0
    assert _sample(body, "mais_model_latency_p95_ms", 'model="test-model"') == 950.0
    # ladder default: [reduce_parallelism, freeze_media, skeleton, safe_stop].
    assert _sample(body, "mais_ladder_level") == 2.0
    assert _sample(body, "mais_ladder_paused") == 0.0
    assert _sample(body, "mais_guardrail_events_24h", 'type="prompt_injection"') == 2.0
    assert _sample(body, "mais_guardrail_events_24h", 'type="content_safety"') == 1.0


def test_collect_hourly_totals_passthrough(settings: Settings, db: Database) -> None:
    _seed(db)
    body = PrometheusExporter(settings, db).collect()
    assert _sample(body, "mais_hourly_rpm", f'hour="{HOUR}"') == 2.5
    assert _sample(body, "mais_hourly_calls", f'hour="{HOUR}"') == 150.0
    assert _sample(body, "mais_hourly_tasks_done", f'hour="{HOUR}"') == 7.0
    assert _sample(body, "mais_cache_hits_total") == 5.0
    assert _sample(body, "mais_cache_entries") == 1.0
    assert _sample(body, "mais_missions_completed") == 1.0
    # passthrough observability_metrics: nilai TERBARU per metric_name+tags.
    labels = 'agent="agent_x",division="code"'
    assert _sample(body, "mais_worker_utilization", labels) == 0.9


def test_collect_process_metrics_present(settings: Settings, db: Database) -> None:
    """Metrik live psutil selalu ada (angka float parseable)."""
    body = PrometheusExporter(settings, db).collect()
    for name in (
        "mais_process_cpu_percent",
        "mais_process_virtual_memory_percent",
        "mais_process_memory_available_mb",
        "mais_process_disk_percent",
        "mais_process_threads",
    ):
        value = _sample(body, name)
        assert value >= 0.0


# ------------------------------------------------------------------ server HTTP


async def test_http_server_ephemeral_port(settings: Settings, db: Database) -> None:
    """Start di port 0 → GET path config = 200 + text format; path lain 404."""
    settings.observability.prometheus.port = 0
    exporter = PrometheusExporter(settings, db)
    await exporter.start()  # idempoten
    await exporter.start()
    base = f"http://{settings.observability.prometheus.host}:{exporter.port}"
    try:
        assert exporter.port > 0
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base}{settings.observability.prometheus.path}")
            assert resp.status_code == 200
            assert resp.headers["content-type"] == CONTENT_TYPE
            assert "# TYPE mais_process_cpu_percent gauge" in resp.text
            not_found = await client.get(f"{base}/nope")
            assert not_found.status_code == 404
    finally:
        await exporter.stop()
    # setelah stop: port tertutup (koneksi ditolak) dan stop idempoten.
    async with httpx.AsyncClient(timeout=5.0) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(f"{base}{settings.observability.prometheus.path}")
    await exporter.stop()


async def test_stop_without_start_is_noop(settings: Settings, db: Database) -> None:
    exporter = PrometheusExporter(settings, db)
    await exporter.stop()  # tidak boleh raise
    assert exporter.port == settings.observability.prometheus.port
