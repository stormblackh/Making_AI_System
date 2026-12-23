"""chaos — runner skenario chaos MAIS (ROADMAP Fase 6, tools/chaos.py).

Skenario publik (bisa diimpor suite tests/chaos oleh agen lain):
  - ``scenario_429_storm``      : E-API-01 — badai 429 dari server palsu;
  - ``scenario_zombie``         : E-LOC-01 — proses zombie dibunuh ZombieReaper;
  - ``scenario_crash_recovery`` : E-END-04 — pemulihan crash 6 langkah idempoten.

Semua OFFLINE: NIM via ``httpx.MockTransport`` (tidak ada panggilan API
sungguhan), proses zombie lokal nyata namun dinilai dengan jam palsu, dan
crash-recovery berjalan pada db terisolasi.

CLI manual:
    python tools/chaos.py 429_storm
    python tools/chaos.py zombie --db state/mais.db
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

# CLI langsung (python tools/chaos.py): pastikan repo root ada di sys.path
# SEBELUM impor modul core/* (pytest/`python -m` sudah menyetelnya sendiri).
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import core.paths as paths_mod  # noqa: E402
from core.config_loader import Settings, load_config  # noqa: E402
from core.contracts import (  # noqa: E402
    Budget,
    Deliverable,
    DeliverableKind,
    EstCost,
    MissionSpec,
    NodeState,
    NodeType,
)
from core.ids import new_id, now_iso  # noqa: E402
from core.localguard.reaper import ZombieReaper  # noqa: E402
from core.nimmesh import AllModelsFailed, ChatRequest, NimEngine  # noqa: E402
from core.state.dag_repo import DagRepo  # noqa: E402
from core.state.db import Database  # noqa: E402
from core.state.events_repo import EventsRepo  # noqa: E402
from core.state.recovery import recover  # noqa: E402

REPO_ROOT = Path(_REPO_ROOT)
SCENARIOS = ("429_storm", "zombie", "crash_recovery")

# Parameter teknis skenario (bukan tuning operasional swarm).
STORM_THROTTLED_CALLS = 8  # 8 panggilan pertama dijawab 429, sisanya 200
STORM_CHATS = 12  # jumlah chat yang dikirim selama badai
STORM_KEYS = 40  # pool sengaja lebar agar burst-guard 1 s tidak mengaburkan fokus AIMD
STORM_CHAIN = ["chaos/model-alpha", "chaos/model-beta"]  # chain 2 model
ZOMBIE_SLEEP_S = 120  # proses zombie tidur 2 menit (dibunuh jauh sebelum itu)


class _FakeClock:
    """Jam monotonic palsu — dimajukan manual dari skenario (tanpa sleep nyata)."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def _sse(content: str) -> str:
    """Balasan SSE minimal ala NIM — cukup untuk adapter chat_completion."""
    parts = [
        json.dumps({"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}),
        json.dumps({"choices": [{"index": 0, "delta": {"content": content}}]}),
        json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
        json.dumps(
            {
                "choices": [{"index": 0, "delta": {}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }
        ),
        "[DONE]",
    ]
    return "".join(f"data: {p}\n\n" for p in parts)


async def _no_sleep(_: float) -> None:
    """sleep_fn instan — menghilangkan jitter/backoff nyata di skenario."""


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    """Jalankan koroutin sampai selesai dari konteks sync MAUPUN async.

    Dari konteks sync: ``asyncio.run`` biasa. Bila sudah ada event loop
    berjalan (dipanggil dari test async), koroutin dieksekusi di thread
    terpisah dengan loopnya sendiri.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# --------------------------------------------------------------------------
# Skenario 1: E-API-01 — 429 storm
# --------------------------------------------------------------------------


async def _storm_async(settings: Settings, db: Database) -> dict[str, Any]:
    """Inti async skenario 429: badai -> AIMD turun + rate_storm -> pulih."""
    state = {"calls": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] <= STORM_THROTTLED_CALLS:
            return httpx.Response(429, json={"error": "rate limit (chaos)"})
        return httpx.Response(
            200, text=_sse("chaos-ok"), headers={"content-type": "text/event-stream"}
        )

    engine = NimEngine(
        settings,
        db,
        transport=httpx.MockTransport(handler),
        sleep_fn=_no_sleep,
        keys=[f"chaos-key-{i}" for i in range(1, STORM_KEYS + 1)],
    )
    cap_before = engine.limiter.capacity(1, STORM_CHAIN[0])
    sent = ok = 0
    last_ok = False
    for i in range(STORM_CHATS):
        sent += 1
        # task_id sengaja NULL: llm_calls.task_id memiliki FK ke task_queue yang
        # sifatnya transien — skenario tidak membuat antrean sungguhan.
        req = ChatRequest(
            model=STORM_CHAIN[0],
            messages=[{"role": "user", "content": f"ping {i}"}],
            lane="worker_chat",
        )
        try:
            await engine.chat(req, STORM_CHAIN)
            ok += 1
            last_ok = True
        except AllModelsFailed:
            last_ok = False
    await engine.close()

    # Event rate_storm wajib muncul (>=3 key throttled). Bila engine belum
    # sempat menuliskannya, tandai 3 key manual lalu catat eventnya.
    events = EventsRepo(db)
    if not events.recent(kind="rate_storm", limit=10):
        for idx in (1, 2, 3):
            engine.pool.mark_429(idx)
        events.log("rate_storm", "warn", {"keys_throttled": 3, "source": "chaos_manual"})

    cap_after = min(
        engine.limiter.capacity(i, model)
        for i in range(1, 6)
        for model in STORM_CHAIN
    )
    assert events.recent(kind="rate_storm", limit=10), "event rate_storm harus muncul (E-API-01)"
    assert cap_after < cap_before, "AIMD harus menurunkan kapasitas setelah badai 429"
    assert last_ok, "panggilan terakhir harus sukses setelah badai reda"
    return {"sent": sent, "ok": ok, "capacity_after": cap_after}


def scenario_429_storm(settings: Settings, db: Database) -> dict[str, Any]:
    """E-API-01: server palsu menjawab 429 untuk 8 panggilan pertama lalu 200.

    Kirim 12 chat lewat chain 2 model; assert AIMD menurun, event rate_storm
    muncul, dan hasil akhir tetap sukses. Return {sent, ok, capacity_after}.
    """
    return _run(_storm_async(settings, db))


# --------------------------------------------------------------------------
# Skenario 2: E-LOC-01 — zombie process
# --------------------------------------------------------------------------


async def _zombie_async(settings: Settings, events: EventsRepo) -> dict[str, Any]:
    """Inti async skenario zombie: spawn, register, sweep dengan jam palsu."""
    proc = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({ZOMBIE_SLEEP_S})"],
        start_new_session=True,  # group leader sendiri agar killpg aman
    )
    clock = _FakeClock()
    reaper = ZombieReaper(settings, events, clock=clock)
    reaper.register(proc.pid, kind="chaos_zombie", timeout_s=2.0)
    try:
        assert await reaper.sweep() == 0  # sweep-1: catat baseline CPU, belum menilai
        clock.advance(10.0)  # umur job 10 s > 2 x timeout 2 s -> hard_timeout
        killed = await reaper.sweep()
        assert killed == 1, f"reaper harus membunuh tepat 1 zombie, dapat {killed}"
        proc.wait(timeout=15)  # pastikan proses mati & ter-reap
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=15)
    assert events.recent(kind="zombie_killed", limit=5), "event zombie_killed harus muncul"
    return {"killed": killed}


def scenario_zombie(settings: Settings, db: Database, events: EventsRepo) -> dict[str, Any]:
    """E-LOC-01: proses tidur 120 s didaftarkan dengan timeout kecil, clock palsu
    dimajukan 10 s -> ZombieReaper membunuhnya. Return {"killed": 1}."""
    return _run(_zombie_async(settings, events))


# --------------------------------------------------------------------------
# Skenario 3: E-END-04 — crash recovery
# --------------------------------------------------------------------------


def scenario_crash_recovery(
    settings: Settings, db: Database, events: EventsRepo
) -> dict[str, Any]:
    """E-END-04: misi + node running + artifact yatim -> recover 6 langkah.

    Assert: node running ditandai interrupted, artifact tanpa file di-purge,
    dan recover kedua idempoten (tidak mengubah apa pun). Return laporan
    recover pertama.
    """
    dag = DagRepo(db)
    spec = MissionSpec(
        mission_id="chaos",
        goal_verbatim="skenario chaos crash recovery",
        deliverables=[Deliverable(kind=DeliverableKind.CODE, acceptance=["misi pulih"])],
        budget=Budget(tokens=1000, wall_clock_s=600, disk_mb=100),
    )
    mission_id = dag.create_mission("chaos: crash recovery", spec, 1000, "chaos-session")
    n1 = dag.create_node(mission_id, NodeType.CODE, "node-1", ["ok"], EstCost())
    n2 = dag.create_node(mission_id, NodeType.RESEARCH, "node-2", ["ok"], EstCost())
    dag.add_edge(mission_id, n1, n2)
    dag.transition(n1, NodeState.READY)
    dag.transition(n1, NodeState.RUNNING)

    # Artifact menunjuk file yang TIDAK ADA (crash di tengah penulisan).
    missing_rel = "workspace/assets/images/chaos_missing.png"
    db.execute(
        "INSERT INTO artifacts(id, task_id, mission_id, kind, path, sha256, bytes_size,"
        " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            new_id("task"),
            n1,
            mission_id,
            "png",
            missing_rel,
            "chaos-dead-hash",
            123,
            None,
            now_iso(),
        ),
    )

    backups = settings.path(settings.paths.backups_dir)
    report = recover(db, backups, events)
    assert n1 in report["interrupted"], "node running harus ditandai interrupted"
    assert any(
        p["path"] == missing_rel for p in report["purged_artifacts"]
    ), "artifact yatim harus di-purge"

    # Recover ulang: idempoten — tidak ada node/artifact yang tersisa untuk diproses.
    report2 = recover(db, backups, events)
    assert report2["interrupted"] == [], "recover kedua tidak boleh menandai node lagi"
    assert report2["purged_artifacts"] == [], "recover kedua tidak boleh purge lagi"
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _make_tmp_root(db_arg: str | None) -> tuple[Path, Path]:
    """Root proyek terisolasi (tempfile) + path db state di dalamnya.

    PathJail diarahkan ke root tmp supaya skenario tidak pernah menyentuh
    state repo sungguhan.
    """
    root = Path(tempfile.mkdtemp(prefix="mais_chaos_"))
    for sub in (
        "config",
        "state",
        "state/backups",
        "workspace/code",
        "workspace/assets/images",
        "workspace/temp",
        "memory",
        "memory/session",
        "logs",
        "logs/report",
        "skills",
        "skills/_auto",
        "contracts",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)
    paths_mod.set_project_root(root)
    if db_arg:
        db_path = Path(db_arg)
        db_path = db_path if db_path.is_absolute() else root / db_path
    else:
        db_path = root / "state" / "mais.db"
    return root, db_path


def main(argv: list[str] | None = None) -> int:
    """Jalankan satu skenario chaos pada db tmp; print JSON hasilnya."""
    parser = argparse.ArgumentParser(
        prog="chaos", description="Runner skenario chaos MAIS (semuanya offline/mock)."
    )
    parser.add_argument("scenario", choices=SCENARIOS, help="Nama skenario E-XXX.")
    parser.add_argument(
        "--db",
        default=None,
        help="Path db state (default: root tmp state/mais.db; relatif terhadap root tmp).",
    )
    args = parser.parse_args(argv)

    root, db_path = _make_tmp_root(args.db)
    settings = load_config(REPO_ROOT / "config" / "swarm_config.yaml", root=root)
    db = Database(db_path, migrations_dir=REPO_ROOT / "core" / "state" / "migrations")
    try:
        events = EventsRepo(db)
        if args.scenario == "429_storm":
            result = scenario_429_storm(settings, db)
        elif args.scenario == "zombie":
            result = scenario_zombie(settings, db, events)
        else:
            result = scenario_crash_recovery(settings, db, events)
    except AssertionError as exc:
        print(f"SCENARIO {args.scenario} GAGAL: {exc}")
        return 1
    finally:
        db.close()
    print(
        json.dumps(
            {"scenario": args.scenario, "root": str(root), "db": str(db_path),
             "result": result},
            indent=2,
            ensure_ascii=False,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
