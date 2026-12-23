"""report — laporan harian markdown MAIS ke logs/report/ (SCHEMAS §13).

DailyReport meng-agregat misi, node DAG, llm_calls, events, key pool,
semantic cache, skill, dan retries dalam jendela 24 jam, lalu merender
markdown Bahasa Indonesia TANPA emoji. Penulisan file selalu atomik dan
via PathJail (core.paths). Event `daily_report` dicatat setelah sukses.
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import core.paths as paths
from core.config_loader import Settings
from core.ids import now_iso, parse_iso
from core.state.db import Database
from core.state.events_repo import EventsRepo

_WINDOW_HOURS = 24  # jendela "harian" (definisi laporan, bukan tuning)
_TOP_EVENTS = 10
_TOP_SKILLS = 5


def _iso(dt: datetime) -> str:
    """Format datetime UTC sama seperti core.ids.now_iso()."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _percentile(values: list[int], p: float) -> float | None:
    """Persentil nearest-rank; None bila tidak ada sampel."""
    if not values:
        return None
    idx = max(0, math.ceil(p * len(values)) - 1)
    return float(values[idx])


def _fmt(value: float | int | None) -> str:
    """Angka untuk tabel markdown; None → '-'."""
    return "-" if value is None else f"{value:g}"


def _fmt_pct(value: float | None) -> str:
    """Rasio 0..1 → persen; None → '-'."""
    return "-" if value is None else f"{value * 100:.0f}%"


class DailyReport:
    """Kumpulkan agregat 24 jam → render markdown → tulis atomik."""

    def __init__(self, settings: Settings, db: Database, events: EventsRepo) -> None:
        self.settings = settings
        self.db = db
        self.events = events

    # --------------------------------------------------------------- kumpul
    def collect(self, *, now: str | None = None) -> dict[str, Any]:
        """Agregat seluruh sumber data untuk laporan 24 jam terakhir.

        Return dict siap-render (dipakai render_markdown); kunci opsional
        "run_id" bisa ditambahkan caller untuk dicantumkan di header.
        """
        now = now if now is not None else now_iso()
        since = _iso(parse_iso(now) - timedelta(hours=_WINDOW_HOURS))

        missions = self.db.query_all(
            "SELECT status, COUNT(*) AS n FROM missions GROUP BY status ORDER BY status"
        )
        nodes = self.db.query_all(
            "SELECT state, COUNT(*) AS n FROM dag_nodes GROUP BY state ORDER BY state"
        )
        calls = self.db.query_all(
            """SELECT http_status, prompt_tokens, output_tokens, latency_ms
                 FROM llm_calls WHERE started_at >= ? AND started_at <= ?""",
            (since, now),
        )
        latencies = sorted(
            int(r["latency_ms"]) for r in calls if r["latency_ms"] is not None
        )
        events_top = self.db.query_all(
            """SELECT kind, COUNT(*) AS n FROM events
                WHERE ts >= ? AND ts <= ?
                GROUP BY kind ORDER BY n DESC, kind ASC LIMIT ?""",
            (since, now, _TOP_EVENTS),
        )
        key_pool = self.db.query_all(
            """SELECT key_idx, status, capacity_rpm, last_used_at, last_429_at,
                      consecutive_429
                 FROM key_pool_state ORDER BY key_idx ASC"""
        )
        cache = self.db.query_one(
            "SELECT COUNT(*) AS entries, COALESCE(SUM(hits), 0) AS hits FROM semantic_cache"
        ) or {"entries": 0, "hits": 0}
        skills = self.db.query_all(
            """SELECT name, usage_count, success_rate FROM skills_registry
                ORDER BY usage_count DESC, name ASC LIMIT ?""",
            (_TOP_SKILLS,),
        )
        retries = self.db.query_all(
            """SELECT reason, COUNT(*) AS n FROM retries
                WHERE created_at >= ? AND created_at <= ?
                GROUP BY reason ORDER BY n DESC, reason ASC""",
            (since, now),
        )
        return {
            "now": now,
            "since": since,
            "missions_total": sum(int(r["n"]) for r in missions),
            "missions_by_status": {r["status"]: int(r["n"]) for r in missions},
            "nodes_total": sum(int(r["n"]) for r in nodes),
            "nodes_by_state": {r["state"]: int(r["n"]) for r in nodes},
            "llm": {
                "calls": len(calls),
                "calls_429": sum(1 for r in calls if r["http_status"] == 429),
                "tokens_in": sum(int(r["prompt_tokens"] or 0) for r in calls),
                "tokens_out": sum(int(r["output_tokens"] or 0) for r in calls),
                "latency_p50_ms": _percentile(latencies, 0.50),
                "latency_p95_ms": _percentile(latencies, 0.95),
            },
            "events_top": [{"kind": r["kind"], "count": int(r["n"])} for r in events_top],
            "key_pool": key_pool,
            "cache": {"entries": int(cache["entries"]), "hits": int(cache["hits"])},
            "skills_top": skills,
            "retries_by_reason": [
                {"reason": r["reason"], "count": int(r["n"])} for r in retries
            ],
        }

    # --------------------------------------------------------------- render
    def render_markdown(self, data: dict[str, Any], *, now: str) -> str:
        """Render dict hasil collect() menjadi laporan markdown Indonesia.

        Struktur: Ringkasan Misi, Node & DAG, LLM & Kuota, Kejadian Penting,
        Kunci API, Cache & Skill, Rekomendasi. Tanpa emoji.
        """
        out: list[str] = []
        add = out.append
        llm = data["llm"]

        add(f"# Laporan Harian MAIS — {now[:10]}")
        add("")
        run_id = data.get("run_id")
        if run_id:
            add(f"Run: {run_id}")
            add("")
        add(f"Jendela data: 24 jam terakhir hingga {now}.")
        add("")

        add("## Ringkasan Misi")
        add("")
        add("| Status Misi | Jumlah |")
        add("| ----------- | ----- |")
        for status in sorted(data["missions_by_status"]):
            add(f"| {status} | {data['missions_by_status'][status]} |")
        add("")
        add(f"Total misi: {data['missions_total']}")
        add("")

        add("## Node & DAG")
        add("")
        add("| State Node | Jumlah |")
        add("| ---------- | ----- |")
        for state in sorted(data["nodes_by_state"]):
            add(f"| {state} | {data['nodes_by_state'][state]} |")
        add("")
        add(f"Total node: {data['nodes_total']}")
        add("")

        add("## LLM & Kuota")
        add("")
        add("| Metrik | Nilai |")
        add("| ------ | ----- |")
        add(f"| Total panggilan | {llm['calls']} |")
        add(f"| Panggilan 429 | {llm['calls_429']} |")
        add(f"| Token masuk | {llm['tokens_in']} |")
        add(f"| Token keluar | {llm['tokens_out']} |")
        add(f"| Latensi p50 (ms) | {_fmt(llm['latency_p50_ms'])} |")
        add(f"| Latensi p95 (ms) | {_fmt(llm['latency_p95_ms'])} |")
        add("")

        add("## Kejadian Penting")
        add("")
        if data["events_top"]:
            add("| Kind Event | Jumlah |")
            add("| ---------- | ----- |")
            for e in data["events_top"]:
                add(f"| {e['kind']} | {e['count']} |")
        else:
            add("Tidak ada event pada 24 jam terakhir.")
        add("")

        add("## Kunci API (Status Pool)")
        add("")
        if data["key_pool"]:
            add("| Key IDX | Status | Kapasitas RPM | 429 Beruntun | Terakhir Dipakai |")
            add("| ------- | ------ | ------------- | ------------ | ----------------- |")
            for k in data["key_pool"]:
                add(
                    f"| {k['key_idx']} | {k['status']} | {k['capacity_rpm']} "
                    f"| {k['consecutive_429']} | {k['last_used_at'] or '-'} |"
                )
        else:
            add("Pool kunci belum memiliki data.")
        add("")

        add("## Cache & Skill")
        add("")
        add(
            f"- Cache semantik: {data['cache']['entries']} entri, "
            f"{data['cache']['hits']} hits."
        )
        if data["skills_top"]:
            add("- Skill paling sering dipakai:")
            for s in data["skills_top"]:
                add(
                    f"  - {s['name']} (dipakai {s['usage_count']} kali, "
                    f"tingkat sukses {_fmt_pct(s['success_rate'])})"
                )
        else:
            add("- Belum ada skill terdaftar di registry.")
        add("")

        add("## Rekomendasi")
        add("")
        for bullet in self._recommendations(data):
            add(f"- {bullet}")
        add("")
        return "\n".join(out)

    @staticmethod
    def _recommendations(data: dict[str, Any]) -> list[str]:
        """Bullet rekomendasi statis yang dipicu kondisi data (tanpa threshold liar)."""
        llm = data["llm"]
        recs: list[str] = []
        if llm["calls_429"]:
            recs.append(
                f"Terjadi {llm['calls_429']} panggilan 429 dari {llm['calls']} total "
                "→ pertimbangkan memperpanjang backoff dan mengaktifkan rotasi "
                "key/model."
            )
        if llm["latency_p95_ms"] is not None and llm["latency_p50_ms"] is not None:
            recs.append(
                f"Latensi p95 {_fmt(llm['latency_p95_ms'])} ms vs p50 "
                f"{_fmt(llm['latency_p50_ms'])} ms → pantau model dengan ekor latensi "
                "panjang pada fallback chain."
            )
        failed = int(data["nodes_by_state"].get("failed", 0))
        dlq = int(data["nodes_by_state"].get("dead_letter", 0))
        if failed or dlq:
            recs.append(
                f"Ada {failed} node failed dan {dlq} node dead_letter → tinjau node "
                "tersebut sebelum wind-down sesi."
            )
        if data["retries_by_reason"]:
            top = data["retries_by_reason"][0]
            recs.append(
                f"Retry terbanyak: {top['reason']} ({top['count']} kali) → tinjau "
                "penanganan edge-case dengan kode tersebut."
            )
        kinds = {e["kind"] for e in data["events_top"]}
        if "rate_storm" in kinds:
            recs.append(
                "Event rate_storm terdeteksi → pastikan AIMD limiter menurunkan "
                "kapasitas dan key cooldown berjalan."
            )
        if data["cache"]["entries"] and not data["cache"]["hits"]:
            recs.append(
                "Cache semantik belum menghasilkan hit → periksa similarity gate dan "
                "pola prompt berulang."
            )
        if data["skills_top"] and int(data["skills_top"][0]["usage_count"] or 0) == 0:
            recs.append(
                "Belum ada skill yang terpakai → pertimbangkan injeksi skill pada task "
                "yang cocok."
            )
        if not recs:
            recs.append(
                "Tidak ada anomali menonjol → pertahankan ritme checkpoint dan "
                "pemantauan rutin."
            )
        return recs

    # --------------------------------------------------------------- tulis
    async def write(self, *, run_id: str | None = None, now: str | None = None) -> Path:
        """collect + render + tulis atomik ke logs/report/report_<YYYYMMDD>.md.

        `run_id` hanya dicantumkan di header bila diberikan. Return Path file
        laporan. Event `daily_report` dicatat setelah file sukses ditulis.
        """
        now = now if now is not None else now_iso()
        data = await asyncio.to_thread(self.collect, now=now)
        if run_id is not None:
            data["run_id"] = run_id
        text = self.render_markdown(data, now=now)
        rel = (
            f"{self.settings.paths.reports.rstrip('/')}/"
            f"report_{now[:10].replace('-', '')}.md"
        )
        path = paths.resolve_write(rel)
        await asyncio.to_thread(paths.atomic_write_text, path, text)
        await self.events.alog(
            "daily_report", "info", {"path": str(path), "run_id": run_id}
        )
        return path
