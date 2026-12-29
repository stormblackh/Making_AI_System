"""tests/unit/test_e2e_mission.py — MISI FIZZBUZZ END-TO-END OFFLINE (W4-a).

Acceptance gabungan Fase 2+3 README: satu goal mentah melewati SELURUH pipa
MAIS NYATA — intake → clarify → GoT (3 cabang paralel) → vote → validasi →
emit DAG → dispatch → worker coder (menulis file + test) → sandbox pytest
SUNGGUHAN → critic auditor → node qa → misi completed → laporan harian.

Offline penuh: NIM diganti httpx.MockTransport dengan handler SSE STATEFUL
(antrean jawaban berurutan, 9 panggilan chat); embedder hashing disuntik ke
WorkerContext sehingga tidak ada panggilan API sungguhan.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

import core.paths as paths
from core.config_loader import Settings
from core.endurance_monitor import EnduranceMonitor
from core.main_entry import Runtime, cmd_plan, cmd_run
from core.memory.embedder import Embedder
from core.nimmesh import NimEngine
from core.orchestrator.orchestrator import Orchestrator
from core.state.dag_repo import DagRepo
from core.state.db import Database
from core.state.events_repo import EventsRepo
from core.state.queue_repo import QueueRepo
from core.swarm.pool import SwarmPool
from core.swarm.worker_base import WorkerContext
from tests.conftest import build_sse

RAW_GOAL = "tulis util CLI fizzbuzz + test pytest"

# Protokol LLM stateful: 12 panggilan chat — plan 9 (intake+clarify+complexity
# w6.1+3 GoT+3 hakim vote multi-judge w6) + run 3 (coder+audit critic+auditor qa).
N_CHAT_CALLS = 9 + 3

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


async def _no_sleep(_delay: float) -> None:
    """sleep_fn no-op — jitter gap engine dilewati tanpa menunggu."""


def _embeddings_ok(request: httpx.Request) -> httpx.Response:
    """Embeddings deterministik dim 64 (defensi: embedder tetap offline)."""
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


class StatefulNimHandler:
    """Handler SSE stateful: panggilan chat ke-N memuat jawaban antrean[N].

    Antrean habis → jawaban terakhir dipakai ulang (defensi repair-pass liar).
    """

    def __init__(self, responses: list[str]) -> None:
        self._remaining = list(responses)
        self._fallback = responses[-1]
        self.chat_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/embeddings"):
            return _embeddings_ok(request)
        self.chat_calls += 1
        content = self._remaining.pop(0) if self._remaining else self._fallback
        return httpx.Response(
            200,
            text=build_sse(content),
            headers={"content-type": "text/event-stream"},
        )


def _got_plan() -> dict[str, Any]:
    """Kandidat DAG 2 node: code (tanpa dependensi) → qa."""
    return {
        "nodes": [
            {
                "key": "code1",
                "node_type": "code",
                "title": "implementasi fizzbuzz",
                "acceptance": ["fizzbuzz benar untuk kelipatan 3/5/15 dan lainnya"],
                "est": {"tokens": 2000, "rpm": 10, "local_min": 0.0, "disk_mb": 1.0},
                "skill_refs": [],
            },
            {
                "key": "qa1",
                "node_type": "qa",
                "title": "audit hasil fizzbuzz",
                "acceptance": ["test pytest lulus"],
                "est": {"tokens": 1500, "rpm": 10, "local_min": 0.0, "disk_mb": 0.5},
                "skill_refs": [],
            },
        ],
        "edges": [["code1", "qa1"]],
        "rationale": "dua node cukup: tulis kode lalu audit",
    }


def build_responses() -> list[str]:
    """Antrean jawaban LLM berurutan mengikuti alur pipa plan + run."""
    intake = {
        "goal_verbatim": RAW_GOAL,
        "deliverables": [{"kind": "code", "acceptance": ["fizzbuzz benar"]}],
        "assumptions": [],
        "budget": {"tokens": 50000, "wall_clock_s": 3600, "disk_mb": 100},
        "constraints": [],
    }
    clarify = {"questions": []}  # langsung resolved (ronde-0)
    vote = {"chosen_index": 0, "critique": "ok", "merge_notes": ""}
    code_plan = {
        "files": [
            {"path": "fizzbuzz.py", "content": FIZZBUZZ_PY, "language": "python"}
        ],
        "test_files": [
            {"path": "test_fizzbuzz.py", "content": TEST_FIZZBUZZ_PY, "language": "python"}
        ],
        "notes": "fungsi fizzbuzz + test deterministik",
    }
    audit = {
        "decision": "pass",
        "rubric": {"correctness": 3, "tests": 3, "style": 2, "docs": 2},
        "critique": "",
        "evidence": ["sandbox pytest exit 0"],
    }
    got = json.dumps(_got_plan())  # 3 cabang GoT menerima kandidat sama
    complexity = {"complexity": "medium", "reason": "misi dua node sederhana"}
    # w6: vote multi-judge (3 hakim model beda) -> 3 respons vote berurutan;
    # w6.1: classify_complexity jalan SETELAH clarify (gate SSOT aktif).
    return [
        json.dumps(intake),
        json.dumps(clarify),
        json.dumps(complexity),
        got,
        got,
        got,
        json.dumps(vote),
        json.dumps(vote),
        json.dumps(vote),
        json.dumps(code_plan),
        json.dumps(audit),  # critic audit node code
        json.dumps(audit),  # eksekutor node qa (auditor; tanpa critic lanjutan)
    ]


# -------------------------------------------------------------------- skenario


async def test_misi_fizzbuzz_end_to_end(
    tmp_root: Path,
    settings: Settings,
    db: Database,
    events: EventsRepo,
    fake_keys: list[str],
    capsys: Any,
) -> None:
    """Plan → run penuh: completed, semua node passed, pytest nyata exit 0."""
    settings.nim.limits.gap_jitter = (0.0, 0.0)  # fast gap (pola fast_gap)
    handler = StatefulNimHandler(build_responses())
    engine = NimEngine(
        settings,
        db,
        transport=httpx.MockTransport(handler),
        sleep_fn=_no_sleep,
        keys=fake_keys,
    )
    # Embedder hashing: memori/cache/matcher tetap jalan tanpa HTTP NIM.
    ctx = WorkerContext(settings, db, events, engine, embedder=Embedder(settings, engine=None))
    orchestrator = Orchestrator(settings, db, events, engine)
    pool = SwarmPool(settings, db, events, engine, ctx=ctx)
    rt = Runtime(
        settings=settings,
        db=db,
        events=events,
        engine=engine,
        orchestrator=orchestrator,
        pool=pool,
        endurance=EnduranceMonitor(settings, db, events),
    )

    # ---- FASE PLAN: intake → clarify → GoT → vote → emit DAG → dispatch.
    outcome = await cmd_plan(rt, RAW_GOAL)

    mission_id = outcome.mission_id
    dag = DagRepo(db)
    assert outcome.node_count >= 2
    assert outcome.est_tokens > 0
    assert outcome.complexity == "medium"  # w6.1: classify via router (mock)
    assert dag.is_acyclic(mission_id)
    nodes = dag.nodes_by_mission(mission_id)
    assert [str(n["node_type"]) for n in nodes] == ["code", "qa"]
    # Node pertama tanpa dependensi → ready dan ter-enqueue ke lane worker_chat.
    assert str(nodes[0]["state"]) == "ready"
    assert str(nodes[1]["state"]) == "pending"
    assert QueueRepo(db).depth_by_lane().get("worker_chat") == 1
    # Memori sesi CLI ter-init untuk run_id baru.
    assert rt.session_memory is not None
    assert paths.resolve_read(f"{rt.session_memory.base}/session_state.md").is_file()
    assert events.recent(kind="mission_planned")

    # ---- FASE RUN: worker coder → sandbox pytest NYATA → critic → node qa.
    report = await cmd_run(rt, mission_id)

    assert report["status"] == "completed"
    counts = dag.count_by_state(mission_id)
    assert counts.get("passed") == outcome.node_count
    assert set(counts) == {"passed"}  # SEMUA node passed, tidak ada sisa
    assert dag.get_mission(mission_id)["status"] == "completed"
    assert events.recent(kind="mission_completed")

    # Protokol LLM tuntas persis 9 panggilan (tanpa repair-pass liar).
    assert handler.chat_calls == N_CHAT_CALLS

    # Artifacts code_patch tercatat di DB untuk node code.
    code_node_id = str(nodes[0]["id"])
    artifacts = db.query_all(
        "SELECT * FROM artifacts WHERE mission_id=? AND kind='code_patch'",
        (mission_id,),
    )
    assert artifacts and all(row["task_id"] == code_node_id for row in artifacts)

    # Sandbox menjalankan pytest SUNGGUHAN: file tertulis + ringkasan exit 0.
    base = paths.resolve_read(f"workspace/code/{code_node_id}")
    assert (base / "fizzbuzz.py").read_text(encoding="utf-8") == FIZZBUZZ_PY
    assert (base / "test_fizzbuzz.py").read_text(encoding="utf-8") == TEST_FIZZBUZZ_PY
    summary = str(dag.get_node(code_node_id)["result_summary"] or "")
    assert "exit 0" in summary

    # Cekpoin final + laporan harian tertulis (cmd_run menutup sesi).
    final = db.query_one(
        "SELECT * FROM checkpoints WHERE kind='final' AND mission_id=?", (mission_id,)
    )
    assert final is not None
    reports = sorted((tmp_root / "logs" / "report").glob("report_*.md"))
    assert reports
    assert mission_id in reports[-1].read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert mission_id in out
    assert "completed" in out
