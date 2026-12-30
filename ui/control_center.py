"""control_center — server UI lokal MAIS: REST + SSE + static SPA (w7).

Pola ``core/observability/prometheus_client.py``: HTTP stdlib asyncio di
thread terpisah (``asyncio.to_thread``), TANPA dependensi baru. Seluruh data
dari ``ui/api_data.py`` (baca DB read-only). Kelas rute:

  GET  /  /app.css  /app.js  /glb_viewer.js  /favicon.svg  → SPA static (whitelist)
  GET  /healthz /api/status /api/missions /api/mission/<id> /api/events
       /api/events/stream (SSE) /api/models /api/artifacts
       /api/artifact/<id>/file /api/artifact/<id>/archive (daftar isi zip/tar)
       /api/mission/<id>/artifacts.zip (kompres semua artifact misi)
       /api/config /api/uploads/<id> (lampiran chat)
  POST /api/missions {"goal": "..."} → subprocess ``plan``+``run latest``.
  PUT  /api/uploads?name=<nama> body=bytes → simpan lampiran chat (form UI).

Keamanan by-design: bind loopback (SSOT), misi baru TIDAK menembus jalur
produksi (guardrail/backpressure tetap jalan di subprocess CLI), penyajian
file artifact lewat PathJail (``core.paths.resolve_read``), body POST dibatasi
``max_body_bytes`` dan lampiran ``upload_max_file_bytes`` (413 bila lebih).
Nilai API key TIDAK PERNAH keluar dari server ini.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from core.config_loader import Settings
from core.paths import PathViolation
from core.state.db import Database
from core.state.events_repo import EventsRepo
from ui import api_data

logger = logging.getLogger("mais.ui")

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES = {"app.css", "app.js", "glb_viewer.js", "favicon.svg"}

# Callable yang menjalankan misi baru (inject-able untuk test).
MissionSpawner = Callable[[str], Awaitable[None]]


class ControlCenter:
    """Server Control Center; start()/stop() idempoten, port ephemeral port=0."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        spawn_mission: MissionSpawner | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._events = events
        self._cfg = settings.ui
        self._spawn: MissionSpawner = (
            spawn_mission if spawn_mission is not None else self._spawn_mission_subprocess
        )
        self._jobs: set[asyncio.Task[None]] = set()
        # Siklus hidup server (pola PrometheusExporter).
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.AbstractServer | None = None
        self._stop_evt: asyncio.Event | None = None
        self._started = threading.Event()
        self._bound_port: int | None = None

    # ---------------------------------------------------------------- publik

    @property
    def port(self) -> int:
        """Port aktual yang didengar (ephemeral bila config port=0)."""
        return self._bound_port if self._bound_port is not None else self._cfg.port

    async def start(self) -> None:
        """Jalankan server di thread terpisah; idempoten; raise bila bind gagal."""
        if self._task is not None:
            return
        self._started.clear()
        self._server = self._loop = self._stop_evt = self._bound_port = None
        self._task = asyncio.create_task(asyncio.to_thread(self._run_server))
        while not self._started.is_set():
            if self._task.done():
                await self._task  # re-raise exception bind
            await asyncio.sleep(0.005)

    async def stop(self) -> None:
        """Hentikan server + pekerjaan misi bersih; idempoten."""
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
        for job in list(self._jobs):
            job.cancel()
        self._server = self._loop = self._stop_evt = None

    async def wait(self) -> None:
        """Tidur sampai dihentikan (Ctrl-C) — dipakai cmd_ui."""
        while True:
            await asyncio.sleep(3600)

    # ---------------------------------------------------------------- server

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
        server = await asyncio.start_server(
            self._handle_conn, self._cfg.host, self._cfg.port
        )
        self._server = server
        stop_evt = asyncio.Event()
        self._stop_evt = stop_evt
        sockets = server.sockets or ()
        self._bound_port = sockets[0].getsockname()[1] if sockets else self._cfg.port
        self._started.set()
        logger.info(
            "control center: http://%s:%s/ (Ctrl-C untuk berhenti)",
            self._cfg.host,
            self._bound_port,
        )
        try:
            async with server:
                await stop_evt.wait()
        finally:
            # Batalkan koneksi yang masih hidup (mis. SSE) — loop akan ditutup.
            pending = [
                task
                for task in asyncio.all_tasks(loop)
                if task is not asyncio.current_task()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            self._server = self._loop = self._stop_evt = None

    async def _handle_conn(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Jawab satu koneksi HTTP; SSE dipagari khusus (stream terbuka)."""
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
            lines = head.decode("latin-1", "replace").split("\r\n")
            parts = lines[0].split()
            if len(parts) < 2:
                raise ValueError("request line tidak valid")
            method, target = parts[0].upper(), parts[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    key, _, value = line.partition(":")
                    headers[key.strip().lower()] = value.strip()
            split = urlsplit(target)
            path = unquote(split.path)
            query = parse_qs(split.query)
            body = b""
            if method in ("POST", "PUT"):
                cap = (
                    self._cfg.upload_max_file_bytes
                    if method == "PUT" and path == "/api/uploads"
                    else self._cfg.max_body_bytes
                )
                try:
                    length = int(headers.get("content-length", 0))
                except ValueError:
                    length = 0
                if length > cap:
                    over = json.dumps(
                        {"error": f"body melebihi batas {cap} byte"}, ensure_ascii=False
                    ).encode("utf-8")
                    head413 = (
                        "HTTP/1.1 413 Payload Too Large\r\n"
                        "Content-Type: application/json; charset=utf-8\r\n"
                        f"Content-Length: {len(over)}\r\nConnection: close\r\n\r\n"
                    ).encode("ascii")
                    writer.write(head413 + over)
                    await writer.drain()
                    return
                if length > 0:
                    # Timeout diskalakan ukuran (loopback ≥ ~1 MiB/s).
                    timeout = max(10.0, length / (1 << 20))
                    body = await asyncio.wait_for(
                        reader.readexactly(length), timeout=timeout
                    )
            if method == "GET" and path == "/api/events/stream":
                await self._stream_events(writer, query)
                return
            status, ctype, payload = await self.route(method, path, query, body)
            head_out = (
                f"HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\n"
                f"Content-Length: {len(payload)}\r\nConnection: close\r\n"
                f"Cache-Control: no-store\r\n\r\n"
            ).encode("ascii")
            writer.write(head_out + payload)
            await writer.drain()
        except (TimeoutError, asyncio.IncompleteReadError, OSError, ValueError):
            pass  # klien putus/timeout/malformed — tutup saja
        finally:
            writer.close()
            with contextlib.suppress(OSError, RuntimeError):
                await writer.wait_closed()

    # ---------------------------------------------------------------- routing

    async def route(
        self, method: str, path: str, query: dict[str, list[str]], body: bytes
    ) -> tuple[str, str, bytes]:
        """Satu permintaan → (status line, content-type, payload).

        Dipanggil ``_handle_conn``; dieksekusi langsung oleh unit test (tanpa
        socket) untuk seluruh rute non-SSE.
        """
        if method == "GET":
            return await self._route_get(path, query)
        if method == "POST":
            return await self._route_post(path, body)
        if method == "PUT":
            return await self._route_put(path, query, body)
        return self._text("405 Method Not Allowed", "method tidak didukung")

    async def _route_get(self, path: str, query: dict[str, list[str]]) -> tuple[str, str, bytes]:
        def one(key: str, default: str = "") -> str:
            return query.get(key, [default])[0]

        if path in ("/", "/index.html"):
            return self._file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
        if path.lstrip("/") in STATIC_FILES:
            return self._file(STATIC_DIR / path.lstrip("/"))
        if path == "/healthz":
            return self._json_ok({"ok": True, "service": "mais-control-center"})
        if path == "/api/status":
            data = await asyncio.to_thread(
                api_data.status_snapshot, self._settings, self._db
            )
            return self._json_ok(data)
        if path == "/api/missions":
            limit = self._clamp_int(one("limit"), self._cfg.max_missions, self._cfg.max_missions)
            rows = await asyncio.to_thread(
                api_data.missions_list, self._settings, self._db, limit
            )
            return self._json_ok(rows)
        if path.startswith("/api/mission/"):
            rest = path[len("/api/mission/") :].strip("/")
            if rest.endswith("/artifacts.zip"):
                mission_id = rest[: -len("/artifacts.zip")]
                try:
                    packed = await asyncio.to_thread(
                        api_data.mission_artifacts_zip,
                        self._settings,
                        self._db,
                        mission_id,
                        max_total_bytes=self._cfg.zip_max_total_bytes,
                        max_files=self._cfg.zip_max_files,
                    )
                except ValueError as exc:
                    return self._json("413 Payload Too Large", {"error": str(exc)})
                if packed is None:
                    return self._json(
                        "404 Not Found", {"error": f"misi {mission_id!r} tidak ada"}
                    )
                zip_bytes, _fname = packed
                return self._bytes("200 OK", "application/zip", zip_bytes)
            mission_id = rest
            detail = await asyncio.to_thread(
                api_data.mission_detail,
                self._settings,
                self._db,
                mission_id,
                max_llm_calls=self._cfg.max_llm_calls,
            )
            if detail is None:
                return self._json("404 Not Found", {"error": f"misi {mission_id!r} tidak ada"})
            return self._json_ok(detail)
        if path == "/api/events":
            rows = await asyncio.to_thread(
                api_data.events_list,
                self._db,
                limit=self._clamp_int(one("limit"), 100, self._cfg.max_events),
                kind=one("kind") or None,
                severity=one("severity") or None,
                after_id=one("after_id"),
            )
            return self._json_ok(rows)
        if path == "/api/models":
            mesh = await asyncio.to_thread(api_data.models_mesh, self._db)
            return self._json_ok(mesh)
        if path == "/api/artifacts":
            arts = await asyncio.to_thread(api_data.artifacts_list, self._db, 200)
            return self._json_ok(arts)
        if path.startswith("/api/artifact/") and path.endswith("/archive"):
            artifact_id = path[len("/api/artifact/") : -len("/archive")]
            try:
                listing = await asyncio.to_thread(
                    api_data.archive_listing,
                    self._settings,
                    self._db,
                    artifact_id,
                    max_entries=self._cfg.archive_max_entries,
                )
            except PathViolation as exc:
                logger.warning("artifact %s ditolak PathJail: %s", artifact_id, exc)
                return self._json("404 Not Found", {"error": "artifact tidak tersedia"})
            if listing is None:
                return self._json(
                    "404 Not Found", {"error": "artifact arsip tidak ada"}
                )
            return self._json_ok(listing)
        if path.startswith("/api/artifact/") and path.endswith("/file"):
            artifact_id = path[len("/api/artifact/") : -len("/file")]
            try:
                found = await asyncio.to_thread(
                    api_data.artifact_file, self._settings, self._db, artifact_id
                )
            except PathViolation as exc:
                logger.warning("artifact %s ditolak PathJail: %s", artifact_id, exc)
                return self._json("404 Not Found", {"error": "artifact tidak tersedia"})
            if found is None:
                return self._json("404 Not Found", {"error": "artifact tidak ada"})
            file_path, ctype = found
            payload = await asyncio.to_thread(file_path.read_bytes)
            return self._bytes("200 OK", ctype, payload)
        if path.startswith("/api/uploads/"):
            upload_id = path[len("/api/uploads/") :].strip("/")
            upload = await asyncio.to_thread(
                api_data.find_upload, self._settings, upload_id
            )
            if upload is None:
                return self._json("404 Not Found", {"error": "lampiran tidak ada"})
            upl_path, upl_ctype, _upl_name = upload
            upl_payload = await asyncio.to_thread(upl_path.read_bytes)
            return self._bytes("200 OK", upl_ctype, upl_payload)
        if path == "/api/config":
            data = await asyncio.to_thread(api_data.config_summary, self._settings)
            return self._json_ok(data)
        return self._json("404 Not Found", {"error": f"rute {path!r} tidak ada"})

    async def _route_post(self, path: str, body: bytes) -> tuple[str, str, bytes]:
        if path != "/api/missions":
            return self._json("404 Not Found", {"error": f"rute {path!r} tidak ada"})
        if not self._cfg.enabled:
            return self._json("503 Service Unavailable", {"error": "UI dinonaktifkan (SSOT)"})
        try:
            data = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json("400 Bad Request", {"error": "body bukan JSON valid"})
        goal = str((data or {}).get("goal", "")).strip()
        if not goal:
            return self._json("400 Bad Request", {"error": "goal kosong"})
        if len(goal) > self._cfg.goal_max_chars:
            return self._json(
                "400 Bad Request",
                {"error": f"goal > {self._cfg.goal_max_chars} karakter"},
            )
        task = asyncio.create_task(self._run_mission(goal))
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)
        return self._json("202 Accepted", {"ok": True, "queued": True})

    async def _route_put(
        self, path: str, query: dict[str, list[str]], body: bytes
    ) -> tuple[str, str, bytes]:
        """PUT /api/uploads?name=<nama> → simpan lampiran chat (body = bytes)."""
        if path != "/api/uploads":
            return self._json("404 Not Found", {"error": f"rute {path!r} tidak ada"})
        if not self._cfg.enabled:
            return self._json("503 Service Unavailable", {"error": "UI dinonaktifkan (SSOT)"})
        name = query.get("name", [""])[0]
        if not name:
            return self._json("400 Bad Request", {"error": "parameter name kosong"})
        if not body:
            return self._json("400 Bad Request", {"error": "body kosong"})
        if len(body) > self._cfg.upload_max_file_bytes:
            return self._json(
                "413 Payload Too Large",
                {"error": f"lampiran > {self._cfg.upload_max_file_bytes} byte"},
            )
        try:
            meta = await asyncio.to_thread(
                api_data.save_upload, self._settings, name, body
            )
        except PathViolation as exc:
            logger.warning("upload %r ditolak PathJail: %s", name, exc)
            return self._json("400 Bad Request", {"error": "nama berkas tidak valid"})
        return self._json("201 Created", meta)

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _clamp_int(raw: str, default: int, cap: int) -> int:
        """Ambil int query param dengan default + batas atas (anti abuse)."""
        try:
            return max(1, min(int(raw), cap))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _json(status: str, data: Any) -> tuple[str, str, bytes]:
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        return status, "application/json; charset=utf-8", payload

    @classmethod
    def _json_ok(cls, data: Any) -> tuple[str, str, bytes]:
        return cls._json("200 OK", data)

    @classmethod
    def _text(cls, status: str, message: str) -> tuple[str, str, bytes]:
        return status, "text/plain; charset=utf-8", message.encode("utf-8")

    @classmethod
    def _bytes(cls, status: str, ctype: str, payload: bytes) -> tuple[str, str, bytes]:
        return status, ctype, payload

    @classmethod
    def _file(cls, path: Path, ctype: str | None = None) -> tuple[str, str, bytes]:
        """Baca file static whitelist; 404 bila belum ada (UI tetap hidup)."""
        if not path.is_file():
            return cls._text("404 Not Found", "file static tidak ada")
        default = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(path.suffix.lower(), "application/octet-stream")
        return cls._bytes("200 OK", ctype or default, path.read_bytes())

    # ---------------------------------------------------------------- SSE

    async def _stream_events(
        self, writer: asyncio.StreamWriter, query: dict[str, list[str]]
    ) -> None:
        """Stream event baru (data: JSON) + keepalive ": ping" hingga klien tutup."""
        last_id = query.get("after_id", [""])[0]
        poll = max(0.1, float(self._cfg.events_poll_s))
        heartbeat = max(1.0, float(self._cfg.sse_heartbeat_s))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
            b"Cache-Control: no-store\r\nConnection: keep-alive\r\n\r\n"
        )
        await writer.drain()
        quiet_since = time.monotonic()
        while True:
            rows = await asyncio.to_thread(
                api_data.events_after, self._db, last_id, self._cfg.max_events
            )
            if rows:
                chunks = []
                for row in rows:
                    last_id = row["id"]
                    payload = json.dumps(row, ensure_ascii=False, default=str)
                    chunks.append(f"id: {last_id}\ndata: {payload}\n\n")
                writer.write("".join(chunks).encode("utf-8"))
                await writer.drain()
                quiet_since = time.monotonic()
            elif time.monotonic() - quiet_since >= heartbeat:
                writer.write(b": ping\n\n")
                await writer.drain()
                quiet_since = time.monotonic()
            await asyncio.sleep(poll)

    # ---------------------------------------------------------------- misi

    async def _run_mission(self, goal: str) -> None:
        """Kawankan spawner misi; catat event submit/finish (best-effort)."""
        await self._events.alog("ui_mission_submitted", "info", {"goal": goal[:200]})
        try:
            await self._spawn(goal)
        except Exception as exc:  # noqa: BLE001 — UI tidak boleh mati karena misi
            logger.warning("misi dari UI gagal: %s", exc)
            await self._events.alog(
                "ui_mission_failed", "error",
                {"goal": goal[:200], "error": f"{type(exc).__name__}: {exc}"},
            )
        else:
            await self._events.alog("ui_mission_finished", "info", {"goal": goal[:200]})

    async def _spawn_mission_subprocess(self, goal: str) -> None:
        """Jalankan ``plan`` lalu ``run latest`` sebagai subprocess CLI baru.

        Jalur produksi penuh tetap berlaku (guardrail input + backpressure di
        cmd_plan; seluruh observability di cmd_run). cwd/MAIS_ROOT dipatok ke
        root SSOT supaya PathJail subprocess konsisten dengan server UI.
        """
        argv_root = str(self._settings.root)
        env = {**os.environ, "MAIS_ROOT": argv_root, "PYTHONUNBUFFERED": "1"}
        plan = await asyncio.create_subprocess_exec(
            *plan_command(goal),
            cwd=argv_root,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr = (await plan.stderr.read()).decode("utf-8", "replace") if plan.stderr else ""
        if plan.returncode != 0:
            raise RuntimeError(f"mais plan exit={plan.returncode}: {stderr[-300:]}")
        run = await asyncio.create_subprocess_exec(
            *run_command(),
            cwd=argv_root,
            env=env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        if run.returncode != 0:
            raise RuntimeError(f"mais run exit={run.returncode}")


def plan_command(goal: str) -> list[str]:
    """Argv subprocess `mais plan <goal>` via interpreter saat ini (murni)."""
    return [sys.executable, "-m", "core.main_entry", "plan", goal]


def run_command() -> list[str]:
    """Argv subprocess `mais run latest` (murni)."""
    return [sys.executable, "-m", "core.main_entry", "run", "latest"]


__all__ = ["ControlCenter", "MissionSpawner", "plan_command", "run_command"]
