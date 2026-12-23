"""tests/chaos/test_e_mem_01_vector_bloat.py — chaos E-MEM-01: vector store bloat.

Skenario (EDGE_CASES §6.1): memori episodik terus bertambah tanpa pruning —
DB memori membengkak & pencarian melambat. Protokol pemulihan: decay job
(skora §9.2 < archive_below -> archived=1 + vektor keluar dari index) lalu
VACUUM terjadwal mengembalikan halaman bebas ke OS.

Yang dikunci regresi (skala kecil — ambang bloat diturunkan via
``settings.model_copy(update=...)`` menjadi 0.001/0.002 MB, bukan menunggu
250/500 MB nyata):
  (1) 54 episode + vektor dim 512 (embedder hashing offline, ~2 KB BLOB per
      vektor) membuat jejak disk store (DB+WAL) melewati ambang ->
      ``VectorStore.check_bloat()`` level "vacuum" + event ``memory_bloat``
      (severity warn) tercatat tepat sekali;
  (2) siklus decay/arsip episodik NYATA (``archive_low_score`` dengan jam
      maju 90 hari): 48 episode skor rendah (success=0, tanpa pemakaian)
      terarsip ``archived=1`` + vektornya keluar dari index; 6 episode
      success=100 bertahan (skor 0.3 > archive_below);
  (3) ``defrag()`` (PRAGMA wal_checkpoint(TRUNCATE) + VACUUM): ukuran file
      DB menyusut — sebelum > sesudah;
  (4) endurance: latency pencarian vektor (10x query k=3, rata-rata
      ``time.perf_counter``) tetap < 250 ms (EDGE_CASES §6.1 p99) pasca-arsip.

Offline penuh: SQLite tmp + embedder hashing (tanpa NIM), deterministik.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

from core.config_loader import Settings
from core.memory import Embedder, EpisodicMemory, VectorStore
from core.state.db import Database
from core.state.events_repo import EventsRepo

# Skala test: ambang bloat dari kontrak config diturunkan jadi pecahan MB
# (model_copy(update=...) mem-bypass validasi pydantic sehingga field int dapat
# menerima 0.001) — data kecil langsung melewati ambang tanpa menunggu 500 MB.
_WARN_MB = 0.001
_VACUUM_MB = 0.002

_NOISE_EPISODES = 48  # episode skor rendah -> terarsip decay job
_KEEP_EPISODES = 6  # episode success=100 -> bertahan di index vektor
_DECAY_AHEAD_DAYS = 90  # jam decay dimajukan: episode noise jadi uzur (tau 14 hari)
_QUERY_RUNS = 10  # jumlah pengukuran latency pencarian vektor
_QUERY_BUDGET_S = 0.250  # EDGE_CASES §6.1: vector_query_ms_p99 250 ms

# Konten sedang (~460 char): baris episode + vektor 2 KB — bloat terlihat
# tanpa membuat test lambat.
_EPISODE_CONTENT = (
    "laporan riset aset game: crate kayu dungeon, proporsi kotak, "
    "warna coklat gelap, detail papan dan paku besi, skala 1x1x1 meter, "
    "gaya low-poly. " * 6
)


def _settings_bloat_rendah(settings: Settings) -> Settings:
    """Turunkan ambang bloat_warn_mb/bloat_vacuum_mb via copy(update=...)."""
    vector = settings.memory.vector.model_copy(
        update={"bloat_warn_mb": _WARN_MB, "bloat_vacuum_mb": _VACUUM_MB}
    )
    memory = settings.memory.model_copy(update={"vector": vector})
    return settings.model_copy(update={"memory": memory})


def _iso_ahead(days: float) -> str:
    """Timestamp ISO ala now_iso() yang dimajukan `days` hari (jam decay palsu)."""
    return (
        datetime.now(UTC) + timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


async def test_vector_bloat_arsip_decay_lalu_vacuum_menyusut(
    settings: Settings, db: Database, events: EventsRepo
) -> None:
    """Isi store -> bloat event -> decay arsip 48 -> VACUUM menyusut + cepat."""
    low = _settings_bloat_rendah(settings)
    embedder = Embedder(low, engine=None)  # hashing offline, namespace stabil
    store = VectorStore(db, settings=low, events=events)  # hook bloat E-MEM-01
    episodic = EpisodicMemory(db, embedder, store)

    # --- (1) isi store: puluhan episode + vektor berukuran sedang.
    for i in range(_NOISE_EPISODES):
        await episodic.write(
            kind="episodic",
            title=f"noise episode {i}",
            content=_EPISODE_CONTENT,
            success=0,
        )
    for i in range(_KEEP_EPISODES):
        await episodic.write(
            kind="procedural",
            title=f"keeper episode {i}",
            content=_EPISODE_CONTENT,
            success=100,
        )
    total_vectors = _NOISE_EPISODES + _KEEP_EPISODES
    assert store.count() == total_vectors

    # --- (1b) jejak disk melewati ambang -> level vacuum + event memory_bloat.
    bloated_stats = store.stats()
    assert bloated_stats["vectors"] == total_vectors
    dim = len(await embedder.embed_query("probe dimensi vektor"))  # hashing dim stabil
    assert bloated_stats["vec_bytes"] == total_vectors * dim * 4  # BLOB float32
    level = store.check_bloat()
    assert level == "vacuum"  # > bloat_vacuum_mb -> arsip agresif + VACUUM
    rows = events.recent(kind="memory_bloat")
    assert len(rows) == 1
    assert rows[0]["severity"] == "warn"
    payload = json.loads(rows[0]["payload"])
    assert payload["level"] == "vacuum"
    assert payload["warn_mb"] == _WARN_MB  # ambang mengalir dari settings
    assert payload["vacuum_mb"] == _VACUUM_MB
    assert payload["vectors"] == total_vectors
    assert payload["total_mb"] > _VACUUM_MB

    # --- (2) siklus decay/arsip episodic (E-MEM-01) dengan jam maju 90 hari:
    # noise (success=0, use_count=0) -> skora ~0.4*exp(-90/14) << 0.15 terarsip;
    # keeper (success=100) -> skora >= 0.3 bertahan.
    archived = await asyncio.to_thread(
        episodic.archive_low_score, now_iso_ts=_iso_ahead(_DECAY_AHEAD_DAYS)
    )
    assert archived == _NOISE_EPISODES
    archived_rows = db.query_all(
        "SELECT archived, COUNT(*) AS n FROM memory_episodes GROUP BY archived"
    )
    by_flag = {row["archived"]: int(row["n"]) for row in archived_rows}
    assert by_flag == {1: _NOISE_EPISODES, 0: _KEEP_EPISODES}
    assert store.count() == _KEEP_EPISODES  # vektor terarsip keluar dari index
    # baris episode noise tetap ada (arsip, bukan hapus) dengan decay_score di
    # bawah ambang arsip dari settings (SSOT, bukan angka sakti di test).
    archive_below = float(settings.memory.decay.archive_below)
    low_score = db.query_one(
        "SELECT COUNT(*) AS n FROM memory_episodes"
        " WHERE archived=1 AND decay_score < ?",
        (archive_below,),
    )
    assert int(low_score["n"]) == _NOISE_EPISODES

    # --- (3) VACUUM + checkpoint TRUNCATE: ukuran file DB menyusut.
    result = store.defrag()
    assert result["before_bytes"] > result["after_bytes"]
    # setidaknya satu halaman SQLite (4 KiB) benar-benar dikembalikan ke OS.
    assert result["before_bytes"] - result["after_bytes"] >= 4096

    # --- (4) endurance: latency pencarian vektor tetap cepat pasca-arsip.
    query_vec = await embedder.embed_query("crate kayu dungeon low-poly")
    durations: list[float] = []
    for _ in range(_QUERY_RUNS):
        t0 = time.perf_counter()
        hits = store.query(
            query_vec, embed_model=embedder.last_namespace, k=3, min_cos=0.10
        )
        durations.append(time.perf_counter() - t0)
    avg_s = sum(durations) / len(durations)
    assert avg_s < _QUERY_BUDGET_S, f"rata-rata query {avg_s * 1000:.1f} ms terlalu lambat"
    assert 0 < len(hits) <= 3  # keeper masih bisa ditemukan pasca-arsip
    assert all(episode_id for episode_id, _cos in hits)
