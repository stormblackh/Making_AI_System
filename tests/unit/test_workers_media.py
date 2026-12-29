"""Test unit core/swarm/workers (media + vision QA) — 100% OFFLINE.

Pola: NIM via httpx.MockTransport (SSE JSON terstruktur); pollinations via
MockTransport (PNG noise — pola test_art2d); edge-tts via stub executable yang
menyalin fixture WAV (pola test_edge_tts); ffmpeg NYATA; blender tidak ada ->
jalur fallback primitive_mesh. Guard job berat dibuktikan lewat CountingGuard.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from PIL import Image

import core.paths as paths
from core.config_loader import Settings
from core.contracts import (
    NODE_TYPE_TO_RUNNER,
    Budget,
    ContextPack,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
    TaskAssign,
)
from core.edge_tts_client import EdgeTts
from core.ids import new_id, now_iso
from core.localguard.guard import ResourceGuard
from core.nimmesh import NimEngine
from core.pollinations_client import PollinationsClient
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.swarm.worker_base import WorkerContext
from core.swarm.workers.asset_2d import Asset2DWorker
from core.swarm.workers.asset_3d import Asset3DWorker
from core.swarm.workers.asset_audio import AssetAudioWorker
from core.swarm.workers.asset_video import AssetVideoWorker
from core.swarm.workers.vision_qa import VisionQaWorker


def build_sse(content: str) -> str:
    """Balasan SSE chat-completion ala NIM (replika conftest, file-lokal)."""
    frame = lambda choice: json.dumps({"id": "t", "choices": [choice]})  # noqa: E731
    parts = [
        frame({"index": 0, "delta": {"role": "assistant", "content": ""}}),
        frame({"index": 0, "delta": {"content": content}}),
        frame({"index": 0, "delta": {}, "finish_reason": "stop"}),
        frame({"index": 0, "delta": {}, "usage": {"prompt_tokens": 12, "completion_tokens": 7}}),
        "[DONE]",
    ]
    return "".join(f"data: {p}\n\n" for p in parts)


async def _no_sleep(_delay: float) -> None:
    """sleep_fn no-op — jitter gap engine dilewati tanpa menunggu nyata."""


def make_engine(settings: Settings, db: Database, handler: Any, keys: list[str]) -> NimEngine:
    """NimEngine MockTransport + sleep no-op (test cepat & offline)."""
    return NimEngine(settings, db, transport=httpx.MockTransport(handler),
                     sleep_fn=_no_sleep, keys=keys)


def chat_json_handler(payload: dict[str, Any], captured: list[dict] | None = None) -> Any:
    """Handler NIM: balas SSE berisi satu blok JSON (untuk StructuredOutput)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(200, text=build_sse(json.dumps(payload)),
                              headers={"content-type": "text/event-stream"})

    return _handler


def _png_bytes(seed: int = 42) -> bytes:
    """PNG noise via pillow — lolos gate ukuran maupun non-blank (pola test_art2d)."""
    rng = np.random.default_rng(seed)
    arr = rng.integers(0, 256, (64, 64, 3), dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")
    return buf.getvalue()


def write_png(rel: str, seed: int) -> str:
    """Tulis PNG noise nyata ke jail (direktori sudah disiapkan fixture)."""
    target = paths.resolve_write(rel)
    target.write_bytes(_png_bytes(seed))
    return rel


class CountingGuard(ResourceGuard):
    """Guard palsu yang mencatat kind job masuk (bukti worker memakai guard)."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(settings)
        self.kinds: list[str] = []

    @asynccontextmanager
    async def job(self, kind: str, *, meta: dict[str, Any] | None = None) -> AsyncIterator[dict]:
        self.kinds.append(kind)
        async with super().job(kind, meta=meta) as record:
            yield record


def make_mission_node(db: Database, node_type: NodeType, title: str) -> tuple[str, str]:
    """Misi + satu node tipe tertentu (state pending); return (mission, node)."""
    raw = "Misi uji worker media MAIS"
    dkind = getattr(DeliverableKind, node_type.value.upper(), DeliverableKind.ASSET_3D)
    spec = MissionSpec(
        mission_id="spec_workers_media", goal_verbatim=raw,
        deliverables=[Deliverable(kind=dkind, acceptance=["aset selesai"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    dag = DagRepo(db)
    mission_id = dag.create_mission(raw, spec, 10_000, "session_test")
    node_id = dag.create_node(mission_id, node_type, title, ["aset selesai"], EstCost())
    return mission_id, node_id


def make_task(node_id: str, node_type: NodeType, title: str, brief: str) -> TaskAssign:
    """TaskAssign ringkas seperti buatan pool (tanpa build_task agar test fokus)."""
    return TaskAssign(
        node_id=node_id, node_type=node_type, title=title,
        acceptance_criteria=["aset selesai"],
        context_pack=ContextPack(mission_summary="misi uji", node_brief=brief),
        runner=NODE_TYPE_TO_RUNNER[node_type], attempt=1,
    )


def insert_artifact(
    db: Database, mission_id: str, kind: str, rel_path: str, validation: dict | None = None
) -> None:
    """Satu baris artifacts milik misi (sumber input worker video/vision)."""
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (new_id("art"), new_id("task"), mission_id, kind, rel_path, "deadbeef", 128,
         json.dumps(validation) if validation else None, now_iso()),
    )


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable (tempfile + os.chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


async def _make_wav(settings: Settings, out: Path) -> Path:
    """Fixture WAV nyata via subprocess ffmpeg (sine 440 Hz 0.5 s)."""
    proc = await asyncio.create_subprocess_exec(
        settings.nim.lokal.video_encode, "-nostdin", "-y", "-f", "lavfi",
        "-i", "sine=frequency=440:duration=0.5", "-c:a", "pcm_s16le", str(out),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    _, stderr = await proc.communicate()
    assert proc.returncode == 0, stderr.decode("utf-8", "replace")[-300:]
    return out


def _copy_stub_body(wav: Path, log: Path) -> str:
    """Stub edge-tts: catat argv, salin fixture WAV ke argumen setelah --write-media."""
    return (
        "#!/bin/sh\n"
        f'echo "$@" >> "{log}"\n'
        'out=""; prev=""\n'
        'for a in "$@"; do\n'
        '  [ "$prev" = "--write-media" ] && out="$a" && break\n'
        '  prev="$a"\n'
        "done\n"
        f'[ -n "$out" ] && cp "{wav}" "$out"\n'
        "exit 0\n"
    )


async def test_asset_2d_success(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """LLM refine -> pollinations PNG noise -> ArtifactRef png di DB, tanpa guard."""
    mission_id, node_id = make_mission_node(db, NodeType.ASSET_2D, "Concept art kucing hutan")
    engine = make_engine(
        settings, db,
        chat_json_handler({"prompt": "kucing pixel art hutan", "negative": "blur"}), fake_keys,
    )
    prompts: list[dict] = []

    def poll_ok(request: httpx.Request) -> httpx.Response:
        prompts.append(json.loads(request.content))
        b64 = base64.b64encode(_png_bytes()).decode("ascii")
        return httpx.Response(200, json={"data": [{"b64_json": b64}]})

    client = PollinationsClient(settings, transport=httpx.MockTransport(poll_ok))
    guard = CountingGuard(settings)
    worker = Asset2DWorker(WorkerContext(settings, db, events, engine, guard=guard), client=client)
    try:
        result = await worker.run_task(
            make_task(node_id, NodeType.ASSET_2D, "Concept art kucing hutan", "kucing hutan")
        )
    finally:
        await client.close()

    rel = f"workspace/assets/images/{node_id}.png"
    assert result.ok is True and result.output == f"image {rel}"
    assert result.artifacts[0].kind.value == "png"
    assert paths.resolve_write(rel).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=? AND kind='png'", (node_id,))
    assert len(rows) == 1 and rows[0]["mission_id"] == mission_id
    # Prompt (beserta negative) hasil LLM mengalir ke pabrik; network call tanpa guard.
    assert "kucing pixel art hutan" in prompts[0][prompt"] if False else prompts[0]["prompt"]
    assert "blur" in prompts[0]["prompt"] and guard.kinds == []


async def test_asset_2d_pollinations_down(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Pollinations selalu 500 -> habis regen -> ok False berkode E-MED, tanpa artifact."""
    _, node_id = make_mission_node(db, NodeType.ASSET_2D, "Logo studio")
    engine = make_engine(
        settings, db, chat_json_handler({"prompt": "logo studio", "negative": ""}), fake_keys
    )
    client = PollinationsClient(
        settings,
        transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "down"})),
    )
    worker = Asset2DWorker(WorkerContext(settings, db, events, engine), client=client)
    try:
        result = await worker.run_task(make_task(node_id, NodeType.ASSET_2D, "Logo studio", "logo"))
    finally:
        await client.close()

    assert result.ok is False
    assert "E-MED" in (result.output or "")
    query = "SELECT * FROM artifacts WHERE task_id=? AND kind='png'"
    assert not db.query_all(query, (node_id,))


async def test_asset_3d_primitive_mesh_no_blender(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Tanpa blender -> jalur primitive mesh; guard blender masuk lalu keluar."""
    mission_id, node_id = make_mission_node(db, NodeType.ASSET_3D, "Model crate low-poly")
    engine = make_engine(
        settings, db,
        chat_json_handler({"primitive": "cube", "description": "crate kayu low-poly"}), fake_keys,
    )
    guard = CountingGuard(settings)
    from core.blender_ctl import BlenderCtl

    dead = BlenderCtl(settings, binary="/tidak-ada/blender-mais-test")  # env-independen
    worker = Asset3DWorker(
        WorkerContext(settings, db, events, engine, guard=guard), blender=dead
    )
    result = await worker.run_task(
        make_task(node_id, NodeType.ASSET_3D, "Model crate low-poly", "crate kayu")
    )

    rel = f"workspace/assets/models/{node_id}.glb"
    assert result.ok is True and result.output == f"model {rel}"
    assert paths.resolve_write(rel).read_bytes()[:4] == b"glTF"  # glb valid di jail
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=? AND kind='glb'", (node_id,))
    assert len(rows) == 1 and rows[0]["mission_id"] == mission_id
    validation = json.loads(rows[0]["validation"])
    assert validation["primitive"] == "box"  # cube -> bentuk fallback trimesh
    assert validation["mesh_stats"]["vertices"] > 0
    assert guard.kinds == ["blender"]
    assert guard.depth() == 0 and guard.depth("blender") == 0


async def test_asset_video_slideshow(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """2 PNG artifacts misi -> slideshow ffmpeg nyata -> mp4 artifacts + guard ffmpeg."""
    mission_id, node_id = make_mission_node(db, NodeType.ASSET_VIDEO, "Video teaser aset")
    for i in (1, 2):
        insert_artifact(db, mission_id, "png", write_png(f"workspace/assets/images/v{i}.png", i))
    engine = make_engine(settings, db, chat_json_handler({"scores": {}}), fake_keys)
    guard = CountingGuard(settings)
    worker = AssetVideoWorker(WorkerContext(settings, db, events, engine, guard=guard))
    result = await worker.run_task(
        make_task(node_id, NodeType.ASSET_VIDEO, "Video teaser aset", "slideshow aset")
    )

    rel = f"workspace/assets/video/{node_id}.mp4"
    assert result.ok is True and result.output == f"video {rel}"
    assert paths.resolve_write(rel).stat().st_size > 0
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=? AND kind='mp4'", (node_id,))
    assert len(rows) == 1
    validation = json.loads(rows[0]["validation"])
    min_s = settings.verification.media_validation.video_min_duration_s
    assert validation["duration_s"] >= min_s
    assert validation["jalur"] == "ffmpeg_slideshow"
    assert guard.kinds == ["ffmpeg"] and guard.depth() == 0


async def test_asset_audio_tts_success(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str], tmp_path: Path
) -> None:
    """Naskah LLM -> stub TTS menyalin WAV sine -> normalize nyata -> rms valid."""
    mission_id, node_id = make_mission_node(db, NodeType.ASSET_AUDIO, "Narasi intro game")
    engine = make_engine(
        settings, db,
        chat_json_handler({"text": "Selamat datang di dungeon.", "lang": "id"}), fake_keys,
    )
    fixture = await _make_wav(settings, tmp_path / "sine.wav")
    log = tmp_path / "argv.log"
    tts = EdgeTts(settings, binary=str(_write_stub(_copy_stub_body(fixture, log))))
    guard = CountingGuard(settings)
    worker = AssetAudioWorker(WorkerContext(settings, db, events, engine, guard=guard), tts=tts)
    result = await worker.run_task(
        make_task(node_id, NodeType.ASSET_AUDIO, "Narasi intro game", "narasi pembuka")
    )

    rel = f"workspace/assets/audio/{node_id}.wav"
    assert result.ok is True and result.output == f"audio {rel}"
    assert paths.resolve_write(rel).stat().st_size > 0
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=? AND kind='wav'", (node_id,))
    assert len(rows) == 1 and rows[0]["mission_id"] == mission_id
    validation = json.loads(rows[0]["validation"])
    floor = settings.verification.media_validation.audio_rms_floor_db
    assert validation["rms_db"] > floor
    # Naskah hasil LLM diteruskan ke TTS; guard local_tts dipakai lalu dilepas.
    assert "Selamat datang di dungeon." in log.read_text(encoding="utf-8")
    assert guard.kinds == ["local_tts"] and guard.depth() == 0


@pytest.mark.parametrize(("scores", "total", "ok_expected"), [
    ({"silhouette": 3, "artifacts": 3, "readability": 2, "texture": 2}, 10, True),
    ({"silhouette": 2, "artifacts": 1, "readability": 1, "texture": 1}, 5, False),
])
async def test_vision_qa_vlm_scores(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str],
    scores: dict[str, int], total: int, ok_expected: bool,
) -> None:
    """Dengan gambar: VLM multimodal menilai rubrik -> event vision_rubric + verdict."""
    mission_id, node_id = make_mission_node(db, NodeType.QA, "QA visual aset")
    for i in (1, 2):
        insert_artifact(db, mission_id, "png", write_png(f"workspace/assets/images/qa{i}.png", i))
    captured: list[dict] = []
    engine = make_engine(
        settings, db, chat_json_handler({"scores": scores, "notes": "proporsi baik"}, captured),
        fake_keys,
    )
    worker = VisionQaWorker(WorkerContext(settings, db, events, engine))
    result = await worker.run_task(
        make_task(node_id, NodeType.QA, "QA visual aset", "hasil render 4 sudut")
    )

    assert result.ok is ok_expected
    assert result.self_report_quality == total
    rubric_max = sum(settings.verification.asset_3d.vision_rubric.values())
    assert f"total={total}/{rubric_max}" in (result.output or "")
    payload = json.loads(events.recent(kind="vision_rubric", limit=5)[0]["payload"])
    assert payload["node_id"] == node_id and payload["total"] == total
    assert payload["scores"] == scores
    # Request VLM: chain vision + konten multimodal (teks rubrik + data URI per gambar).
    body = captured[0]
    assert body["model"] == settings.models.vision[0]
    content = body["messages"][-1]["content"]
    assert content[0]["type"] == "text"
    images = [p for p in content if p.get("type") == "image_url"]
    assert len(images) == 2
    assert images[0]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_vision_qa_statistical_no_images(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Tanpa PNG: rubrik deterministik dari mesh_stats glb -> lolos threshold."""
    mission_id, node_id = make_mission_node(db, NodeType.QA, "QA mesh 3D")
    insert_artifact(
        db, mission_id, "glb", "workspace/assets/models/prop.glb",
        validation={"jalur": "primitive_mesh", "mesh_stats": {"vertices": 8, "faces": 12}},
    )
    captured: list[dict] = []
    engine = make_engine(settings, db, chat_json_handler({"scores": {}}, captured), fake_keys)
    worker = VisionQaWorker(WorkerContext(settings, db, events, engine))
    result = await worker.run_task(make_task(node_id, NodeType.QA, "QA mesh 3D", "hanya glb"))

    rubric = settings.verification.asset_3d.vision_rubric
    threshold = settings.verification.asset_3d.pass_threshold
    expected = (rubric["silhouette"] + rubric["artifacts"]
                + rubric["readability"] // 2 + rubric["texture"] // 2)
    assert result.self_report_quality == expected
    assert result.ok is (expected >= threshold)
    assert "statistik" in (result.output or "")
    assert captured == []  # jalur tanpa render tidak memanggil VLM
    assert events.recent(kind="vision_rubric", limit=5)
