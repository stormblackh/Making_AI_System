"""tests/unit/test_workers_chat.py — unit test worker lane chat (W3-a):
ResearchWorker, CoderWorker (sandbox pytest NYATA), AuditorWorker,
LibrarianWorker, SkillAuthorWorker.

Semua test OFFLINE: NIM via httpx.MockTransport + sleep_fn no-op; embedder
hashing (engine=None) agar semantic cache deterministik konten. Sandbox coder
menjalankan pytest sungguhan dalam subprocess terisolasi (pola sah W3-a).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

import core.paths as paths
from core.config_loader import Settings
from core.contracts import (
    Budget,
    ContextPack,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeType,
    Runner,
    SkillProposal,
    SkillProposalTrigger,
    TaskAssign,
)
from core.memory.embedder import Embedder
from core.nimmesh import NimEngine
from core.skills.registry import SkillRegistry
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.swarm.worker_base import WorkerContext
from core.swarm.workers.auditor import AuditorWorker
from core.swarm.workers.coder import CoderWorker
from core.swarm.workers.librarian import LibrarianWorker
from core.swarm.workers.research import ResearchWorker
from core.swarm.workers.skill_author import SkillAuthorWorker

# Peta node_type -> deliverable kind fixture (qa diaudit sebagai deliverable code).
_KIND_BY_NODE = {
    NodeType.RESEARCH: DeliverableKind.RESEARCH,
    NodeType.CODE: DeliverableKind.CODE,
    NodeType.QA: DeliverableKind.CODE,
}


# --------------------------------------------------------------- helpers HTTP


def build_sse(content: str) -> str:
    """Balasan SSE chat-completion ala NIM (replika file-lokal, lihat conftest)."""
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
    """Embeddings deterministik dim 64 (tidak dipakai: embedder hashing disuntik)."""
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


def _sse_response(content: str) -> httpx.Response:
    return httpx.Response(
        200, text=build_sse(content), headers={"content-type": "text/event-stream"}
    )


def text_handler(content: str, counter: dict[str, int] | None = None) -> Any:
    """Handler chat dengan konten tetap (embeddings diteruskan)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return embeddings_ok(request)
        if counter is not None:
            counter["chat"] += 1
        return _sse_response(content)

    return _handler


def json_handler(payload: Any, counter: dict[str, int] | None = None) -> Any:
    """Handler chat yang memuntahkan satu objek JSON (untuk StructuredOutput)."""
    return text_handler(json.dumps(payload), counter)


def seq_chat(contents: list[str]) -> Any:
    """Handler chat berurutan: panggilan ke-n memuat contents[n] (terakhir diulang)."""

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return embeddings_ok(request)
        idx = seq_chat.n  # type: ignore[attr-defined]
        seq_chat.n = idx + 1  # type: ignore[attr-defined]
        content = contents[min(idx, len(contents) - 1)]
        return _sse_response(content)

    seq_chat.n = 0  # type: ignore[attr-defined]
    return _handler


def queued_handler(contents: list[str]) -> Any:
    """Handler antrean: panggilan chat ke-N memuat contents[N] (lalu 'ok')."""
    remaining = list(contents)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return embeddings_ok(request)
        content = remaining.pop(0) if remaining else "ok"
        return _sse_response(content)

    return _handler


# --------------------------------------------------------------- helpers DAG


def make_mission_node(
    dag: DagRepo, node_type: NodeType, title: str, acceptance: list[str]
) -> tuple[str, str]:
    """Misi + satu node (state pending) -> (mission_id, node_id)."""
    raw = f"misi uji worker: {title}"
    spec = MissionSpec(
        mission_id="disinkronkan_repo",
        goal_verbatim=raw,
        deliverables=[
            Deliverable(kind=_KIND_BY_NODE[node_type], acceptance=acceptance or ["selesai"])
        ],
        budget=Budget(tokens=10_000, wall_clock_s=600, disk_mb=100),
    )
    mission_id = dag.create_mission(raw, spec, 10_000, "session_test")
    node_id = dag.create_node(mission_id, node_type, title, acceptance, EstCost())
    return mission_id, node_id


def make_task(
    node_id: str,
    node_type: NodeType,
    title: str,
    acceptance: list[str],
    *,
    node_brief: str = "",
    attempt: int = 1,
) -> TaskAssign:
    """TaskAssign ringkas (ContextPack minimal, runner network)."""
    return TaskAssign(
        node_id=node_id,
        node_type=node_type,
        title=title,
        acceptance_criteria=acceptance,
        context_pack=ContextPack(
            mission_summary="ringkasan misi uji worker chat",
            node_brief=node_brief or (f"{title}\nAcceptance:\n- " + "\n- ".join(acceptance)),
        ),
        runner=Runner.NETWORK,
        attempt=attempt,
    )


def make_ctx(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    engine: NimEngine,
    **components: Any,
) -> WorkerContext:
    """WorkerContext dengan embedder hashing (offline, vektor konten-based)."""
    return WorkerContext(
        settings, db, events, engine, embedder=Embedder(settings, engine=None), **components
    )


class MatcherKosong:
    """Matcher palsu: tidak pernah mengembalikan skill (dedup tak pernah tolak)."""

    async def match(self, *_args: Any, **_kw: Any) -> list[tuple[str, float]]:
        return []


# --------------------------------------------------------------- 1. research


async def test_research_worker_report_claims_artifact_episodic(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Riset -> report.md di jail + claims + artifact md_report + episode."""
    summary = "# Riset FizzBuzz\n\nFizzBuzz soal klasik penyaring wawancara.\n"
    payload = {
        "summary_md": summary,
        "claims": [
            {
                "text": "FizzBuzz memakai kelipatan 3 dan 5",
                "url": "https://example.com/fizzbuzz",
                "verified": True,
            },
            {"text": "Dipakai untuk menyaring kandidat", "url": None, "verified": False},
        ],
    }
    counter = {"chat": 0}
    engine = make_engine(settings, db, json_handler(payload, counter), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    mission_id, node_id = make_mission_node(
        dag, NodeType.RESEARCH, "Riset singkat fizzbuzz", ["laporan markdown"]
    )
    worker = ResearchWorker(ctx)
    assert worker.KIND == "research"
    assert worker.agent_id == "worker_research_1"
    assert ResearchWorker.make(ctx, 2).agent_id == "worker_research_2"

    task = make_task(
        node_id, NodeType.RESEARCH, "Riset singkat fizzbuzz", ["laporan markdown"]
    )
    result = await worker.run_task(task)

    assert result.ok is True
    assert result.node_id == node_id
    assert result.attempt == 1
    assert result.output == summary
    assert result.self_report_quality == 3
    assert counter["chat"] == 1
    assert result.claims is not None and len(result.claims) == 2
    assert result.claims[0].verified is True
    assert result.claims[0].url == "https://example.com/fizzbuzz"
    assert result.claims[1].url is None

    report = paths.resolve_read(f"workspace/code/{node_id}/report.md")
    assert report.read_text(encoding="utf-8") == summary

    assert len(result.artifacts) == 1
    assert result.artifacts[0].kind.value == "md_report"
    art = db.query_one("SELECT * FROM artifacts WHERE task_id=?", (node_id,))
    assert art is not None
    assert art["kind"] == "md_report"
    assert art["mission_id"] == mission_id
    assert art["sha256"] == paths.sha256_file(report)

    ep = db.query_one("SELECT * FROM memory_episodes WHERE task_id=?", (node_id,))
    assert ep is not None
    assert ep["kind"] == "episodic" and ep["mission_id"] == mission_id

    # E-API-05: llm_calls tidak pernah memuat task_id (baris antrean transien).
    calls = db.query_all("SELECT task_id, mission_id FROM llm_calls")
    assert calls and all(row["task_id"] is None for row in calls)
    assert all(row["mission_id"] == mission_id for row in calls)


# --------------------------------------------------------------- 2-4. coder

FIZZBUZZ_PY = '''\
def fizzbuzz(n: int) -> str:
    """FizzBuzz klasik."""
    if n % 15 == 0:
        return "FizzBuzz"
    if n % 3 == 0:
        return "Fizz"
    if n % 5 == 0:
        return "Buzz"
    return str(n)
'''
TEST_FIZZBUZZ_PY = '''\
from fizzbuzz import fizzbuzz


def test_fizz():
    assert fizzbuzz(3) == "Fizz"


def test_buzz():
    assert fizzbuzz(5) == "Buzz"


def test_fizzbuzz15():
    assert fizzbuzz(15) == "FizzBuzz"


def test_plain():
    assert fizzbuzz(7) == "7"
'''


def _code_plan(files: list[dict], tests: list[dict]) -> str:
    return json.dumps({"files": files, "test_files": tests, "notes": "implementasi ringkas"})


async def test_coder_worker_sukses_sandbox_pytest(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Kode + test nyata lulus pytest sandbox -> ok True + artifact code_patch."""
    plan = _code_plan(
        [{"path": "fizzbuzz.py", "content": FIZZBUZZ_PY, "language": "python"}],
        [{"path": "test_fizzbuzz.py", "content": TEST_FIZZBUZZ_PY, "language": "python"}],
    )
    engine = make_engine(settings, db, text_handler(plan), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    mission_id, node_id = make_mission_node(
        dag, NodeType.CODE, "Implementasikan fizzbuzz", ["lulus pytest"]
    )
    worker = CoderWorker(ctx)
    assert worker.KIND == "code"
    assert CoderWorker.make(ctx, 2).agent_id == "worker_coder_2"

    result = await worker.run_task(
        make_task(node_id, NodeType.CODE, "Implementasikan fizzbuzz", ["lulus pytest"])
    )

    assert result.ok is True, result.output
    assert "exit 0" in (result.output or "")
    base = paths.resolve_read(f"workspace/code/{node_id}")
    assert (base / "fizzbuzz.py").read_text(encoding="utf-8") == FIZZBUZZ_PY
    assert (base / "test_fizzbuzz.py").read_text(encoding="utf-8") == TEST_FIZZBUZZ_PY

    # 2 ref code_patch dibawa di TaskResult; DB idempoten per (task_id, kind).
    assert len(result.artifacts) == 2
    assert all(ref.kind.value == "code_patch" for ref in result.artifacts)
    rows = db.query_all("SELECT * FROM artifacts WHERE task_id=?", (node_id,))
    assert rows and all(row["kind"] == "code_patch" for row in rows)
    assert all(row["mission_id"] == mission_id for row in rows)

    ep = db.query_one("SELECT * FROM memory_episodes WHERE task_id=?", (node_id,))
    assert ep is not None

    calls = db.query_all("SELECT task_id FROM llm_calls")
    assert calls and all(row["task_id"] is None for row in calls)


async def test_coder_worker_test_gagal_e_loc_02(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """Test pasti gagal -> ok False, output E-LOC-02 + stderr untuk requeue."""
    plan = _code_plan(
        [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
        [{"path": "test_calc.py", "content": "def test_wajib_gagal():\n    assert 1 == 2\n"}],
    )
    engine = make_engine(settings, db, text_handler(plan), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    _mission, node_id = make_mission_node(
        dag, NodeType.CODE, "Kode gagal test", ["lulus pytest"]
    )
    result = await CoderWorker(ctx).run_task(
        make_task(node_id, NodeType.CODE, "Kode gagal test", ["lulus pytest"])
    )

    assert result.ok is False
    assert result.output is not None
    assert result.output.startswith("E-LOC-02")
    assert "assert 1 == 2" in result.output  # stderr tail = konteks requeue
    assert len(result.output) <= 1500
    # file tetap tertulis (verifikasi terjadi setelah penulisan), tanpa artifact
    assert (paths.resolve_read(f"workspace/code/{node_id}/calc.py")).is_file()
    assert db.query_one("SELECT * FROM artifacts WHERE task_id=?", (node_id,)) is None


async def test_coder_worker_path_jahat_e_sw_03(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    fake_keys: list[str],
    tmp_root: Path,
) -> None:
    """Path absolut/traversal dari model -> E-SW-03 + event security, tanpa file."""
    plan_abs = _code_plan(
        [{"path": "/etc/passwd", "content": "root:x:0:0\n"}],
        [{"path": "test_x.py", "content": "def test_ok():\n    assert True\n"}],
    )
    plan_trav = _code_plan(
        [{"path": "../../evil.py", "content": "print('jangan ditulis')\n"}],
        [{"path": "test_y.py", "content": "def test_ok():\n    assert True\n"}],
    )
    engine = make_engine(
        settings, db, queued_handler([plan_abs, plan_trav]), fake_keys
    )
    ctx = make_ctx(settings, db, events, engine)
    dag = DagRepo(db)
    _m1, node_abs = make_mission_node(dag, NodeType.CODE, "Rencana path absolut", [])
    _m2, node_trav = make_mission_node(dag, NodeType.CODE, "Rencana traversal", [])

    worker = CoderWorker(ctx)
    res_abs = await worker.run_task(
        make_task(node_abs, NodeType.CODE, "Rencana path absolut", [])
    )
    res_trav = await worker.run_task(
        make_task(node_trav, NodeType.CODE, "Rencana traversal", [], attempt=2)
    )

    for res in (res_abs, res_trav):
        assert res.ok is False
        assert res.output is not None and res.output.startswith("E-SW-03")
    # event path_violation severity security tercatat untuk kedua percobaan
    violations = events.recent(kind="path_violation", severity="security")
    assert len(violations) >= 2
    # tidak ada file tertulis di luar/ke dalam jail untuk kedua node
    assert not (tmp_root / "workspace" / "code" / node_abs).exists()
    assert not (tmp_root / "workspace" / "code" / node_trav).exists()
    assert db.query_one("SELECT * FROM artifacts WHERE task_id=?", (node_abs,)) is None


# --------------------------------------------------------------- 5. auditor


async def test_auditor_worker_verdict_pass(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """AuditVerdict pass -> ok True + rubric; dipetakan ke kontrak Verdict."""
    payload = {
        "decision": "pass",
        "rubric": {"correctness": 3, "tests": 3, "style": 2, "docs": 2},
        "critique": "Implementasi benar, test deterministik, docs ringkas.",
        "evidence": ["test_fizzbuzz.py lulus", "sandbox exit 0"],
    }
    engine = make_engine(settings, db, json_handler(payload), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    _mission, node_id = make_mission_node(
        dag, NodeType.QA, "Audit kode fizzbuzz", ["kode benar"]
    )
    worker = AuditorWorker(ctx)
    assert worker.KIND == "qa"
    assert worker.agent_id == "head_qa_sre"

    brief = "Hasil worker:\n```python\n" + FIZZBUZZ_PY + "```\nsandbox exit 0, 4 test lulus."
    result = await worker.run_task(
        make_task(node_id, NodeType.QA, "Audit kode fizzbuzz", ["kode benar"], node_brief=brief)
    )

    assert result.ok is True
    data = json.loads(result.output or "")
    assert data["node_id"] == node_id
    assert data["decision"] == "pass"
    assert data["rubric"] == payload["rubric"]
    assert data["debate_depth"] == 0
    assert result.self_report_quality == 10
    # critic tidak menulis file/artefak
    assert result.artifacts == []
    ep = db.query_one("SELECT * FROM memory_episodes WHERE task_id=?", (node_id,))
    assert ep is not None and ep["kind"] == "episodic"


async def test_auditor_worker_verdict_fail(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """AuditVerdict fail -> ok False (pool menentukan rework/requeue)."""
    payload = {
        "decision": "fail",
        "rubric": {"correctness": 0, "tests": 1, "style": 1, "docs": 0},
        "critique": "Fungsi salah: add mengembalikan pengurangan.",
        "evidence": ["test_calc.py gagal: assert -1 == 3"],
    }
    engine = make_engine(settings, db, json_handler(payload), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    _mission, node_id = make_mission_node(
        dag, NodeType.QA, "Audit kode calc", ["kode benar"]
    )
    result = await AuditorWorker(ctx).run_task(
        make_task(
            node_id,
            NodeType.QA,
            "Audit kode calc",
            ["kode benar"],
            node_brief="Hasil worker: def add(a, b): return a - b",
        )
    )

    assert result.ok is False
    data = json.loads(result.output or "")
    assert data["decision"] == "fail"
    assert result.self_report_quality == 2
    # verdict fail tidak menulis memori episodik sukses
    assert db.query_one("SELECT * FROM memory_episodes WHERE task_id=?", (node_id,)) is None


# --------------------------------------------------------------- 6. librarian


async def test_librarian_worker_arsip_audit_laporan(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    fake_nim: NimEngine,
    tmp_root: Path,
) -> None:
    """Decay job mengarsipkan episode tua; laporan tertulis; output ringkas."""
    ctx = make_ctx(settings, db, events, fake_nim)
    old_ts = (
        (datetime.now(UTC) - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3]
        + "Z"
    )
    for i in (1, 2):
        db.execute(
            "INSERT INTO memory_episodes"
            "(id, kind, title, content, success, use_count, decay_score, created_at,"
            " archived) VALUES(?,?,?,?,?,0,1.0,?,0)",
            (f"mem_tua_{i}", "episodic", f"episode tua {i}", "konten tua", 0, old_ts),
        )
    fresh_id = await ctx.episodic.write(
        kind="episodic", title="episode muda", content="konten muda", success=90
    )

    worker = LibrarianWorker(ctx)
    assert worker.KIND == "librarian"
    result = await worker.run_task(
        make_task("node_librarian_1", NodeType.QA, "Perawatan memori", [])
    )

    assert result.ok is True
    assert "archived=2" in (result.output or "")
    assert "audit=" in (result.output or "")
    for i in (1, 2):
        row = db.query_one("SELECT archived FROM memory_episodes WHERE id=?", (f"mem_tua_{i}",))
        assert row is not None and row["archived"] == 1
    fresh = db.query_one("SELECT archived FROM memory_episodes WHERE id=?", (fresh_id,))
    assert fresh is not None and fresh["archived"] == 0

    report = tmp_root / "workspace" / "temp" / "librarian_node_librarian_1.md"
    assert report.is_file()
    assert "E-MEM-01" in report.read_text(encoding="utf-8")


# --------------------------------------------------------------- 7. skill_author

GOOD_BODY = (
    "SOP fizzbuzz terbukti: tulis fungsi fizzbuzz(n) yang mengembalikan "
    "'Fizz' untuk kelipatan 3, 'Buzz' untuk kelipatan 5, 'FizzBuzz' untuk "
    "kelipatan 15, selain itu str(n). Sertakan test pytest deterministik "
    "untuk 3, 5, 15, dan 7. Jalankan verifikasi lewat sandbox pytest "
    "(exit 0 wajib), catat artifact code_patch, lalu tulis laporan singkat."
)


def _proposal_json(name: str, body: str) -> str:
    proposal = SkillProposal(
        trigger=SkillProposalTrigger.PROCEDURE_REPEAT,
        draft_name=name,
        draft_body_md=body,
        node_type="code",
    )
    return proposal.model_dump_json()


async def test_skill_author_worker_draft_ke_aktif_dan_duplikat(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    fake_keys: list[str],
    tmp_root: Path,
) -> None:
    """Proposal valid -> draft -> smoke PASS -> active; duplikat -> rejected ok."""
    engine = make_engine(settings, db, text_handler("PASS"), fake_keys)
    registry = SkillRegistry(settings, db)
    ctx = make_ctx(settings, db, events, engine, registry=registry, matcher=MatcherKosong())

    dag = DagRepo(db)
    mission_id, node_id = make_mission_node(
        dag, NodeType.CODE, "Angkat skill fizzbuzz", ["skill baru terdaftar"]
    )
    worker = SkillAuthorWorker(ctx)
    assert worker.KIND == "skill_author"

    brief = _proposal_json("fizzbuzz-standard-operating", GOOD_BODY)
    task = make_task(
        node_id, NodeType.CODE, "Angkat skill fizzbuzz", ["skill baru terdaftar"],
        node_brief=brief,
    )
    result = await worker.run_task(task)

    assert result.ok is True, result.output
    data = json.loads(result.output or "")
    assert data["status"] == "active"
    assert data["name"] == "fizzbuzz-standard-operating"
    assert data["smoke"] == "pass"
    skill_md = tmp_root / "skills" / "_auto" / "fizzbuzz-standard-operating" / "SKILL.md"
    assert skill_md.is_file()
    assert registry.get("fizzbuzz-standard-operating")["status"] == "active"
    assert events.recent(kind="skill_activated")

    # mini-regress: lane control + TANPA task_id (E-API-05)
    calls = db.query_all("SELECT task_id, mission_id FROM llm_calls")
    assert calls and all(row["task_id"] is None for row in calls)
    assert all(row["mission_id"] == mission_id for row in calls)

    # proposal duplikat -> rejected, TaskResult TETAP ok (idempoten, tak requeue)
    result2 = await worker.run_task(
        make_task(
            node_id, NodeType.CODE, "Angkat skill fizzbuzz", ["skill baru terdaftar"],
            node_brief=brief, attempt=2,
        )
    )
    assert result2.ok is True
    data2 = json.loads(result2.output or "")
    assert data2["status"] == "rejected"
    assert "sudah terdaftar" in data2["reason"]
    # file skill tidak diduplikasi
    assert len(list((tmp_root / "skills" / "_auto").glob("*/SKILL.md"))) == 1


async def test_skill_author_worker_teks_bebas_dibungkus(
    settings: Settings,
    db: Database,
    events: EventsRepo,
    fake_keys: list[str],
    tmp_root: Path,
) -> None:
    """node_brief teks bebas -> proposal prompt_pattern (slug dari judul)."""
    brief = "Prosedur terbukti: " + ("langkah deploy ulang divalidasi; " * 25)
    engine = make_engine(settings, db, text_handler("PASS"), fake_keys)
    registry = SkillRegistry(settings, db)
    ctx = make_ctx(settings, db, events, engine, registry=registry, matcher=MatcherKosong())

    dag = DagRepo(db)
    _mission, node_id = make_mission_node(
        dag, NodeType.CODE, "SOP Deploy Video Berulang", ["skill dari teks"]
    )
    result = await SkillAuthorWorker(ctx).run_task(
        make_task(
            node_id, NodeType.CODE, "SOP Deploy Video Berulang", ["skill dari teks"],
            node_brief=brief,
        )
    )

    assert result.ok is True, result.output
    data = json.loads(result.output or "")
    assert data["status"] == "active"
    assert data["name"] == "sop-deploy-video-berulang"
    assert (tmp_root / "skills" / "_auto" / "sop-deploy-video-berulang" / "SKILL.md").is_file()


# ------------------------------------------------------------- w6 reflexion


async def test_coder_reflexion_pulih_dari_kegagalan_sandbox(
    settings: Settings, db: Database, events: EventsRepo, fake_keys: list[str]
) -> None:
    """w6: ronde-1 gagal pytest -> kritik-diri -> ronde-2 KORREKSI lulus.

    Tanpa reflexion (gate off), misi ini akan E-LOC-02 + requeue pool;
    dengan reflexion, perbaikan terjadi DI DALAM worker (hemat siklus).
    """
    settings.ensembles.enabled = True
    settings.ensembles.coder_reflexion_passes = 1
    test_calc = "from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
    bad = _code_plan(
        [{"path": "calc.py", "content": "def add(a, b):\n    return a - b\n"}],
        [{"path": "test_calc.py", "content": test_calc}],
    )
    good = _code_plan(
        [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}],
        [{"path": "test_calc.py", "content": test_calc}],
    )
    engine = make_engine(settings, db, seq_chat([bad, good]), fake_keys)
    ctx = make_ctx(settings, db, events, engine)

    dag = DagRepo(db)
    _mission, node_id = make_mission_node(
        dag, NodeType.CODE, "Reflexion calc", ["lulus pytest"]
    )
    result = await CoderWorker(ctx).run_task(
        make_task(node_id, NodeType.CODE, "Reflexion calc", ["lulus pytest"])
    )

    assert result.ok is True, result.output
    assert "exit 0" in (result.output or "")
    # File final = versi KORREKSI (a + b), bukan versi gagal (a - b).
    assert (paths.resolve_read(f"workspace/code/{node_id}/calc.py")).read_text(
        encoding="utf-8"
    ).strip() == "def add(a, b):\n    return a + b"
    # Event reflexion tercatat tepat sekali (ronde-1 gagal).
    rows = events.recent(kind="coder_reflexion")
    assert len(rows) == 1
    assert json.loads(rows[0]["payload"])["node_id"] == node_id
