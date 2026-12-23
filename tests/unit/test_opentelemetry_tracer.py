"""Test unit core/observability/opentelemetry_tracer (Fase 8, W5-B).

Semua offline: span ditanam via TraceRecorder ke DB fixture; endpoint OTLP
disimulasikan dengan httpx.MockTransport — tidak ada panggilan jaringan.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path

import httpx

from core.config_loader import Settings
from core.observability.opentelemetry_tracer import OtlpExporter
from core.observability.trace_recorder import TraceRecorder
from core.state.db import Database

HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX16 = re.compile(r"^[0-9a-f]{16}$")


def _seed_trace(db: Database) -> tuple[str, str, str]:
    """Tanam trace: root → child (ok) + span error; return (root, child, error).

    Satu span "running" juga ditanam — TIDAK boleh ikut diekspor.
    """
    rec = TraceRecorder(db)
    root = rec.start_span("mission.run", "orchestrator", attributes={"k": "v"})
    trace_id = db.query_one(
        "SELECT trace_id FROM distributed_traces WHERE span_id=?", (root,)
    )["trace_id"]
    child = rec.start_span(
        "node.exec", "worker", trace_id=trace_id, parent_span_id=root
    )
    rec.end_span(child)
    rec.end_span(root)
    err = rec.start_span("boom.op", "critic", trace_id=trace_id)
    rec.end_span(err, status="error", error_message="kaboom")
    rec.start_span("still.running", "worker")  # running + end_time NULL → bukan pending
    return root, child, err


def _spans_of(payload: dict) -> list[dict]:
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


# ------------------------------------------------------------------ fetch/build


def test_fetch_pending_and_build_payload(settings: Settings, db: Database) -> None:
    root, child, err = _seed_trace(db)
    exporter = OtlpExporter(settings, db)
    pending = exporter.fetch_pending()
    # urutan naik (start_time, id): mission.run → node.exec → boom.op.
    assert [row["span_name"] for row in pending] == ["mission.run", "node.exec", "boom.op"]
    assert {row["id"] for row in pending} == {root, child, err}

    payload = exporter.build_payload(pending)
    assert set(payload) == {"resourceSpans"}
    resource = payload["resourceSpans"][0]["resource"]["attributes"]
    assert {"key": "service.name", "value": {"stringValue": "mais"}} in resource
    assert {"key": "service.version", "value": {"stringValue": "1"}} in resource
    assert payload["resourceSpans"][0]["scopeSpans"][0]["scope"]["name"] == "mais"

    spans = {s["name"]: s for s in _spans_of(payload)}
    trace_id = db.query_one(
        "SELECT trace_id FROM distributed_traces WHERE span_id=?", (root,)
    )["trace_id"]
    assert spans["mission.run"]["traceId"] == hashlib.sha256(
        trace_id.encode()
    ).hexdigest()[:32]
    for span in spans.values():
        assert HEX32.match(span["traceId"])
        assert HEX16.match(span["spanId"])
        assert span["kind"] == 1
        assert span["startTimeUnixNano"] <= span["endTimeUnixNano"]
    # parent-child: spanId root == parentSpanId child; root tanpa parent.
    assert spans["node.exec"]["parentSpanId"] == spans["mission.run"]["spanId"]
    assert "parentSpanId" not in spans["mission.run"]
    # status map: ok → 1, error → 2; error_message jadi atribut.
    assert spans["mission.run"]["status"]["code"] == 1
    assert spans["boom.op"]["status"]["code"] == 2
    attrs = {a["key"]: a["value"]["stringValue"] for a in spans["boom.op"]["attributes"]}
    assert attrs["error.message"] == "kaboom"
    assert attrs["mais.service_name"] == "critic"
    # atribut awal start_span tetap terbawa.
    root_attrs = {a["key"]: a["value"]["stringValue"] for a in spans["mission.run"]["attributes"]}
    assert root_attrs["k"] == "v"


# ------------------------------------------------------------------ export HTTP


async def test_export_happy_path_advances_cursor(
    settings: Settings, db: Database, tmp_root: Path
) -> None:
    root, child, err = _seed_trace(db)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "success"})

    exporter = OtlpExporter(settings, db, transport=httpx.MockTransport(handler))
    assert exporter.cursor_path == tmp_root / "state" / "otel_cursor.json"
    assert await exporter.export() == 3
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.headers["content-type"].startswith("application/json")
    payload = json.loads(request.content)
    assert len(_spans_of(payload)) == 3
    # cursor maju ke span TERAKHIR batch (boom.op) — file state JSON tertulis.
    cursor = json.loads(exporter.cursor_path.read_text(encoding="utf-8"))
    assert cursor["last_id"] == err
    assert cursor["exported_count"] == 3
    # export kedua: tidak ada pending → tanpa POST baru.
    assert await exporter.export() == 0
    assert len(seen) == 1


async def test_export_server_error_keeps_pending(
    settings: Settings, db: Database, tmp_root: Path
) -> None:
    root, _, err = _seed_trace(db)
    calls = {"n": 0}

    def failing(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(500)

    exporter = OtlpExporter(settings, db, transport=httpx.MockTransport(failing))
    assert await exporter.export() == 0
    assert calls["n"] == 1
    assert not exporter.cursor_path.exists()  # cursor TIDAK maju

    # handler pulih → span yang sama masih diekspor (idempoten via cursor).
    ok = OtlpExporter(
        settings, db, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    assert await ok.export() == 3
    cursor = json.loads(exporter.cursor_path.read_text(encoding="utf-8"))
    assert cursor["last_id"] == err


async def test_export_respects_batch_limit(settings: Settings, db: Database) -> None:
    settings.observability.otel.batch_max_spans = 2
    rec = TraceRecorder(db)
    for i in range(5):
        sid = rec.start_span(f"op.{i}", "worker")
        rec.end_span(sid)
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        batches.append([s["name"] for s in _spans_of(json.loads(request.content))])
        return httpx.Response(200)

    exporter = OtlpExporter(settings, db, transport=httpx.MockTransport(handler))
    assert await exporter.export() == 2  # op.0, op.1
    assert await exporter.export() == 2  # op.2, op.3
    assert await exporter.export() == 1  # op.4
    assert await exporter.export() == 0  # habis
    assert batches == [["op.0", "op.1"], ["op.2", "op.3"], ["op.4"]]


async def test_run_single_pass_when_stop_set(settings: Settings, db: Database) -> None:
    """run(stop sudah diset) → tepat satu siklus export lalu kembali."""
    rec = TraceRecorder(db)
    sid = rec.start_span("once", "worker")
    rec.end_span(sid)
    stop = asyncio.Event()
    stop.set()
    exporter = OtlpExporter(
        settings, db, transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )
    assert await exporter.run(stop=stop) == 1
    assert await exporter.run(stop=stop) == 0  # cursor sudah di akhir
