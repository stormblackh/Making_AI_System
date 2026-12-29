"""api_data — kumpulan data read-only Control Center dari state DB (w7).

Seluruh fungsi MURNI (sinkron, tanpa jaringan, tanpa menulis DB) — dipanggil
server ``ui/control_center.py`` via ``asyncio.to_thread``. DB belum siap /
tabel kosong -> bentuk kosong yang aman (UI tetap tampil, bukan crash).
Prinsip: UI HANYA MEMBACA state; misi baru tetap lewat subprocess CLI
``core.main_entry plan/run`` (guardrail + backpressure jalur produksi).

Konvensi konten: id/severity/kind apa adanya dari DB; kolom JSON di-decode;
payload event di-parse bila JSON valid (dict) agar frontend tak perlu parse.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from core.config_loader import Settings
from core.paths import PathViolation, resolve_read
from core.state.db import Database

# Ambang jendela agregasi (ikut pola prometheus_client).
LLM_WINDOW_H = 1.0
METRICS_ROWS = 24

# Ekstensi -> content-type penyajian artifact (tanpa mimetypes biar deterministik).
ARTIFACT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".glb": "model/gltf-binary",
    ".json": "application/json",
    ".md": "text/markdown; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


def _percentile(sorted_values: list[int], pct: float) -> int | None:
    """Persentil nearest-rank dari list SUDAH terurut naik (pola prometheus)."""
    if not sorted_values:
        return None
    import math

    rank = min(len(sorted_values), max(1, math.ceil(pct / 100.0 * len(sorted_values))))
    return sorted_values[rank - 1]


def _cutoff_iso(hours: float) -> str:
    """Timestamp ISO batas bawah jendela N jam terakhir (gaya core.ids.now_iso)."""
    from datetime import UTC, datetime, timedelta

    dt = datetime.now(UTC) - timedelta(hours=hours)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_payload(raw: Any) -> Any:
    """Decode payload event JSON bila valid; selain itu nilai apa adanya."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def _db_bytes(settings: Settings, rel: str) -> int:
    """Ukuran file DB (+WAL/SHM) dalam byte; 0 bila belum ada."""
    total = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            total += os.stat(settings.path(rel + suffix)).st_size
        except OSError:
            continue
    return total


# ------------------------------------------------------------------ status


def status_snapshot(settings: Settings, db: Database) -> dict[str, Any]:
    """Sekali pandang seluruh swarm: misi, node, antrean, mesh, ladder, metrik."""
    by_status = {
        r["status"]: int(r["n"])
        for r in db.query_all("SELECT status, COUNT(*) AS n FROM missions GROUP BY status")
    }
    node_states = {
        r["state"]: int(r["n"])
        for r in db.query_all("SELECT state, COUNT(*) AS n FROM dag_nodes GROUP BY state")
    }
    queue = {
        r["lane"]: int(r["n"])
        for r in db.query_all("SELECT lane, COUNT(*) AS n FROM task_queue GROUP BY lane")
    }
    keys = db.query_all(
        "SELECT key_idx, status, capacity_rpm, last_used_at, last_429_at,"
        " consecutive_429 FROM key_pool_state ORDER BY key_idx ASC"
    )
    health = db.query_all(
        "SELECT model, breaker, err_rate_15m, p95_latency, present_in_manifest"
        " FROM model_health ORDER BY model ASC"
    )
    cutoff = _cutoff_iso(LLM_WINDOW_H)
    llm_rows = db.query_all(
        "SELECT COUNT(*) AS n, SUM(CASE WHEN http_status >= 400 THEN 1 ELSE 0 END) AS err"
        " FROM llm_calls WHERE started_at >= ?",
        (cutoff,),
    )
    tok = db.query_one(
        "SELECT SUM(prompt_tokens) AS tin, SUM(output_tokens) AS tout"
        " FROM llm_calls WHERE started_at >= ?",
        (cutoff,),
    )
    metrics = db.query_all(
        "SELECT hour, rpm_avg, total_calls, calls_429, tokens_in, tokens_out,"
        " tasks_done, tasks_dlq, media_generated FROM metrics_hourly"
        f" ORDER BY hour DESC LIMIT {METRICS_ROWS}"
    )
    ckpt = db.query_one(
        "SELECT state_json FROM checkpoints WHERE kind='heartbeat'"
        " ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    ladder: dict[str, Any] = {"level": "L0", "paused": False}
    if ckpt:
        with_context = _parse_payload(ckpt["state_json"])
        if isinstance(with_context, dict):
            ladder = {
                "level": str(with_context.get("level", "L0")),
                "paused": bool(with_context.get("paused", False)),
            }
    inflight = sum(by_status.get(s, 0) for s in ("planning", "running", "paused"))
    total = sum(by_status.values())
    llm_row = llm_rows[0] if llm_rows else {}
    return {
        "ok": True,
        "now": _cutoff_iso(0.0),
        "missions": {
            "total": total,
            "inflight": inflight,
            "by_status": by_status,
        },
        "nodes": node_states,
        "queue": queue,
        "keys": [dict(k) for k in keys],
        "models_health": [dict(h) for h in health],
        "ladder": ladder,
        "llm_1h": {"calls": int(llm_row.get("n") or 0), "errors": int(llm_row.get("err") or 0)},
        "tokens_1h": {
            "in": int((tok or {}).get("tin") or 0),
            "out": int((tok or {}).get("tout") or 0),
        },
        "metrics": [dict(m) for m in reversed(metrics)],
        "db_bytes": {
            "state": _db_bytes(settings, settings.paths.state_db),
            "memory": _db_bytes(settings, settings.paths.memory_db),
        },
    }


# ------------------------------------------------------------------ misi


def missions_list(settings: Settings, db: Database, limit: int = 100) -> list[dict[str, Any]]:
    """Daftar misi terbaru + hitungan node per state + preview goal."""
    rows = db.query_all(
        "SELECT id, status, complexity, created_at, ended_at, budget_tokens,"
        f" spent_tokens, session_id, substr(raw_input, 1, 140) AS goal"
        f" FROM missions ORDER BY created_at DESC, id DESC LIMIT {max(1, limit)}"
    )
    counts = db.query_all(
        "SELECT mission_id, state, COUNT(*) AS n FROM dag_nodes GROUP BY mission_id, state"
    )
    per_mission: dict[str, dict[str, int]] = {}
    for row in counts:
        per_mission.setdefault(str(row["mission_id"]), {})[str(row["state"])] = int(row["n"])
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["node_counts"] = per_mission.get(str(row["id"]), {})
        item["node_total"] = sum(item["node_counts"].values())
        out.append(item)
    return out


def mission_detail(
    settings: Settings, db: Database, mission_id: str, *, max_llm_calls: int = 500
) -> dict[str, Any] | None:
    """Detail satu misi: misi + node + edge + event terkait + llm_calls + artifact.

    Event "terkait" = event terbaru yang payload-nya menyebut mission_id
    (heuristik — event node_transition hanya memuat node_id) — frontend tetap
    dapat kronologi penuh dari tab Event global.
    """
    row = db.query_one("SELECT * FROM missions WHERE id=?", (mission_id,))
    if row is None:
        return None
    mission = dict(row)
    for field in ("mission_spec", "assumptions", "alternates"):
        raw = mission.get(field)
        if raw is not None:
            mission[field] = _parse_payload(raw)
    nodes = db.query_all(
        "SELECT * FROM dag_nodes WHERE mission_id=? ORDER BY created_at ASC, id ASC",
        (mission_id,),
    )
    for node in nodes:
        for field in ("acceptance_criteria", "est_cost", "skill_refs"):
            raw = node.get(field)
            if raw is not None:
                node[field] = _parse_payload(raw)
    edges = db.query_all(
        "SELECT src_node, dst_node, edge_type FROM dag_edges WHERE mission_id=?"
        " ORDER BY created_at ASC",
        (mission_id,),
    )
    calls = db.query_all(
        "SELECT model, family, key_idx, prompt_tokens, output_tokens, http_status,"
        f" latency_ms, started_at FROM llm_calls WHERE mission_id=?"
        f" ORDER BY started_at DESC LIMIT {max(1, max_llm_calls)}",
        (mission_id,),
    )
    arts = db.query_all(
        "SELECT id, kind, path, sha256, bytes_size, validation, created_at"
        " FROM artifacts WHERE mission_id=? ORDER BY created_at DESC",
        (mission_id,),
    )
    related: list[dict[str, Any]] = []
    for event in db.query_all(
        "SELECT id, ts, kind, severity, payload FROM events"
        " ORDER BY ts DESC, id DESC LIMIT 400"
    ):
        payload = _parse_payload(event.get("payload"))
        if isinstance(payload, dict) and payload.get("mission_id") == mission_id:
            item = dict(event)
            item["payload"] = payload
            related.append(item)
    return {
        "mission": mission,
        "nodes": [dict(n) for n in nodes],
        "edges": [dict(e) for e in edges],
        "llm_calls": [dict(c) for c in calls],
        "artifacts": [dict(a) for a in arts],
        "events_related": related[:50],
    }


# ------------------------------------------------------------------ event


def events_list(
    db: Database,
    *,
    limit: int = 100,
    kind: str | None = None,
    severity: str | None = None,
    after_id: str = "",
) -> list[dict[str, Any]]:
    """Event terbaru (payload ter-decode); after_id → hanya id > after_id (SSE)."""
    params: list[Any] = []
    where: list[str] = []
    if kind:
        where.append("kind=?")
        params.append(kind)
    if severity:
        where.append("severity=?")
        params.append(severity)
    if after_id:
        where.append("id>?")
        params.append(after_id)
    sql = "SELECT id, ts, kind, severity, payload FROM events"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(max(1, limit))
    rows = db.query_all(sql, params)
    return [_decode_event(r) for r in rows]


def events_after(db: Database, after_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """Event BARU sejak after_id, terurut ASC (urutan tiba untuk stream SSE)."""
    rows = db.query_all(
        "SELECT id, ts, kind, severity, payload FROM events WHERE id>?"
        " ORDER BY id ASC LIMIT ?",
        (after_id, max(1, limit)),
    )
    return [_decode_event(r) for r in rows]


def _decode_event(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["payload"] = _parse_payload(out.get("payload"))
    return out


# ------------------------------------------------------------------ mesh


def models_mesh(db: Database) -> dict[str, Any]:
    """Agregasi llm_calls per model + key pool + breaker + jumlah key aktif."""
    rows = db.query_all(
        "SELECT model, http_status, latency_ms, prompt_tokens, output_tokens,"
        " started_at FROM llm_calls ORDER BY started_at DESC LIMIT 4000"
    )
    stats: dict[str, dict[str, Any]] = {}
    for row in rows:
        model = str(row["model"])
        stat = stats.setdefault(
            model, {"calls": 0, "errors": 0, "lat": [], "tokens_in": 0, "tokens_out": 0,
                    "last_at": row["started_at"]}
        )
        stat["calls"] += 1
        if (row["http_status"] or 0) >= 400:
            stat["errors"] += 1
        if row["latency_ms"] is not None:
            stat["lat"].append(int(row["latency_ms"]))
        stat["tokens_in"] += int(row["prompt_tokens"] or 0)
        stat["tokens_out"] += int(row["output_tokens"] or 0)
    models: list[dict[str, Any]] = []
    for model, stat in sorted(stats.items()):
        lat = sorted(stat["lat"])
        models.append(
            {
                "model": model,
                "calls": stat["calls"],
                "errors": stat["errors"],
                "latency_p50_ms": _percentile(lat, 50),
                "latency_p99_ms": _percentile(lat, 99),
                "tokens_in": stat["tokens_in"],
                "tokens_out": stat["tokens_out"],
                "last_at": stat["last_at"],
            }
        )
    keys = db.query_all(
        "SELECT key_idx, status, capacity_rpm, last_used_at, last_429_at,"
        " consecutive_429 FROM key_pool_state ORDER BY key_idx ASC"
    )
    health = db.query_all(
        "SELECT model, breaker, err_rate_15m, p95_latency, present_in_manifest"
        " FROM model_health ORDER BY model ASC"
    )
    return {
        "models": models,
        "keys": [dict(k) for k in keys],
        "health": [dict(h) for h in health],
    }


# ------------------------------------------------------------------ artifact


def artifacts_list(db: Database, limit: int = 200) -> list[dict[str, Any]]:
    """Daftar artifact terbaru (path relatif jail + ukuran; file via endpoint)."""
    rows = db.query_all(
        "SELECT id, mission_id, kind, path, sha256, bytes_size, validation, created_at"
        f" FROM artifacts ORDER BY created_at DESC, id DESC LIMIT {max(1, limit)}"
    )
    out = []
    for row in rows:
        item = dict(row)
        item["validation"] = _parse_payload(item.get("validation"))
        item["url"] = f"/api/artifact/{item['id']}/file"
        out.append(item)
    return out


def artifact_file(settings: Settings, db: Database, artifact_id: str) -> tuple[Path, str] | None:
    """Resolve artifact ke (path absolut, content-type) — PathJail penuh.

    None bila baris tidak ada / file hilang; PathViolation diteruskan ke caller
    (path di luar jail = data korup → ditolak keras, bukan disajikan).
    """
    row = db.query_one("SELECT path FROM artifacts WHERE id=?", (artifact_id,))
    if row is None:
        return None
    path_str = str(row["path"])
    if path_str.startswith("/") or ".." in path_str.split("/"):
        raise PathViolation(path_str, "path artifact absolut/traversal")
    path = resolve_read(path_str)
    if not path.is_file():
        return None
    suffix = path.suffix.lower()
    ctype = ARTIFACT_TYPES.get(suffix, "application/octet-stream")
    return path, ctype


# ------------------------------------------------------------------ config


def config_summary(settings: Settings) -> dict[str, Any]:
    """Ringkasan SSOT untuk tab Sistem — TANPA SEKALI PUN nilai API key."""
    obs = settings.observability
    return {
        "meta": {"name": settings.meta.name, "version": settings.meta.version,
                 "timezone": settings.meta.timezone},
        "chains": {
            "orchestrator": list(settings.models.orchestrator),
            "worker": list(settings.models.worker),
            "coder": list(settings.models.coder),
            "critic_code": list(settings.models.critic_code),
            "vision": list(settings.models.vision),
            "router": list(settings.models.router),
            "summarizer": list(settings.models.summarizer),
            "embed": list(settings.models.embed),
        },
        "ensembles": {
            "enabled": settings.ensembles.enabled,
            "got_cross_model": settings.ensembles.got_cross_model,
            "vote_judges": settings.ensembles.vote_judges,
            "moa_enabled": settings.ensembles.moa_enabled,
            "complexity_gate": settings.ensembles.complexity_gate,
            "policy": {
                k: {"n_samples": v.n_samples, "debate": v.debate, "moa": v.moa}
                for k, v in settings.ensembles.policy.items()
            },
        },
        "guardrails": {
            "enabled": settings.guardrails.enabled,
            "prompt_injection": settings.guardrails.prompt_injection.enabled,
            "content_safety": settings.guardrails.content_safety.enabled,
            "output_guard": settings.guardrails.output_guard.enabled,
            "nemoguard": settings.guardrails.nemoguard.enabled,
        },
        "queues_lanes": dict(settings.queues.lanes),
        "observability": {
            "prometheus": (
                {"enabled": True, "url": f"http://{obs.prometheus.host}:{obs.prometheus.port}"
                       f"{obs.prometheus.path}"}
                if obs.prometheus.enabled
                else {"enabled": False}
            ),
            "grafana": (
                {"enabled": True, "url": "http://localhost:3000",
                 "user": "admin", "pass_env_hint": "admin/mais (deploy/)"}
                if obs.prometheus.enabled
                else {"enabled": False}
            ),
            "jaeger": (
                {"enabled": True, "url": "http://localhost:16686"}
                if obs.otel.enabled
                else {"enabled": False}
            ),
        },
        "ui": {"host": settings.ui.host, "port": settings.ui.port},
    }


__all__ = [
    "ARTIFACT_TYPES",
    "artifacts_list",
    "artifact_file",
    "config_summary",
    "events_after",
    "events_list",
    "mission_detail",
    "missions_list",
    "models_mesh",
    "status_snapshot",
]
