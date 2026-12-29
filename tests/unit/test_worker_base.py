"""tests/unit/test_worker_base.py — WorkerContext lazy + BaseWorker:
chain, llm semantic cache, build_task (ContextPack + skill match seed asli),
artifact_ref sha256, record_artifacts idempoten, run_task NotImplementedError.

Semua test OFFLINE: engine NIM via httpx.MockTransport (+ sleep_fn no-op agar
jitter gap tidak menunggu nyata); skill match memakai embedder hashing
(engine=None) dan registry scan REPO_ROOT/skills (7 seed asli repo).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import core.paths as paths
from core.config_loader import Settings
from core.contracts import (
    ArtifactKind,
    Budget,
    ContextPack,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
    Runner,
    TaskAssign,
)
from core.ids import new_id, now_iso
from core.localguard.guard import ResourceGuard
from core.localguard.sandbox import Sandbox
from core.memory import Embedder, EpisodicMemory
from core.memory.cache import SemanticCache
from core.nimmesh import NimEngine
from core.observability.trace_recorder import TraceRecorder
from core.self_healing import SelfHealing
from core.skills.loader import SkillLoader
from core.skills.matcher import SkillMatcher
from core.skills.registry import SkillRegistry
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.swarm.worker_base import BaseWorker, WorkerContext

REPO_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------- helpers HTTP

def build_sse(content: str) -> str:
    """Balasan SSE chat-completion ala NIM (replika conftest, file-lokal)."""
    frame = lambda choice: json.dumps({"id": "t", "choices": [choice]})  # noqa: E731
    parts = [
        frame({"index": 0, "delta": {"role": "assistant", "content": ""}}),
        frame({"index": 0, "delta": {"content": content}}),
        frame({"index": 0, "delta": {}, "finish_reason": "stop"}),
        json.dumps(
            {"id": "t", "choices": [{"index": 0, "delta": {}}],
             "usage": {"prompt_tokens": 12, "completion_tokens": 7}}
        ),
        "[DONE]",
    ]
    return "".join(f"data: {p}\n\n" for p in parts)


def embeddings_ok(request: httpx.Request) -> httpx.Response:
    """Embeddings deterministik dim 64 (replika handler conftest)."""
    body = json.loads(request.content)
    raw = body.get("input", "")
    texts = raw if isinstance(raw, list) else [raw]
    data = [
        {
            "object": "embedding",
            "index": i,
            "embedding": [0.01 * ((i + j) % 17) / 17 for j in range(64)],
        }
        for i in range(len(texts))
    ]
    return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 1}})


async def _no_sleep(_delay: float) -> None:
    """sleep_fn no-op — jitter gap engine dilewati tanpa menunggu."""


def make_engine(
    settings: Settings, db: Database, handler: Any, keys: list[str]
) -> NimEngine:
    """NimEngine MockTransport + sleep no-op (test cepat & offline)."""
    return NimEngine(
        settings, db, transport=httpx.MockTransport(handler), sleep_fn=_no_sleep, keys=keys
    )


def counting_handler(content: str, counter: dict[str, int]) -> Any:
    """Handler yang menghitung panggilan chat (embeddings diteruskan)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return embeddings_ok(request)
        counter["chat"] += 1
        return httpx.Response(
            200,
            text=build_sse(content),
            headers={"content-type": "text/event-stream"},
        )

    return _handler


# --------------------------------------------------------------- helpers DAG

TITLE_3D = (
    "Modelkan aset 3D low-poly crate dengan Blender geometry nodes, UV map, PBR, export glb"
)
ACCEPT_3D = [
    "export glb",
    "UV map dan PBR",
    "validasi render",
]


def make_mission(dag: DagRepo) -> tuple[str, str]:
    """Misi + node asset_3d (state pending, attempt 0) + return id keduanya."""
    raw = "Buat crate untuk game survival " + "x" * 600
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim=raw,
        deliverables=[Deliverable(kind=DeliverableKind.ASSET_3D, acceptance=ACCEPT_3D)],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    mission_id = dag.create_mission(raw, spec, 10_000, "session_test")
    node_id = dag.create_node(
        mission_id, NodeType.ASSET_3D, TITLE_3D, ACCEPT_3D, EstCost(),
        skill_refs=["seed-skill-lama"],
    )
    return mission_id, node_id


def insert_artifact(db: Database, mission_id: str) -> str:
    """Satu baris artifacts milik misi (dipakai file_refs ContextPack)."""
    art_id = new_id("art")
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (art_id, "task_lama", mission_id, "glb", "workspace/assets/models/crate_lama.glb",
         "deadbeef", 512, None, now_iso()),
    )
    return art_id


# --------------------------------------------------------------- context

def test_context_lazy_defaults(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """Properti None dibangun sekali saat diakses; akses ulang = objek sama."""
    ctx = WorkerContext(settings, db, events, fake_nim)
    assert isinstance(ctx.embedder, Embedder)
    assert isinstance(ctx.episodic, EpisodicMemory)
    assert isinstance(ctx.cache, SemanticCache)
    assert isinstance(ctx.sandbox, Sandbox)
    assert isinstance(ctx.guard, ResourceGuard)
    assert isinstance(ctx.registry, SkillRegistry)
    assert isinstance(ctx.loader, SkillLoader)
    assert isinstance(ctx.matcher, SkillMatcher)
    assert isinstance(ctx.self_healing, SelfHealing)
    assert isinstance(ctx.trace, TraceRecorder)
    # lazy = singleton: akses kedua tidak membangun ulang.
    assert ctx.embedder is ctx.embedder
    assert ctx.registry is ctx.registry


# --------------------------------------------------------------- chain

def test_chain_from_agent_model_map(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """agent terdaftar: [primary] + fallback sesuai agent_model_map."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "worker_coder_1")
    assert worker.KIND == "base"
    # w6: chain terverifikasi-free (qwen4 hanya fallback terakhir)
    assert worker.chain() == [
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "moonshotai/kimi-k3.1-pro",
        "qwen/qwen4-35b-a3b",
    ]


def test_chain_unknown_agent_falls_to_worker_chain(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """agent tak dikenal → chain role generik settings.models.worker (tanpa raise)."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "agent_misterius")
    assert worker.chain() == list(settings.models.worker)


# --------------------------------------------------------------- llm + cache

async def test_llm_cache_hit_engine_called_once(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Prompt sama 2x: engine chat terpanggil 1x, hit cache naik."""
    counter = {"chat": 0}
    engine = make_engine(settings, db, counting_handler("jawaban-cache", counter), fake_keys)
    # Embedder hashing: vektor konten-based sehingga gerbang semantic 0.98
    # tidak memalsukan hit antar prompt berbeda (vektor mock NIM identik).
    ctx = WorkerContext(
        settings, db, events, engine, embedder=Embedder(settings, engine=None)
    )
    worker = BaseWorker(ctx, "worker_coder_1")
    messages = [{"role": "user", "content": "buat fungsi fibonacci python"}]

    out1 = await worker.llm(messages)
    out2 = await worker.llm(messages)

    assert out1 == "jawaban-cache"
    assert out2 == "jawaban-cache"
    assert counter["chat"] == 1, "panggilan kedua harus dilayani semantic cache"

    stats = ctx.cache.stats()
    assert stats["entries"] == 1
    assert stats["hits"] >= 1

    # use_cache=False memaksa engine kembali dipanggil.
    await worker.llm(messages, use_cache=False)
    assert counter["chat"] == 2


async def test_llm_different_prompt_misses_cache(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Prompt berbeda → miss → engine dipanggil lagi (fallback chain utuh)."""
    counter = {"chat": 0}
    engine = make_engine(settings, db, counting_handler("ok", counter), fake_keys)
    ctx = WorkerContext(
        settings, db, events, engine, embedder=Embedder(settings, engine=None)
    )
    worker = BaseWorker(ctx, "worker_coder_1")
    await worker.llm([{"role": "user", "content": "sapa saya"}])
    await worker.llm([{"role": "user", "content": "tulis draft laporan riset"}])
    assert counter["chat"] == 2


# --------------------------------------------------------------- build_task

async def test_build_task_full_context(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """ContextPack lengkap + skill match nyata seed repo (embedder hashing)."""
    engine = make_engine(settings, db, counting_handler("ok", {"chat": 0}), fake_keys)
    embedder = Embedder(settings, engine=None)  # hashing — offline & konten-based
    registry = SkillRegistry(settings, db)
    assert registry.scan(REPO_ROOT / "skills") == 7
    ctx = WorkerContext(
        settings, db, events, engine, embedder=embedder, registry=registry
    )
    worker = BaseWorker(ctx, "worker_asset_3d")

    dag = DagRepo(db)
    mission_id, node_id = make_mission(dag)
    insert_artifact(db, mission_id)
    # Episode memori dengan isi identik node_brief → cosine tinggi di hashing.
    node_brief = f"{TITLE_3D}\nAcceptance:\n- " + "\n- ".join(ACCEPT_3D)
    await ctx.episodic.write(
        kind="episodic", title=TITLE_3D, content=node_brief, mission_id=mission_id
    )

    mission = dag.get_mission(mission_id)
    node = dag.get_node(node_id)
    assert mission is not None and node is not None
    task = await worker.build_task(node, mission)

    # Field dasar TaskAssign.
    assert task.node_id == node_id
    assert task.node_type == NodeType.ASSET_3D
    assert task.title == TITLE_3D
    assert task.acceptance_criteria == ACCEPT_3D
    assert task.runner == Runner.LOCAL_BLENDER
    assert task.attempt == 1, "attempt node 0 + 1"

    # ContextPack: ringkas & anti context-overflow.
    pack = task.context_pack
    assert isinstance(pack, ContextPack)
    assert pack.mission_summary == str(mission["raw_input"])[:500]
    assert pack.node_brief == node_brief
    assert pack.prior_verdicts == []
    assert len(pack.file_refs) == 1
    assert pack.file_refs[0].path == "workspace/assets/models/crate_lama.glb"
    assert pack.file_refs[0].description == "glb"
    assert pack.memory_hits, "episode yang ditulis harus ditemukan search"
    assert any(TITLE_3D[:40] in hit for hit in pack.memory_hits)

    # Skill: milik node dipertahankan + match seed menambah usd-blender-tuning.
    assert task.skill_refs[0] == "seed-skill-lama"
    assert "usd-blender-tuning" in task.skill_refs


async def test_build_task_matcher_failure_keeps_node_skills(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """Matcher raise (embed down) → skill_refs tetap milik node, tugas tetap jadi."""

    class BoomMatcher:
        async def match(self, *_args: Any, **_kw: Any) -> list[tuple[str, float]]:
            raise RuntimeError("embed down")

    ctx = WorkerContext(settings, db, events, fake_nim, matcher=BoomMatcher())
    worker = BaseWorker(ctx, "worker_asset_3d")
    dag = DagRepo(db)
    mission_id, node_id = make_mission(dag)
    mission, node = dag.get_mission(mission_id), dag.get_node(node_id)
    assert mission is not None and node is not None

    task = await worker.build_task(node, mission)
    assert task.node_id == node_id
    assert task.skill_refs == ["seed-skill-lama"]


# --------------------------------------------------------------- artefak

def test_artifact_ref_sha256(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """artifact_ref: hash + ukuran dari file nyata via PathJail."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "worker_coder_1")
    rel = "workspace/assets/models/crate.glb"
    data = b"GLB dummy content untuk sha256"
    target = paths.resolve_write(rel)
    paths.atomic_write_bytes(target, data)

    ref = worker.artifact_ref(ArtifactKind.GLB, rel, validation={"watertight": True})
    assert ref.kind == ArtifactKind.GLB
    assert ref.path == rel
    assert ref.sha256 == paths.sha256_file(target)
    assert ref.bytes_size == len(data)
    assert ref.validation == {"watertight": True}


def test_artifact_ref_rejects_outside_jail(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """Path di luar allowlist → PathViolation (diteruskan ke pemanggil)."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "worker_coder_1")
    with pytest.raises(paths.PathViolation):
        worker.artifact_ref(ArtifactKind.GLB, "state/mais.db")


async def test_record_artifacts_idempotent(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """INSERT OR REPLACE: panggil 2x dengan (task_id, kind) sama → 1 baris."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "worker_coder_1")
    rel = "workspace/assets/models/crate.glb"
    paths.atomic_write_bytes(paths.resolve_write(rel), b"payload glb")
    refs = [worker.artifact_ref(ArtifactKind.GLB, rel, validation={"ok": True})]

    n1 = await worker.record_artifacts("task_1", "mission_1", refs)
    n2 = await worker.record_artifacts("task_1", "mission_1", refs)

    assert n1 == 1
    assert n2 == 1
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=?", ("task_1",))
    assert len(rows) == 1
    assert rows[0]["mission_id"] == "mission_1"
    assert rows[0]["kind"] == "glb"
    assert rows[0]["sha256"] == refs[0].sha256
    assert json.loads(rows[0]["validation"]) == {"ok": True}

    kinds_berbeda = [
        worker.artifact_ref(ArtifactKind.GLB, rel),
        worker.artifact_ref(ArtifactKind.PNG, rel),
    ]
    assert await worker.record_artifacts("task_2", "mission_1", kinds_berbeda) == 2
    assert len(db.query_all("SELECT * FROM artifacts WHERE task_id=?", ("task_2",))) == 2
    assert await worker.record_artifacts("task_3", "mission_1", []) == 0


# --------------------------------------------------------------- run_task

async def test_run_task_not_implemented(
    settings: Settings, db: Database, events: EventsRepo, fake_nim: NimEngine
) -> None:
    """BaseWorker.run_task abstrak — subclass wajib meng-override."""
    worker = BaseWorker(WorkerContext(settings, db, events, fake_nim), "worker_coder_1")
    task = TaskAssign(
        node_id="node_x",
        node_type=NodeType.CODE,
        title="tugas contoh",
        acceptance_criteria=["lulus"],
        context_pack=ContextPack(mission_summary="m", node_brief="b"),
        runner=Runner.NETWORK,
    )
    with pytest.raises(NotImplementedError):
        await worker.run_task(task)
