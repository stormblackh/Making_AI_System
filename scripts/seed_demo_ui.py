"""Seed demo Control Center — data contoh realistis untuk uji visual UI.

Dipakai manual (python -m scripts.seed_demo_ui) HANYA untuk demo/screenshot:
misi 2 (running + completed) + node + edge + event + llm_calls + metrics_hourly
+ key_pool + model_health + artifact PNG kecil. Menulis ke state DB runtime
(gitignored). Idempoten: baris lama dengan id seed-* dihapus dulu.
"""

from __future__ import annotations

import struct
import zlib

from core.config_loader import load_config
from core.ids import new_id, now_iso
from core.state.db import Database


def _tiny_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """PNG solid minimal valid (untuk thumbnail artifact demo)."""
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data)))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def main() -> None:
    settings = load_config()
    db = Database(settings.path(settings.paths.state_db),
                  migrations_dir=settings.root / "core" / "state" / "migrations")
    now = now_iso()
    db.execute("DELETE FROM events WHERE id LIKE 'seed%'")
    db.execute("DELETE FROM missions WHERE id LIKE 'seed%'")

    # ---- misi 1: running, hard, DAG 6 node
    db.execute(
        "INSERT INTO missions(id, raw_input, mission_spec, status, complexity, budget_tokens,"
        " spent_tokens, created_at, session_id) VALUES(?,?,?,?,?,?,?,?,?)",
        ("seed_m1", "buat game tower defense prototype: riset mekanik, kode pygame,"
        " aset menara 2D, aset musuh 3D, musik latar, QA balans",
        "{}", "running", "hard", 180000, 61240, now, "seed_sess"),
    )
    nodes = [
        ("seed_n0", "research", "Riset mekanik TD & balancing", "passed", 1, "worker_research"),
        ("seed_n1", "research", "Riset referensi visual menara", "passed", 1, "worker_research_2"),
        ("seed_n2", "code", "Kerangka pygame + game loop", "passed", 1, "worker_coder"),
        ("seed_n3", "asset_2d", "Sprite menara (4 tier)", "running", 0, "worker_asset_2d"),
        ("seed_n4", "asset_3d", "Model musuh low-poly (.glb)", "verifying", 1, "worker_asset_3d"),
        ("seed_n5", "asset_audio", "Loop musik latar", "pending", 0, "worker_asset_audio"),
        ("seed_n6", "qa", "Uji balans gelombang 1-10", "pending", 0, "head_qa_sre"),
    ]
    for nid, ntype, title, state, attempt, worker in nodes:
        db.execute(
            "INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,"
            " state, attempt, est_cost, assigned_worker, model_used, version,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (nid, "seed_m1", ntype, title, '["kriteria terukur"]', state, attempt, "{}",
             worker, "qwen/qwen4-35b-a3b", 2, now, now),
        )
    for src, dst in (("seed_n0", "seed_n2"), ("seed_n1", "seed_n3"), ("seed_n0", "seed_n4"),
                    ("seed_n2", "seed_n3"), ("seed_n2", "seed_n6"), ("seed_n4", "seed_n6"),
                    ("seed_n3", "seed_n6"), ("seed_n5", "seed_n6")):
        db.execute(
            "INSERT INTO dag_edges(id, mission_id, src_node, dst_node, edge_type, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (new_id("seed_edge"), "seed_m1", src, dst, "dependency", now),
        )
    db.execute(
        "INSERT INTO task_queue(id, node_id, lane, priority, ready_at, enqueued_at, runner)"
        " VALUES(?,?,?,?,?,?,?)",
        (new_id("seed_task"), "seed_n5", "worker_media", 3.0, now, now, "network"),
    )

    # ---- misi 2: completed, medium
    db.execute(
        "INSERT INTO missions(id, raw_input, mission_spec, status, complexity, budget_tokens,"
        " spent_tokens, created_at, ended_at, session_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
        ("seed_m2", "CSV ke grafik PNG CLI + unit test", "{}", "completed", "medium",
         40000, 21050, now, now, "seed_sess"),
    )
    for i, (ntype, title, state) in enumerate((
        ("code", "CLI argparse + pandas", "passed"),
        ("code", "Renderer matplotlib", "passed"),
        ("qa", "Pytest 12 kasus", "passed"),
    )):
        db.execute(
            "INSERT INTO dag_nodes(id, mission_id, node_type, title, acceptance_criteria,"
            " state, attempt, est_cost, version, created_at, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (f"seed_m2_n{i}", "seed_m2", ntype, title, "[]", state, 0, "{}", 2, now, now),
        )

    # ---- llm_calls (mis. 14 call, 2 error, beberapa model)
    models = [
        ("qwen/qwen4-35b-a3b", 200, 1420), ("qwen/qwen4-35b-a3b", 200, 1810),
        ("qwen/qwen4-35b-a3b", 200, 990), ("nvidia/nemotron-3-ultra-550b-a55b", 200, 8400),
        ("nvidia/nemotron-3-ultra-550b-a55b", 200, 9100), ("moonshotai/kimi-k3.1-pro", 200, 2600),
        ("moonshotai/kimi-k3.1-pro", 429, 210), ("minimaxai/minimax-m3.1-flash", 200, 640),
        ("minimaxai/minimax-m3.1-flash", 200, 590),
        ("nvidia/nemotron-3.5-lightning-30b-a3b", 200, 720),
        ("nvidia/nemotron-3.5-lightning-30b-a3b", 500, 660), ("qwen/qwen4-35b-a3b", 200, 1550),
        ("nvidia/nemotron-3.5-super-vl-120b-a12b", 200, 3300),
        ("nvidia/nemotron-3.5-super-vl-120b-a12b", 200, 3100),
    ]
    for i, (model, status, lat) in enumerate(models):
        db.execute(
            "INSERT INTO llm_calls(id, task_id, mission_id, key_idx, model, family,"
            " prompt_tokens, output_tokens, http_status, latency_ms, attempt, started_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"seed_call_{i}", None, "seed_m1" if i % 3 else "seed_m2", (i % 5) + 1, model,
             "chat", 900 + i * 130, 400 + i * 90, status, lat, 0, now),
        )

    # ---- metrics_hourly 12 jam
    for h in range(12):
        db.execute(
            "INSERT OR REPLACE INTO metrics_hourly(hour, rpm_avg, total_calls, calls_429,"
            " tokens_in, tokens_out, tasks_done, tasks_dlq, media_generated)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (f"2026-12-29T{h + 8:02d}:00:00", 9.0 + h * 0.7, 340 + h * 26,
             1 if h % 4 == 0 else 0, 92000 + h * 4100, 41000 + h * 1900, 12 + h,
             0, 2 + (h % 3)),
        )

    # ---- key pool + model health
    for idx in range(1, 6):
        db.execute(
            "INSERT OR REPLACE INTO key_pool_state(key_idx, status, capacity_rpm, last_used_at,"
            " consecutive_429) VALUES(?,?,?,?,?)",
            (idx, "cooldown" if idx == 2 else "active", 38.0 if idx != 2 else 21.0, now,
             2 if idx == 2 else 0),
        )
    for model, breaker, err, p95 in (
        ("qwen/qwen4-35b-a3b", "closed", 0.02, 1650),
        ("nvidia/nemotron-3-ultra-550b-a55b", "closed", 0.0, 8800),
        ("moonshotai/kimi-k3.1-pro", "half_open", 0.18, 2600),
        ("nvidia/nemotron-3.5-embed", "closed", 0.0, 180),
    ):
        db.execute(
            "INSERT OR REPLACE INTO model_health(model, breaker, err_rate_15m, p95_latency,"
            " present_in_manifest) VALUES(?,?,?,?,1)",
            (model, breaker, err, p95),
        )

    # ---- artifact PNG nyata (kecil) di workspace jail
    images = settings.path(settings.paths.workspace) / "assets" / "images"
    images.mkdir(parents=True, exist_ok=True)
    colors = {"tower": (96, 165, 250), "enemy": (248, 113, 113), "map": (52, 211, 153)}
    for name, color in colors.items():
        p = images / f"seed_{name}.png"
        p.write_bytes(_tiny_png(64, 64, color))
        db.execute(
            "INSERT OR REPLACE INTO artifacts(id, task_id, mission_id, kind, path, sha256,"
            " bytes_size, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (f"seed_art_{name}", None, "seed_m1", "png", f"workspace/assets/images/seed_{name}.png",
             "0" * 64, p.stat().st_size, now),
        )

    # ---- events
    demo_events = [
        ("complexity_classified", "info", {"mission_id": "seed_m1", "complexity": "hard"}),
        ("node_transition", "info", {"mission_id": "seed_m1", "node_id": "seed_n3",
                                      "from": "ready", "to": "running"}),
        ("auditor_consensus", "info", {"mission_id": "seed_m1", "votes": 3, "valid": 3}),
        ("research_moa", "info", {"mission_id": "seed_m1", "models": 3}),
        ("rate_storm", "warn", {"mission_id": "seed_m1", "rpm": 41, "window_s": 60}),
        ("key_cooldown", "warn", {"key_idx": 2, "consecutive_429": 2}),
        ("model_deprecated", "error",
         {"model": "moonshotai/kimi-k3.1-pro", "reason": "429 streak"}),
        ("coder_reflexion", "info", {"node_id": "seed_n4", "pass": 1}),
        ("vision_consensus", "info", {"node_id": "seed_n4", "score": 9}),
        ("maintenance_tick", "info", {"librarian": 4, "skill_author": 1}),
        ("ui_mission_submitted", "info", {"goal": "buat game tower defense prototype"}),
    ]
    for kind, sev, payload in demo_events:
        import json
        db.execute(
            "INSERT INTO events(id, ts, kind, severity, payload) VALUES(?,?,?,?,?)",
            (new_id("seed_evt"), now, kind, sev, json.dumps(payload, ensure_ascii=False)),
        )

    # heartbeat sentinel
    import json
    db.execute(
        "INSERT INTO checkpoints(id, kind, mission_id, node_id, state_json, created_at)"
        " VALUES(?,?,?,?,?,?)",
        (new_id("seed_ck"), "heartbeat", None, None,
         json.dumps({"level": "L0", "paused": False}), now),
    )
    db.close()
    print("seed demo selesai: 2 misi, 10 node, 8 edge, 14 llm_calls, 12 jam metrics,"
          " 11 event, 3 artifact PNG")


if __name__ == "__main__":
    main()
