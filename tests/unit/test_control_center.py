"""Test unit ui/control_center + ui/api_data + ui/app_window + installer (w7).

Semua offline: data ditanam langsung ke DB fixture; rute diuji TANPA socket
lewat ``ControlCenter.route`` (loop test), lalu satu smoke test end-to-end
dengan server nyata di port ephemeral (127.0.0.1) + httpx — tidak ada
panggilan API eksternal. Misi baru memakai spawner PALSU (subprocess nyata
tidak pernah dijalankan di suite).
"""

from __future__ import annotations

import asyncio
import json
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.ids import now_iso
from core.paths import PathViolation
from core.state.db import Database
from core.state.events_repo import EventsRepo
from scripts import install_desktop_app as ida
from ui import api_data
from ui.app_window import app_window_command, find_app_browser
from ui.control_center import ControlCenter, plan_command, run_command

# ---------------------------------------------------------------- fixtures


@pytest.fixture()
def cc(settings: Settings, db: Database, events: EventsRepo) -> ControlCenter:
    """Server dengan spawner misi PALSU (catat goal; tanpa subprocess)."""
    caught: list[str] = []

    async def spawn(goal: str) -> None:
        caught.append(goal)

    server = ControlCenter(settings, db, events, spawn_mission=spawn)
    server._test_caught = caught  # type: ignore[attr-defined]
    return server


async def _route(
    cc: ControlCenter, method: str, path: str, body: bytes = b"", query: Any = None
) -> tuple[str, str, bytes]:
    """Panggil route() server langsung (tanpa socket) — inti semua test API."""
    return await cc.route(method, path, query or {}, body)


# ---------------------------------------------------------------- seed DB


def _seed_mission(
    db: Database,
    *,
    mission_id: str = "mission_uji",
    status: str = "running",
    complexity: str | None = "hard",
) -> None:
    """Tanam 1 misi + 3 node (pending/running/passed) + edge + queue."""
    now = now_iso()
    db.execute(
        "INSERT INTO missions(id, raw_input, mission_spec, status, complexity,"
        " budget_tokens, spent_tokens, created_at, session_id)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (mission_id, "buat uji", "{}", status, complexity, 1000, 120, now, "sess_uji"),
    )
    states = ("passed", "running", "pending")
    for i, state in enumerate(states):
        db.execute(
            "INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,"
            " state, attempt, est_cost, version, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (f"node_{i}", mission_id, "code", f"judul {i}", "[]", state, i, "{}", i + 1, now, now),
        )
    db.execute(
        "INSERT INTO dag_edges(id, mission_id, src_node, dst_node, edge_type, created_at)"
        " VALUES(?,?,?,?,?,?)",
        ("edge_0", mission_id, "node_0", "node_1", "dependency", now),
    )
    db.execute(
        "INSERT INTO task_queue(id, node_id, lane, priority, ready_at, enqueued_at, runner)"
        " VALUES(?,?,?,?,?,?,?)",
        ("task_0", "node_2", "worker_chat", 5.0, now, now, "network"),
    )


def _seed_call(db: Database, *, model: str, status: int, latency_ms: int) -> None:
    db.execute(
        "INSERT INTO llm_calls(id, task_id, mission_id, key_idx, model, family,"
        " prompt_tokens, output_tokens, http_status, latency_ms, attempt, started_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"call_{model}_{status}_{latency_ms}", None, "mission_uji", 1, model, "chat",
         10, 5, status, latency_ms, 0, now_iso()),
    )


def _seed_artifact(db: Database, art_id: str, rel_path: str, kind: str = "png") -> None:
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " created_at) VALUES(?,?,?,?,?,?,?,?)",
        (art_id, None, "mission_uji", kind, rel_path, "0" * 64, 1024, now_iso()),
    )


# ---------------------------------------------------------------- config

def test_config_ui_default_dari_yaml(settings: Settings) -> None:
    """Seksi ui SSOT: loopback, port 8787, batas anti-abuse terisi."""
    assert settings.ui.host == "127.0.0.1"
    assert settings.ui.port == 8787
    assert settings.ui.enabled is True
    assert settings.ui.goal_max_chars == 2000
    assert settings.ui.events_poll_s == 1.0
    assert settings.ui.upload_max_file_bytes == 52_428_800
    assert settings.ui.upload_max_files == 10


# ---------------------------------------------------------------- status


async def test_status_db_kosong(cc: ControlCenter) -> None:
    """DB kosong -> bentuk kosong (UI hidup, bukan 500)."""
    status, _, payload = await _route(cc, "GET", "/api/status")
    data = json.loads(payload)
    assert status == "200 OK"
    assert data["ok"] is True
    assert data["missions"]["total"] == 0
    assert data["nodes"] == {}
    assert data["llm_1h"]["calls"] == 0


async def test_status_seeded_lengkap(cc: ControlCenter, db: Database) -> None:
    """Seed misi/node/queue/key/model_health/metrics -> agregat benar."""
    _seed_mission(db)
    db.execute(
        "INSERT INTO metrics_hourly(hour, rpm_avg, total_calls, calls_429, tokens_in,"
        " tokens_out) VALUES('2026-12-29T10:00:00', 12.5, 40, 2, 900, 700)"
    )
    _seed_call(db, model="m/a", status=200, latency_ms=100)
    _seed_call(db, model="m/a", status=500, latency_ms=300)
    db.execute(
        "INSERT INTO key_pool_state(key_idx, status, capacity_rpm, consecutive_429)"
        " VALUES(1, 'active', 38, 0)"
    )
    db.execute(
        "INSERT INTO model_health(model, breaker, err_rate_15m, p95_latency)"
        " VALUES('m/a', 'open', 0.5, 900)"
    )
    _, _, payload = await _route(cc, "GET", "/api/status")
    data = json.loads(payload)
    assert data["missions"] == {"total": 1, "inflight": 1, "by_status": {"running": 1}}
    assert data["nodes"] == {"pending": 1, "passed": 1, "running": 1}
    assert data["queue"] == {"worker_chat": 1}
    assert data["keys"][0]["status"] == "active"
    assert data["models_health"][0]["breaker"] == "open"
    assert data["llm_1h"] == {"calls": 2, "errors": 1}
    assert data["metrics"][0]["total_calls"] == 40
    assert data["db_bytes"]["state"] >= 0  # file DB tmp selalu ada


# ---------------------------------------------------------------- misi


async def test_missions_list_node_counts_dan_kompleksitas(
    cc: ControlCenter, db: Database
) -> None:
    _seed_mission(db)
    _, _, payload = await _route(cc, "GET", "/api/missions")
    rows = json.loads(payload)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "mission_uji"
    assert row["complexity"] == "hard"
    assert row["node_counts"] == {"pending": 1, "passed": 1, "running": 1}
    assert row["node_total"] == 3
    assert row["goal"] == "buat uji"


async def test_mission_detail_dan_404(cc: ControlCenter, db: Database) -> None:
    _seed_mission(db)
    _seed_call(db, model="m/a", status=200, latency_ms=90)
    _seed_artifact(db, "art_x", "workspace/assets/images/tak-ada.png")
    status, _, payload = await _route(cc, "GET", "/api/mission/mission_uji")
    assert status == "200 OK"
    data = json.loads(payload)
    assert data["mission"]["id"] == "mission_uji"
    assert len(data["nodes"]) == 3
    assert data["edges"] == [{"src_node": "node_0", "dst_node": "node_1",
                              "edge_type": "dependency"}]
    assert data["llm_calls"][0]["model"] == "m/a"
    assert data["artifacts"][0]["id"] == "art_x"
    assert data["artifacts"][0]["url"] == "/api/artifact/art_x/file"

    status, _, _ = await _route(cc, "GET", "/api/mission/tidak-ada")
    assert status == "404 Not Found"


async def test_mission_detail_kompleksitas_null(cc: ControlCenter, db: Database) -> None:
    """Misi pra-w6.1 (complexity NULL) tetap tampil utuh."""
    _seed_mission(db, complexity=None)
    _, _, payload = await _route(cc, "GET", "/api/mission/mission_uji")
    assert json.loads(payload)["mission"]["complexity"] is None


# ---------------------------------------------------------------- event


async def test_event_list_filter_dan_sse_poller(
    cc: ControlCenter, db: Database, events: EventsRepo
) -> None:
    """Filter kind/severity + events_after (urutan ASC untuk SSE)."""
    events.log("rate_storm", "warn", {"n": 1})
    events.log("node_transition", "info", {"node_id": "node_0"})
    events.log("rate_storm", "info", {"n": 2})

    _, _, payload = await _route(cc, "GET", "/api/events", query={"kind": ["rate_storm"]})
    rows = json.loads(payload)
    assert [r["kind"] for r in rows] == ["rate_storm", "rate_storm"]

    _, _, payload = await _route(
        cc, "GET", "/api/events", query={"kind": ["rate_storm"], "severity": ["warn"]}
    )
    assert len(json.loads(payload)) == 1

    # events_after: setelah event TERAMA (indeks terakhir, urut DESC) ->
    # 2 sisa, terurut id ASC untuk stream SSE.
    all_rows = api_data.events_list(db, limit=10)
    after = api_data.events_after(db, all_rows[-1]["id"], 10)
    assert [r["kind"] for r in after] == ["node_transition", "rate_storm"]
    assert after[0]["payload"] == {"node_id": "node_0"}  # payload ter-decode


# ---------------------------------------------------------------- models


async def test_models_agregat_p50_p99_error(cc: ControlCenter, db: Database) -> None:
    _seed_call(db, model="m/a", status=200, latency_ms=100)
    _seed_call(db, model="m/a", status=200, latency_ms=300)
    _seed_call(db, model="m/a", status=500, latency_ms=900)
    _seed_call(db, model="m/b", status=200, latency_ms=50)
    _, _, payload = await _route(cc, "GET", "/api/models")
    data = json.loads(payload)
    by_model = {row["model"]: row for row in data["models"]}
    a = by_model["m/a"]
    assert a["calls"] == 3 and a["errors"] == 1
    assert a["latency_p50_ms"] == 300
    assert a["latency_p99_ms"] == 900
    assert a["tokens_in"] == 30 and a["tokens_out"] == 15
    assert by_model["m/b"]["latency_p99_ms"] == 50


# ---------------------------------------------------------------- artifact


async def test_artifact_file_disajikan_dengan_content_type(
    cc: ControlCenter, db: Database, tmp_root: Path
) -> None:
    png = tmp_root / "workspace" / "assets" / "images" / "uji.png"
    png.write_bytes(b"\x89PNG-dummy-bytes")
    _seed_artifact(db, "art_1", "workspace/assets/images/uji.png")

    _, _, payload = await _route(cc, "GET", "/api/artifacts")
    rows = json.loads(payload)
    assert rows[0]["url"] == "/api/artifact/art_1/file"

    status, ctype, payload = await _route(cc, "GET", "/api/artifact/art_1/file")
    assert status == "200 OK"
    assert ctype == "image/png"
    assert payload == b"\x89PNG-dummy-bytes"


async def test_artifact_path_luar_jail_ditolak_keras(
    cc: ControlCenter, db: Database
) -> None:
    """Path absolut/traversal/secret -> PathViolation -> 404 (tidak disajikan)."""
    _seed_artifact(db, "art_bad_secret", "config/keys.env")
    _seed_artifact(db, "art_bad_trav", "workspace/../../etc/passwd")
    with pytest.raises(PathViolation):
        api_data.artifact_file(cc._settings, db, "art_bad_secret")
    with pytest.raises(PathViolation):
        api_data.artifact_file(cc._settings, db, "art_bad_trav")
    status, _, _ = await _route(cc, "GET", "/api/artifact/art_bad_secret/file")
    assert status == "404 Not Found"
    status, _, _ = await _route(cc, "GET", "/api/artifact/art_bad_trav/file")
    assert status == "404 Not Found"


async def test_artifact_file_hilang_404(cc: ControlCenter, db: Database) -> None:
    _seed_artifact(db, "art_void", "workspace/assets/images/terhapus.png")
    status, _, _ = await _route(cc, "GET", "/api/artifact/art_void/file")
    assert status == "404 Not Found"
    status, _, _ = await _route(cc, "GET", "/api/artifact/tidak-ada/file")
    assert status == "404 Not Found"


# ---------------------------------------------------------------- upload chat


async def test_upload_simpan_dan_sajikan(cc: ControlCenter, tmp_root: Path) -> None:
    """PUT /api/uploads → tersimpan di jail; GET /api/uploads/<id> menyajikan."""
    status, _, payload = await _route(
        cc, "PUT", "/api/uploads", b"data-lampiran-123", query={"name": ["catatan.png"]}
    )
    assert status == "201 Created"
    meta = json.loads(payload)
    assert meta["name"] == "catatan.png"
    assert meta["size"] == 17
    assert meta["url"].startswith("/api/uploads/upl_")
    stored = list((tmp_root / "workspace" / "uploads").glob("upl_*__catatan.png"))
    assert len(stored) == 1

    status, ctype, payload = await _route(cc, "GET", meta["url"])
    assert status == "200 OK"
    assert ctype == "image/png"
    assert payload == b"data-lampiran-123"


async def test_upload_validasi_ditolak(cc: ControlCenter) -> None:
    status, _, _ = await _route(cc, "PUT", "/api/uploads", b"x", query={})
    assert status == "400 Bad Request"  # tanpa name
    status, _, _ = await _route(
        cc, "PUT", "/api/uploads", b"", query={"name": ["a.txt"]}
    )
    assert status == "400 Bad Request"  # body kosong
    status, _, _ = await _route(cc, "PUT", "/api/missions", b"x", query={})
    assert status == "404 Not Found"  # PUT hanya untuk uploads
    status, _, _ = await _route(cc, "GET", "/api/uploads/upl_tidakada")
    assert status == "404 Not Found"
    status, _, _ = await _route(cc, "GET", "/api/uploads/../../config/keys.env")
    assert status == "404 Not Found"


async def test_upload_terlalu_besar_413(cc: ControlCenter) -> None:
    cc._cfg.upload_max_file_bytes = 8
    status, _, _ = await _route(
        cc, "PUT", "/api/uploads", b"x" * 16, query={"name": ["besar.bin"]}
    )
    assert status == "413 Payload Too Large"


async def test_upload_ui_dinonaktifkan_503(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    settings.ui.enabled = False
    server = ControlCenter(settings, db, events)
    status, _, _ = await server.route(
        "PUT", "/api/uploads", b"x", {"name": ["a.txt"]}
    )
    assert status == "503 Service Unavailable"


def test_sanitize_upload_name() -> None:
    assert api_data.sanitize_upload_name("../../../etc/passwd") == "passwd"
    assert api_data.sanitize_upload_name("laporan final?.md") == "laporan_final_.md"
    assert api_data.sanitize_upload_name("") == "lampiran"
    assert api_data.sanitize_upload_name("x" * 300) == "x" * 120


# ---------------------------------------------------------------- arsip


async def test_archive_listing_zip(cc: ControlCenter, db: Database, tmp_root: Path) -> None:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.txt", "isi a")
        zf.writestr("dir/b.png", b"\x89PNG")
    zpath = tmp_root / "workspace" / "assets" / "paket.zip"
    zpath.write_bytes(buf.getvalue())
    _seed_artifact(db, "art_zip", "workspace/assets/paket.zip", kind="zip")

    status, _, payload = await _route(cc, "GET", "/api/artifact/art_zip/archive")
    assert status == "200 OK"
    listing = json.loads(payload)
    assert listing["format"] == "zip"
    assert listing["total"] == 2
    assert {e["name"] for e in listing["entries"]} == {"a.txt", "dir/b.png"}

    png = tmp_root / "workspace" / "assets" / "images" / "u.png"
    png.write_bytes(b"x")
    _seed_artifact(db, "art_png", "workspace/assets/images/u.png")
    status, _, _ = await _route(cc, "GET", "/api/artifact/art_png/archive")
    assert status == "404 Not Found"  # bukan arsip
    status, _, _ = await _route(cc, "GET", "/api/artifact/tidak-ada/archive")
    assert status == "404 Not Found"


# ---------------------------------------------------------------- zip misi


async def test_mission_artifacts_zip(cc: ControlCenter, db: Database, tmp_root: Path) -> None:
    _seed_mission(db)
    f1 = tmp_root / "workspace" / "assets" / "images" / "a.png"
    f2 = tmp_root / "workspace" / "assets" / "models" / "m.glb"
    f1.write_bytes(b"png-bytes")
    f2.write_bytes(b"glb-bytes")
    for art_id, rel in (("art_a", "workspace/assets/images/a.png"),
                        ("art_b", "workspace/assets/models/m.glb")):
        db.execute(
            "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256,"
            " bytes_size, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (art_id, None, "mission_uji", "png", rel, "0" * 64, 9, now_iso()),
        )
    # path korup (traversal) dilewati, tidak menggagalkan kemasan
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256,"
        " bytes_size, created_at) VALUES(?,?,?,?,?,?,?,?)",
        ("art_bad", None, "mission_uji", "txt", "workspace/../../etc/passwd",
         "0" * 64, 9, now_iso()),
    )

    status, ctype, payload = await _route(cc, "GET", "/api/mission/mission_uji/artifacts.zip")
    assert status == "200 OK"
    assert ctype == "application/zip"
    with zipfile.ZipFile(BytesIO(payload)) as zf:
        assert set(zf.namelist()) == {"assets/images/a.png", "assets/models/m.glb"}
        assert zf.read("assets/images/a.png") == b"png-bytes"

    status, _, _ = await _route(cc, "GET", "/api/mission/tidak-ada/artifacts.zip")
    assert status == "404 Not Found"

    cc._cfg.zip_max_total_bytes = 4  # picu batas total
    status, _, _ = await _route(cc, "GET", "/api/mission/mission_uji/artifacts.zip")
    assert status == "413 Payload Too Large"


# ---------------------------------------------------------------- POST misi


async def test_post_mission_diterima_job_jalan_event_dicatat(
    cc: ControlCenter, db: Database
) -> None:
    status, _, payload = await _route(
        cc, "POST", "/api/missions", json.dumps({"goal": "buat uji misi UI"}).encode()
    )
    assert status == "202 Accepted"
    assert json.loads(payload)["queued"] is True
    for _ in range(200):  # tunggu task background selesai (event loop test)
        if not cc._jobs:
            break
        await asyncio.sleep(0.01)
    assert cc._test_caught == ["buat uji misi UI"]  # type: ignore[attr-defined]
    kinds = {r["kind"] for r in db.query_all("SELECT kind FROM events")}
    assert "ui_mission_submitted" in kinds
    assert "ui_mission_finished" in kinds


async def test_post_mission_validasi_ditolak(cc: ControlCenter) -> None:
    status, _, _ = await _route(
        cc, "POST", "/api/missions", json.dumps({"goal": "   "}).encode()
    )
    assert status == "400 Bad Request"
    status, _, _ = await _route(cc, "POST", "/api/missions", b"bukan-json")
    assert status == "400 Bad Request"
    long_goal = "x" * (cc._cfg.goal_max_chars + 1)
    status, _, _ = await _route(
        cc, "POST", "/api/missions", json.dumps({"goal": long_goal}).encode()
    )
    assert status == "400 Bad Request"


async def test_post_ui_dinonaktifkan_503(settings: Settings, db: Database,
                                         events: EventsRepo) -> None:
    settings.ui.enabled = False
    server = ControlCenter(settings, db, events)
    status, _, _ = await server.route(
        "POST", "/api/missions", {}, json.dumps({"goal": "x"}).encode()
    )
    assert status == "503 Service Unavailable"


# ---------------------------------------------------------------- static


async def test_static_dan_404(cc: ControlCenter) -> None:
    status, ctype, payload = await _route(cc, "GET", "/")
    assert status == "200 OK"
    assert "text/html" in ctype
    assert b"MAIS Control Center" in payload
    assert b"/app.css" in payload and b"/app.js" in payload and b"/glb_viewer.js" in payload

    status, ctype, _ = await _route(cc, "GET", "/app.css")
    assert status == "200 OK" and "text/css" in ctype
    status, ctype, _ = await _route(cc, "GET", "/app.js")
    assert "javascript" in ctype
    status, ctype, _ = await _route(cc, "GET", "/glb_viewer.js")
    assert "javascript" in ctype
    status, ctype, _ = await _route(cc, "GET", "/favicon.svg")
    assert "svg" in ctype

    for path in ("/api/tidak-ada", "/../../etc/passwd", "/app.php"):
        status, _, _ = await _route(cc, "GET", path)
        assert status == "404 Not Found", path
    status, _, _ = await _route(cc, "DELETE", "/api/missions")
    assert status == "405 Method Not Allowed"
    status, _, _ = await _route(cc, "GET", "/dag.js")  # dihapus bersama UI lama
    assert status == "404 Not Found"


async def test_healthz_dan_config(cc: ControlCenter) -> None:
    _, _, payload = await _route(cc, "GET", "/healthz")
    assert json.loads(payload)["ok"] is True
    _, _, payload = await _route(cc, "GET", "/api/config")
    data = json.loads(payload)
    assert data["chains"]["embed"][0].startswith("nvidia/")
    assert "nemoguard" in data["guardrails"]
    # Privasi: nilai API key tidak pernah ada di ringkasan.
    assert "keys" not in json.dumps(data)


# ---------------------------------------------------------------- subprocess argv


def test_plan_run_command_argv() -> None:
    """Subprocess misi: interpreter sama, modul core.main_entry (bukan shell)."""
    plan = plan_command("uji goal")
    assert plan[1:] == ["-m", "core.main_entry", "plan", "uji goal"]
    assert run_command()[1:] == ["-m", "core.main_entry", "run", "latest"]


# ---------------------------------------------------------------- app window


def test_app_window_command_dan_deteksi(monkeypatch: pytest.MonkeyPatch) -> None:
    """Argv jendela app --app + deteksi browser via PATH (tanpa menjalankan)."""
    argv = app_window_command("/usr/bin/chromium", "http://127.0.0.1:8787/")
    assert argv[0] == "/usr/bin/chromium"
    assert "--app=http://127.0.0.1:8787/" in argv
    assert any(a.startswith("--class=mais-control-center") for a in argv)

    monkeypatch.setattr("shutil.which", lambda name: None)
    assert find_app_browser() is None
    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/brave-browser"
                        if name == "brave-browser" else None)
    assert find_app_browser() == "/usr/bin/brave-browser"


# ---------------------------------------------------------------- desktop


def test_desktop_entry_dan_instalasi(tmp_path: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Template .desktop valid; install menulis Exec absolut + ikon ke HOME tmp."""
    text = ida.TEMPLATE.read_text(encoding="utf-8")
    assert "Type=Application" in text
    assert "Exec=mais ui" in text
    assert "Icon=mais-control-center" in text

    fake_bin = tmp_path / "bin" / "mais"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(ida, "locate_mais_bin", lambda: fake_bin)

    home = tmp_path / "home"
    written = ida.install(home=home)
    assert len(written) == 2
    desktop = home / ".local" / "share" / "applications" / "mais-control-center.desktop"
    icon = home / ".local" / "share" / "icons" / "mais-control-center.svg"
    assert desktop.is_file() and icon.is_file()
    body = desktop.read_text(encoding="utf-8")
    assert f"Exec={fake_bin} ui" in body
    assert "Name=MAIS Control Center" in body
    assert icon.read_bytes() == ida.ICON_SRC.read_bytes()

    removed = ida.uninstall(home=home)
    assert set(removed) == {desktop, icon}
    assert not desktop.exists() and not icon.exists()


# ---------------------------------------------------------------- end-to-end socket


async def test_server_end_to_end_socket(settings: Settings, db: Database,
                                        events: EventsRepo) -> None:
    """Smoke test server nyata di port ephemeral: static + API + POST + SSE."""
    settings.ui.port = 0
    settings.ui.events_poll_s = 0.05
    settings.ui.sse_heartbeat_s = 5.0
    _seed_mission(db)
    events.log("rate_storm", "warn", {"n": 1})
    server = ControlCenter(settings, db, events)
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.port}"
        async with httpx.AsyncClient(base_url=base, timeout=10) as client:
            r = await client.get("/healthz")
            assert r.status_code == 200 and r.json()["ok"] is True
            r = await client.get("/")
            assert r.status_code == 200 and "text/html" in r.headers["content-type"]
            r = await client.get("/api/missions")
            assert r.json()[0]["id"] == "mission_uji"
            r = await client.post("/api/missions", json={"goal": "socket e2e"})
            assert r.status_code == 202
            r = await client.get("/api/status")
            assert r.json()["missions"]["inflight"] == 1
        # SSE: event seeded harus mengalir sebagai baris "data:".
        async with httpx.AsyncClient(timeout=5) as client:
            async with client.stream(
                "GET", f"{base}/api/events/stream"
            ) as resp:
                assert resp.headers["content-type"].startswith("text/event-stream")
                got = ""
                async for chunk in resp.aiter_text():
                    got += chunk
                    if "rate_storm" in got:
                        break
                assert "data:" in got and "rate_storm" in got
    finally:
        await server.stop()


async def test_server_stop_idempoten(settings: Settings, db: Database,
                                      events: EventsRepo) -> None:
    settings.ui.port = 0
    server = ControlCenter(settings, db, events)
    await server.start()
    await server.stop()
    await server.stop()  # idempoten — tidak raise
