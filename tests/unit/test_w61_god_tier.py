"""Unit test w6.1 — complexity routing + MoA riset + konsensus auditor + eval.

Cakupan:
  - migrasi 003: kolom missions.complexity tersimpan + dibaca worker;
  - BaseWorker.mission_complexity: NULL/unknown -> medium (gagal-aman);
  - ensemble_policy: gate off -> minimal; hard -> n_samples >= 2 + moa;
  - auditor: misi hard -> self-consistency + event auditor_consensus;
  - research: misi hard + moa -> mixture_of_agents_structured + event research_moa;
  - coder: misi hard -> best-of-N lintas chain, kandidat pertama yang lulus
    sandbox dipakai (kandidat buruk dilewati);
  - tools/eval.py: ekstraksi JAWABAN + akurasi mode single/sc offline.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.config_loader import Settings
from core.contracts import NodeType
from core.nimmesh import NimEngine
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.swarm.worker_base import WorkerContext
from core.swarm.workers.auditor import AuditorWorker
from core.swarm.workers.coder import CoderWorker
from core.swarm.workers.research import ResearchWorker
from tests.conftest import build_sse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.eval import EVAL_SET, _norm, extract_answer  # noqa: E402

# ------------------------------------------------------------------ helpers


def _sse(content: str) -> httpx.Response:
    return httpx.Response(
        200, text=build_sse(content), headers={"content-type": "text/event-stream"}
    )


def _fenced(obj: dict[str, Any]) -> str:
    return f"```json\n{json.dumps(obj)}\n```"


def _make_mission(
    db: Database, complexity: str | None, node_type: NodeType, title: str
) -> tuple[str, str]:
    """Misi + 1 node dengan kolom complexity (migrasi 003)."""
    dag = DagRepo(db)
    from core.contracts import Budget, Deliverable, DeliverableKind, EstCost, MissionSpec

    kind = (
        DeliverableKind.CODE
        if node_type == NodeType.CODE
        else DeliverableKind.RESEARCH
    )
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim=f"misi {title}",
        deliverables=[Deliverable(kind=kind, acceptance=["selesai"])],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    mission_id = dag.create_mission(
        f"misi {title}", spec, 10_000, "sess_test", complexity=complexity
    )
    node_id = dag.create_node(mission_id, node_type, title, ["selesai"], EstCost())
    return mission_id, node_id


def _worker_ctx(
    settings: Settings, db: Database, events: EventsRepo, handler: Any
) -> WorkerContext:
    engine = NimEngine(
        settings,
        db,
        transport=httpx.MockTransport(handler),
        sleep_fn=_no_sleep,
        keys=["k1", "k2", "k3"],
    )
    from core.memory.embedder import Embedder

    return WorkerContext(
        settings, db, events, engine, embedder=Embedder(settings, engine=None)
    )


async def _no_sleep(_seconds: float) -> None:
    """Sleep no-op supaya test cepat."""
    return None


# ------------------------------------------------------- migrasi 003


async def test_mission_complexity_tersimpan_dan_dibaca(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Kolom complexity (migrasi 003) tersimpan; worker membacanya."""
    from core.swarm.workers.research import ResearchWorker

    mission_id, node_id = _make_mission(db, "hard", NodeType.RESEARCH, "Riset")
    ctx = _worker_ctx(settings, db, events, _ignore_handler())
    worker = ResearchWorker(ctx)
    assert await worker.mission_complexity(mission_id) == "hard"
    # NULL (pra-w6) -> medium
    mission2, _node2 = _make_mission(db, None, NodeType.CODE, "Kode lama")
    assert await worker.mission_complexity(mission2) == "medium"
    # id asing -> medium (gagal-aman)
    assert await worker.mission_complexity("mission_tidak_ada") == "medium"


def _ignore_handler() -> Any:
    """Handler yang menjawab generik (tidak dipakai di test tsb)."""
    return lambda request: _sse("ok")


# ------------------------------------------------------- ensemble policy


async def test_ensemble_policy_per_kompleksitas(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """hard -> n_samples >= 2 + moa; gate off -> minimal (pra-w6)."""
    from core.swarm.workers.research import ResearchWorker

    mission_hard, _ = _make_mission(db, "hard", NodeType.RESEARCH, "hard")
    mission_easy, _ = _make_mission(db, "easy", NodeType.RESEARCH, "easy")
    ctx = _worker_ctx(settings, db, events, _ignore_handler())
    worker = ResearchWorker(ctx)

    hard = await worker.ensemble_policy(mission_hard)
    assert int(hard.get("n_samples", 1)) >= 2
    assert hard.get("moa") is True
    easy = await worker.ensemble_policy(mission_easy)
    assert int(easy.get("n_samples", 1)) == 1
    assert easy.get("moa") is False

    settings.ensembles.enabled = False  # gate off -> perilaku pra-w6
    off = await worker.ensemble_policy(mission_hard)
    assert off == {"n_samples": 1, "debate": False, "moa": False}


# ------------------------------------------------------- auditor consensus


async def test_auditor_konsensus_misi_hard(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi hard -> n sampel verdict divote; event auditor_consensus tercatat."""
    settings.ensembles.policy["hard"] = settings.ensembles.policy["hard"].model_copy(
        update={"n_samples": 3}
    )
    verdict = _fenced(
        {
            "decision": "pass",
            "rubric": {"correctness": 3, "tests": 3, "style": 2, "docs": 2},
            "critique": "ok",
            "evidence": ["pytest exit 0"],
        }
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse(verdict)

    _mission, node_id = _make_mission(db, "hard", NodeType.QA, "Audit keras")
    ctx = _worker_ctx(settings, db, events, handler)
    worker = AuditorWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.QA, "Audit keras", ["pytest lulus"])
    )
    assert result.ok is True
    assert len(seen) == 3  # n_samples = 3 sampel verdict
    rows = events.recent(kind="auditor_consensus")
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload"])
    assert payload["n"] == 3 and payload["votes"] == 3  # mayoritas bulat


async def test_auditor_single_misi_medium(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi medium -> 1 sampel (jalur pra-w6), tanpa event konsensus."""
    verdict = _fenced(
        {"decision": "pass", "rubric": {"correctness": 3}, "critique": "", "evidence": []}
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse(verdict)

    _mission, node_id = _make_mission(db, "medium", NodeType.QA, "Audit biasa")
    ctx = _worker_ctx(settings, db, events, handler)
    worker = AuditorWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.QA, "Audit biasa", ["pytest lulus"])
    )
    assert result.ok is True
    assert len(seen) == 1
    assert events.recent(kind="auditor_consensus") == []


# ------------------------------------------------------- research MoA


async def test_research_moa_misi_hard(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi hard -> layer-1 3 model + synthesizer merge; event research_moa."""
    report = {
        "summary_md": "# Laporan\n\ninti riset.",
        "claims": [{"text": "klaim A", "url": None, "verified": True}],
    }
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse(_fenced(report))

    _mission, node_id = _make_mission(db, "hard", NodeType.RESEARCH, "Riset keras")
    ctx = _worker_ctx(settings, db, events, handler)
    worker = ResearchWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.RESEARCH, "Riset keras", ["laporan lengkap"])
    )
    assert result.ok is True, result.output
    # 3 layer-1 + 1 synthesizer (merge) = 4 panggilan.
    assert len(seen) == 4
    merge_prompt = seen[-1]["messages"][-1]["content"]
    assert "DRAF" in merge_prompt  # synthesizer menerima draf layer-1
    rows = events.recent(kind="research_moa")
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"])["models"] == 3


async def test_research_single_misi_medium(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi medium -> 1 panggilan (jalur pra-w6), tanpa event MoA."""
    report = {"summary_md": "# Laporan\n", "claims": []}
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _sse(_fenced(report))

    _mission, node_id = _make_mission(db, "medium", NodeType.RESEARCH, "Riset biasa")
    ctx = _worker_ctx(settings, db, events, handler)
    worker = ResearchWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.RESEARCH, "Riset biasa", ["laporan"])
    )
    assert result.ok is True
    assert len(seen) == 1
    assert events.recent(kind="research_moa") == []


# ------------------------------------------------------- coder best-of-N


async def test_coder_best_of_n_misi_hard(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi hard: kandidat-1 (bug) gagal sandbox -> kandidat-2 (beda model) lulus."""
    settings.ensembles.policy["hard"] = settings.ensembles.policy["hard"].model_copy(
        update={"n_samples": 2}
    )
    bad = _fenced(
        {
            "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}],
            "test_files": [
                {
                    "path": "test_calc.py",
                    "content": (
                        "from calc import add\n\n"
                        "def test_add():\n    assert add(1, 2) == 3\n"
                    ),
                }
            ],
            "notes": "bug",
        }
    )
    good = _fenced(
        {
            "files": [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
            "test_files": [
                {
                    "path": "test_calc.py",
                    "content": (
                        "from calc import add\n\n"
                        "def test_add():\n    assert add(1, 2) == 3\n"
                    ),
                }
            ],
            "notes": "benar",
        }
    )
    responses = [bad, good]

    def handler(request: httpx.Request) -> httpx.Response:
        content = responses.pop(0) if responses else good
        return _sse(content)

    _mission, node_id = _make_mission(db, "hard", NodeType.CODE, "Best of N")
    ctx = _worker_ctx(settings, db, events, handler)
    worker = CoderWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.CODE, "Best of N", ["lulus pytest"])
    )
    assert result.ok is True, result.output
    assert "exit 0" in (result.output or "")
    import core.paths as paths

    calc = paths.resolve_read(f"workspace/code/{node_id}/calc.py").read_text(
        encoding="utf-8"
    )
    assert "a + b" in calc  # kandidat KEDUA (model beda) yang lulus sandbox


# ------------------------------------------------------- eval harness


def test_eval_extract_answer() -> None:
    """Ekstraksi penanda JAWABAN: ambil kemunculan TERAKHIR."""
    text = "langkah... JAWABAN: 41\n catatan JAWABAN: 42"
    assert extract_answer(text) == "42"
    assert extract_answer("tanpa penanda") is None
    assert _norm("48.000") == _norm("48000") == _norm(" 48000 ")


@pytest.mark.parametrize("mode", ["single", "sc"])
async def test_eval_mode_offline(
    settings: Settings, db: Database, events: EventsRepo, mode: str
) -> None:
    """Mode single/sc berjalan offline; akurasi dihitung benar dari mock."""
    from tools.eval import ModeResult, run_mode

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body.get("stream") is not None:  # chat
            if mode == "single":
                return _sse("pengerjaan...\nJAWABAN: 42")
            return _sse(_fenced({"jawaban": "42"}))
        return _sse(_fenced({"jawaban": "42"}))

    engine = NimEngine(
        settings,
        db,
        transport=httpx.MockTransport(handler),
        sleep_fn=_no_sleep,
        keys=["k1", "k2", "k3"],
    )
    items = [dict(EVAL_SET[3])]  # soal pola barisan, jawaban "42"
    result: ModeResult = await run_mode(mode, items, settings, engine, db)
    assert result.total == 1
    assert result.correct == 1  # mock membalas 42 = benar
    assert result.calls == (1 if mode == "single" else 3)


# --------------------------------------------------------------- util


def _task(
    node_id: str, node_type: NodeType, title: str, acceptance: list[str]
) -> Any:
    """TaskAssign ringkas (pola make_task test lain, tanpa impor berulang)."""
    from core.contracts import ContextPack, Runner, TaskAssign

    return TaskAssign(
        node_id=node_id,
        node_type=node_type,
        title=title,
        acceptance_criteria=acceptance,
        context_pack=ContextPack(
            mission_summary="ringkasan",
            node_brief=f"{title}\nAcceptance:\n- " + "\n- ".join(acceptance),
        ),
        runner=Runner.NETWORK,
        attempt=1,
    )


# ------------------------------------------------------- w6.2 eskalasi adaptif


async def test_ensemble_escalation_attempt_menaikkan_n_samples(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """attempt 2/3 menambah sampel (cap 4); event ensemble_escalated tercatat."""
    from core.swarm.workers.research import ResearchWorker

    mission_easy, _ = _make_mission(db, "easy", NodeType.RESEARCH, "eskalasi")
    ctx = _worker_ctx(settings, db, events, _ignore_handler())
    worker = ResearchWorker(ctx)

    base = await worker.ensemble_policy(mission_easy, attempt=1)
    assert int(base["n_samples"]) == 1  # easy: tanpa eskalasi

    a2 = await worker.ensemble_policy(mission_easy, attempt=2)
    a3 = await worker.ensemble_policy(mission_easy, attempt=3)
    a9 = await worker.ensemble_policy(mission_easy, attempt=9)  # di atas cap
    assert (int(a2["n_samples"]), int(a3["n_samples"])) == (2, 3)
    assert int(a9["n_samples"]) == 4  # ESCALATION_SAMPLE_CAP
    rows = events.recent(kind="ensemble_escalated")
    assert len(rows) == 3  # a2, a3, a9 — masing-masing satu event
    # recent() mengembalikan TERBARU dulu -> event pertama (attempt 2) ada di akhir.
    first = json.loads(rows[-1]["payload"])
    assert first["attempt"] == 2 and first["n_samples"] == 2


async def test_ensemble_escalation_hard_lebih_agresif(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi hard (base 2) + attempt 3 -> 4 (base+2, tepat di cap)."""
    from core.swarm.workers.research import ResearchWorker

    mission_hard, _ = _make_mission(db, "hard", NodeType.RESEARCH, "hard retry")
    ctx = _worker_ctx(settings, db, events, _ignore_handler())
    worker = ResearchWorker(ctx)
    policy = await worker.ensemble_policy(mission_hard, attempt=3)
    assert int(policy["n_samples"]) == 4
    assert policy["moa"] is True  # properti misi tetap terbawa


# ------------------------------------------------------- w6.2 vision consensus


async def test_vision_qa_konsensus_misi_hard(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Misi hard -> skor VLM via n sampel + event vision_consensus."""
    from core.swarm.workers.vision_qa import VisionQaWorker

    scores = _fenced(
        {"scores": {"silhouette": 4, "artifacts": 4, "readability": 4, "texture": 4},
         "notes": "proporsi baik"}
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return _sse("[]")
        seen.append(json.loads(request.content))
        return _sse(scores)

    _mission, node_id = _make_mission(db, "hard", NodeType.QA, "QA visual keras")
    # stub artifact glb tanpa render -> jalur mesh stats? Tidak: buat gambar png
    from PIL import Image

    import core.paths as paths

    png_rel = f"workspace/assets/images/vqa_{node_id[:8]}.png"
    target = paths.resolve_write(png_rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (8, 8), "#123456").save(target)
    await db.aexecute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256,"
        " bytes_size, validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (f"art_{node_id[:12]}", node_id, _mission, "png", png_rel,
         "x" * 8, 100, None, "2026-01-01T00:00:00Z"),
    )
    ctx = _worker_ctx(settings, db, events, handler)
    worker = VisionQaWorker(ctx)
    result = await worker.run_task(
        _task(node_id, NodeType.QA, "QA visual keras", ["render dinilai"])
    )
    # n_samples hard = 2 -> 2 panggilan VLM + event konsensus.
    assert len(seen) == 2
    rows = events.recent(kind="vision_consensus")
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"])["n"] == 2
    assert result.ok is True


# ------------------------------------------------------- w6.2 slug guard


def test_slug_nemoguard_terverifikasi(settings: Settings) -> None:
    """Slug guardrails memakai slug yang benar-benar ada di katalog (bukan fiksi)."""
    assert (
        settings.guardrails.nemoguard.model_id
        == "nvidia/llama-3.1-nemoguard-8b-content-safety"
    )
    # chain global tidak memuat slug fiksi lama

    yaml = (Path("config") / "swarm_config.yaml").read_text(encoding="utf-8")
    assert "nemoguard-jailbreak-detect" not in yaml
    assert "content-control" not in yaml
