"""prometheus_client — ekspos metrik MAIS ke Prometheus text format v0.0.4 (Fase 8).

Sumber: psutil live (RAM/disk/CPU/fd/thread), tabel observability_metrics (gauge
passthrough ``mais_<metric_name>`` — nilai TERBARU per metric_name+tags),
metrics_hourly (24 jam, label hour), llm_calls (RPM/p50/p99/error-rate 1 jam per
model + total per key), task_queue (depth per lane), key_pool_state + model_health
(breaker ordinal), guardrail_events (24 jam per type), checkpoints heartbeat
(level ladder L0=0, anak tangga i), semantic_cache + missions (total).
Famili statis di ``_STATIC_FAMILIES`` selalu punya header # HELP/# TYPE meski
tanpa sampel. Server HTTP stdlib (asyncio.start_server) di thread terpisah
via asyncio.to_thread; GET <path> dijawab body collect().
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import psutil

from core.config_loader import Settings
from core.state.db import Database

logger = logging.getLogger("mais.prometheus")

# Content-type resmi Prometheus text format v0.0.4.
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# Ordinal status utk gauge numerik: key pool & breaker model.
_KEY_STATE_CODE = {"active": 0, "cooldown": 1, "suspect": 2, "dead": 3}
_BREAKER_CODE = {"closed": 0, "half_open": 1, "open": 2}
_L0 = "L0"  # nama level ladder normal Sentinel
# Famili statis yang selalu dirender (header tetap muncul walau tanpa sampel).
_STATIC_FAMILIES: tuple[str, ...] = tuple("""
    mais_process_virtual_memory_percent mais_process_memory_available_mb
    mais_process_disk_percent mais_process_cpu_percent mais_process_fds
    mais_process_threads mais_ladder_level mais_ladder_paused
    mais_key_status_code mais_key_capacity_rpm mais_key_consecutive_429
    mais_model_breaker_state mais_model_breaker_open mais_model_error_rate_15m
    mais_model_latency_p95_ms mais_queue_depth mais_llm_calls_1h
    mais_llm_rpm_1h mais_llm_error_rate_1h mais_llm_latency_p50_ms
    mais_llm_latency_p99_ms mais_llm_calls_key_total mais_hourly_rpm
    mais_hourly_calls mais_hourly_calls_429 mais_hourly_tokens_in
    mais_hourly_tokens_out mais_hourly_tasks_done mais_hourly_tasks_dlq
    mais_hourly_media_generated mais_guardrail_events_24h mais_cache_hits_total
    mais_cache_entries mais_missions_completed
""".split())

# Satu famili = daftar sampel (label-set, nilai).
_Samples = list[tuple[dict[str, Any], float]]


def _sanitize_metric_name(raw: str) -> str:
    """Normalisasi nama metrik bebas ke snake_case valid Prometheus + prefix mais_."""
    name = re.sub(r"[^a-zA-Z0-9_]", "_", raw.strip()).lower()
    name = re.sub(r"_+", "_", name).strip("_") or "unnamed"
    return name if name.startswith("mais_") else f"mais_{name}"


def _fmt(value: float) -> str:
    """Format nilai float sesuai text format (NaN/Inf dieja khusus)."""
    if math.isnan(value):
        return "NaN"
    if value == math.inf:
        return "+Inf"
    return "-Inf" if value == -math.inf else format(value, "g")


def _escape(label_value: str) -> str:
    """Escape nilai label: backslash, kutip, newline."""
    return label_value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _cutoff_iso(hours: float) -> str:
    """Timestamp ISO batas bawah jendela `hours` jam terakhir (format now_iso)."""
    dt = datetime.now(UTC) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _percentile(sorted_values: list[int], pct: float) -> float | None:
    """Persentil nearest-rank (pct 0..100) dari list SUDAH terurut naik."""
    if not sorted_values:
        return None
    rank = min(len(sorted_values), max(1, math.ceil(pct / 100.0 * len(sorted_values))))
    return float(sorted_values[rank - 1])


class PrometheusExporter:
    """Render metrik DB + proses ke text format & sajikan via HTTP asyncio ringan."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self._settings = settings
        self._db = db
        self._cfg = settings.observability.prometheus
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._stop_evt: asyncio.Event | None = None
        self._samples: dict[str, _Samples] = {}
        self._started = threading.Event()
        self._bound_port: int | None = None

    # ------------------------------------------------------------------ publik

    @property
    def port(self) -> int:
        """Port aktual yang didengar server (port ephemeral bila config port=0)."""
        return self._bound_port if self._bound_port is not None else self._cfg.port

    def collect(self) -> str:
        """Render SEMUA metrik ke Prometheus text format v0.0.4 (sinkron; DB read)."""
        self._samples = {}
        self._collect_process()
        self._collect_passthrough()
        self._collect_hourly()
        self._collect_llm()
        self._collect_queue()
        self._collect_mesh()
        self._collect_guardrails()
        self._collect_totals()
        return self._render()

    def render(self) -> str:
        """Alias collect() — kenyamanan test/kompatibilitas."""
        return self.collect()

    async def start(self) -> None:
        """Jalankan server HTTP di thread terpisah; idempoten; raise bila bind gagal."""
        if self._task is not None:
            return
        self._started.clear()
        self._server = self._loop = self._stop_evt = self._bound_port = None
        self._task = asyncio.create_task(asyncio.to_thread(self._run_server))
        while not self._started.is_set():
            if self._task.done():  # thread mati sebelum siap (mis. port terpakai)
                await self._task  # re-raise exception bind
            await asyncio.sleep(0.005)

    async def stop(self) -> None:
        """Hentikan server bersih & tunggu thread selesai; idempoten."""
        loop, stop_evt, server = self._loop, self._stop_evt, self._server
        if loop is not None and loop.is_running():
            if stop_evt is not None:
                loop.call_soon_threadsafe(stop_evt.set)
            elif server is not None:
                loop.call_soon_threadsafe(server.close)
        task, self._task = self._task, None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except TimeoutError:
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        self._server = self._loop = self._stop_evt = None

    # ------------------------------------------------------------------ server

    def _run_server(self) -> None:
        """Loop event asyncio milik thread server (dipanggil via to_thread)."""
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            loop.run_until_complete(self._serve(loop))
        finally:
            asyncio.set_event_loop(None)
            loop.close()

    async def _serve(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        server = await asyncio.start_server(self._handle_conn, self._cfg.host, self._cfg.port)
        self._server = server
        stop_evt = asyncio.Event()
        self._stop_evt = stop_evt
        sockets: Sequence[Any] = server.sockets or ()
        self._bound_port = sockets[0].getsockname()[1] if sockets else self._cfg.port
        self._started.set()
        logger.info("prometheus exporter: http://%s:%s%s", self._cfg.host,
                    self._bound_port, self._cfg.path)
        try:
            # Accept loop sudah jalan (start_server langsung melayani); coroutine
            # ini hanya menahan loop hidup sampai stop() men-set event.
            async with server:
                await stop_evt.wait()
        finally:
            self._server = self._loop = self._stop_evt = None

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Jawab satu permintaan HTTP GET; path sesuai config → 200, lainnya 404."""
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5.0)
            parts = raw.split(b"\r\n", 1)[0].decode("latin-1", "replace").split()
            path = parts[1].split("?", 1)[0] if len(parts) >= 2 else ""
            if path == self._cfg.path:
                payload = (await asyncio.to_thread(self.collect)).encode("utf-8")
                status, ctype = "200 OK", CONTENT_TYPE
            else:
                payload, status, ctype = b"not found", "404 Not Found", "text/plain"
            head = (
                f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
            ).encode("ascii")
            writer.write(head + payload)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
            pass  # klien putus/timeout — cukup tutup koneksi
        finally:
            writer.close()
            with contextlib.suppress(OSError, RuntimeError):
                await writer.wait_closed()

    def _sample(self, name: str, labels: dict[str, Any] | None, value: float | int) -> None:
        """Tambah satu sampel ke famili `name` (famili dibuat bila belum ada)."""
        self._samples.setdefault(name, []).append((dict(labels or {}), float(value)))

    def _render(self) -> str:
        """Render famili statis katalog + dinamis; terurut nama & label key."""
        fams: dict[str, _Samples] = {name: [] for name in _STATIC_FAMILIES}
        fams.update(self._samples)  # famili dinamis (passthrough) ikut serta
        lines: list[str] = []
        for name in sorted(fams):
            lines.append(f"# HELP {name} Metrik MAIS {name[5:]}.")
            lines.append(f"# TYPE {name} gauge")
            for labels, value in fams[name]:
                if labels:
                    pair = ",".join(
                        f'{k}="{_escape(str(v))}"' for k, v in sorted(labels.items())
                    )
                    lines.append(f"{name}{{{pair}}} {_fmt(value)}")
                else:
                    lines.append(f"{name} {_fmt(value)}")
        return "\n".join(lines) + "\n"

    def _collect_process(self) -> None:
        """Metrik live proses & sistem via psutil."""
        proc = psutil.Process()
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(self._settings.root))
        self._sample("mais_process_virtual_memory_percent", None, vm.percent)
        self._sample("mais_process_memory_available_mb", None, round(vm.available / (1 << 20), 1))
        self._sample("mais_process_disk_percent", None, disk.percent)
        self._sample("mais_process_cpu_percent", None, proc.cpu_percent(interval=None))
        self._sample("mais_process_threads", None, proc.num_threads())
        for getter in ("num_fds", "num_handles"):  # POSIX dulu, fallback Windows
            with contextlib.suppress(AttributeError, OSError):
                self._sample("mais_process_fds", None, getattr(proc, getter)())
                break

    def _collect_passthrough(self) -> None:
        """Gauge dinamis dari observability_metrics (nilai TERBARU per label)."""
        rows = self._db.query_all(
            "SELECT metric_name, metric_value, model_name, key_idx, agent_id, tags"
            " FROM observability_metrics ORDER BY timestamp DESC, id DESC LIMIT 2000"
        )
        seen: set[tuple[str, str, str, str, str]] = set()
        for row in rows:
            key = (str(row["metric_name"]), str(row["tags"] or ""), str(row["model_name"] or ""),
                   str(row["key_idx"]), str(row["agent_id"] or ""))
            if key in seen:
                continue  # baris lebih tua dari kombinasi label sama — lewati
            seen.add(key)
            labels: dict[str, Any] = {}
            if row["tags"]:
                with contextlib.suppress(ValueError, TypeError):
                    parsed = json.loads(row["tags"])
                    if isinstance(parsed, dict):
                        labels = {str(k): v for k, v in parsed.items()}
            for value, label in ((row["model_name"], "model"), (row["key_idx"], "key"),
                                 (row["agent_id"], "agent")):
                if value is not None and value != "":
                    labels.setdefault(label, value)
            self._sample(_sanitize_metric_name(str(row["metric_name"])), labels,
                         row["metric_value"])

    def _collect_hourly(self) -> None:
        """Agregat per jam dari metrics_hourly (24 baris terbaru, label hour)."""
        cols = (("mais_hourly_rpm", "rpm_avg"), ("mais_hourly_calls", "total_calls"),
                ("mais_hourly_calls_429", "calls_429"), ("mais_hourly_tokens_in", "tokens_in"),
                ("mais_hourly_tokens_out", "tokens_out"), ("mais_hourly_tasks_done", "tasks_done"),
                ("mais_hourly_tasks_dlq", "tasks_dlq"),
                ("mais_hourly_media_generated", "media_generated"))
        for row in self._db.query_all("SELECT * FROM metrics_hourly ORDER BY hour DESC LIMIT 24"):
            for metric, col in cols:
                self._sample(metric, {"hour": str(row["hour"])}, row[col] or 0)

    def _collect_llm(self) -> None:
        """Agregasi llm_calls: RPM/latency/error 1 jam per model + total per key."""
        rows = self._db.query_all(
            "SELECT model, http_status, latency_ms FROM llm_calls WHERE started_at >= ?",
            (_cutoff_iso(1.0),),
        )
        stats: dict[str, dict[str, Any]] = {}
        for row in rows:
            stat = stats.setdefault(str(row["model"]), {"calls": 0, "errors": 0, "lat": []})
            stat["calls"] += 1
            if (row["http_status"] or 0) >= 400:
                stat["errors"] += 1
            if row["latency_ms"] is not None:
                stat["lat"].append(int(row["latency_ms"]))
        for model, stat in sorted(stats.items()):
            calls, lat = int(stat["calls"]), sorted(stat["lat"])
            self._sample("mais_llm_calls_1h", {"model": model}, calls)
            self._sample("mais_llm_rpm_1h", {"model": model}, calls / 60.0)
            self._sample("mais_llm_error_rate_1h", {"model": model},
                         stat["errors"] * 100.0 / calls)
            for metric, pct in (("mais_llm_latency_p50_ms", 50), ("mais_llm_latency_p99_ms", 99)):
                value = _percentile(lat, pct)
                if value is not None:
                    self._sample(metric, {"model": model}, value)
        for row in self._db.query_all(
            "SELECT key_idx, COUNT(*) AS n FROM llm_calls GROUP BY key_idx"
        ):
            self._sample("mais_llm_calls_key_total", {"key": str(row["key_idx"])}, row["n"])

    def _collect_queue(self) -> None:
        """Kedalaman antrean per lane (baris aktif task_queue)."""
        for row in self._db.query_all(
            "SELECT lane, COUNT(*) AS n FROM task_queue GROUP BY lane ORDER BY lane ASC"
        ):
            self._sample("mais_queue_depth", {"lane": str(row["lane"])}, row["n"])

    def _collect_mesh(self) -> None:
        """Key pool, model health (breaker), dan level ladder Sentinel."""
        for row in self._db.query_all(
            "SELECT key_idx, status, capacity_rpm, consecutive_429 FROM key_pool_state"
        ):
            key = str(row["key_idx"])
            self._sample("mais_key_status_code", {"key": key},
                         _KEY_STATE_CODE.get(row["status"], -1))
            self._sample("mais_key_capacity_rpm", {"key": key}, row["capacity_rpm"] or 0)
            self._sample("mais_key_consecutive_429", {"key": key},
                         row["consecutive_429"] or 0)
        for row in self._db.query_all(
            "SELECT model, breaker, err_rate_15m, p95_latency FROM model_health"
        ):
            model = str(row["model"])
            self._sample("mais_model_breaker_state", {"model": model},
                         _BREAKER_CODE.get(row["breaker"], -1))
            self._sample("mais_model_breaker_open", {"model": model},
                         1.0 if row["breaker"] == "open" else 0.0)
            self._sample("mais_model_error_rate_15m", {"model": model},
                         row["err_rate_15m"] or 0)
            if row["p95_latency"] is not None:
                self._sample("mais_model_latency_p95_ms", {"model": model}, row["p95_latency"])
        # Level ladder terakhir dari cekpoin heartbeat Sentinel.
        ckpt = self._db.query_one(
            "SELECT state_json FROM checkpoints WHERE kind='heartbeat'"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        level_idx, paused = 0, 0
        if ckpt:
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                state = json.loads(ckpt["state_json"])
                level_idx = self._ladder_index(str(state.get("level", _L0)))
                paused = 1 if state.get("paused") else 0
        self._sample("mais_ladder_level", None, level_idx)
        self._sample("mais_ladder_paused", None, paused)

    def _ladder_index(self, level: str) -> int:
        """"L0" → 0; nama anak tangga → posisi+1; tak dikenal → 0."""
        if level in ("", _L0):
            return 0
        ladder = [str(rung) for rung in self._settings.endurance.degrade_ladder]
        with contextlib.suppress(ValueError):
            return ladder.index(level) + 1
        return 0

    def _collect_guardrails(self) -> None:
        """Jumlah guardrail_events per type dalam 24 jam terakhir."""
        for row in self._db.query_all(
            "SELECT guardrail_type, COUNT(*) AS n FROM guardrail_events"
            " WHERE timestamp >= ? GROUP BY guardrail_type",
            (_cutoff_iso(24.0),),
        ):
            self._sample("mais_guardrail_events_24h", {"type": str(row["guardrail_type"])},
                         row["n"])

    def _collect_totals(self) -> None:
        """Total cache hit & misi selesai (panel stat Grafana)."""
        cache = self._db.query_one(
            "SELECT COALESCE(SUM(hits), 0) AS hits, COUNT(*) AS entries FROM semantic_cache"
        )
        if cache:
            self._sample("mais_cache_hits_total", None, cache["hits"])
            self._sample("mais_cache_entries", None, cache["entries"])
        missions = self._db.query_one(
            "SELECT COUNT(*) AS n FROM missions WHERE status='completed'"
        )
        if missions:
            self._sample("mais_missions_completed", None, missions["n"])
