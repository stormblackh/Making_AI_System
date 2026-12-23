"""sentinel — otoritas degradation ladder + steering + heartbeat (ARCH §6.7/§13c).

Sentinel adalah SATU-SATUNYA pemegang otoritas menaik-turunkan degradation
ladder global (EDGE_CASES §1.5): L0 normal → reduce_parallelism → freeze_media
→ skeleton → safe_stop. Urutan anak tangga dari settings.endurance.degrade_ladder
(SSOT config); level internal disimpan sebagai indeks `self._idx`
(0 = "L0" normal, i > 0 = ladder[i-1]).

Satu siklus `evaluate()` (dipanggil SwarmPool / watchdog):
  (a) steering manusia: SessionMemory.consume_steering → PAUSE / RESUME /
      STEER <teks> (file steering.md dikonsumsi sekali);
  (b) reswatch lokal: level "critical" → turun 1 anak tangga + event `degrade`;
      level ok/high selama 2 sampel berturut-turut → naik 1 + event `recover`;
  (c) jendela sesi: usia > hard_max_hours → safe_stop penuh + event `wind_down`
      (sekaligus memicu maintenance wind-down, lihat (e));
      usia > window_hours → event `window_soft_limit` sekali saja;
  (d) heartbeat: checkpoint kind='heartbeat' berisi {level, paused} tiap siklus;
  (e) maintenance (W5-F): tiap siklus memanggil
      ``self.maintenance.maybe_spawn()`` — dispatch berkala librarian &
      skill_author (``core/swarm/maintenance.py``) bila jatuh tempo.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Protocol

from core.ids import now_iso, parse_iso
from core.session_memory import SteeringCommand
from core.state.checkpoint import CheckpointRepo
from core.swarm.maintenance import MaintenanceScheduler

if TYPE_CHECKING:
    from collections.abc import Callable

    from core.config_loader import Settings
    from core.localguard.reswatch import ResourceSnapshot
    from core.session_memory import SessionMemory
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

logger = logging.getLogger("mais.sentinel")

# Nama level normal (di bawah anak tangga pertama ladder).
LEVEL_NORMAL = "L0"
# Level reswatch yang dianggap "sampel sehat" untuk pemulihan (spec W3-c).
HEALTHY_LEVELS = ("ok", "high")
# Jumlah sampel sehat berturut-turut sebelum naik satu anak tangga.
RECOVER_STREAK = 2


class ReswatchLike(Protocol):
    """Kontrak struktural reswatch (duck-typing eksplisit untuk mypy).

    Dipenuhi oleh ``ResourceWatch`` asli maupun adapter supervisor
    (``_QueueAwareWatch`` di graceful_degradation.py) yang hanya me-replay
    snapshot terklasifikasi — keduanya hanya dipanggil lewat ``check()``.
    """

    def check(self) -> ResourceSnapshot: ...


class Sentinel:
    """Pemegang degradation ladder: pause/steering + reswatch + jendela sesi."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        *,
        reswatch: ReswatchLike | None = None,
        session_memory: SessionMemory | None = None,
        checkpoint: CheckpointRepo | None = None,
        session_started_iso: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        maintenance: MaintenanceScheduler | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.reswatch = reswatch
        self.session_memory = session_memory
        self.checkpoint = checkpoint if checkpoint is not None else CheckpointRepo(db)
        self._ladder = [str(rung) for rung in settings.endurance.degrade_ladder]
        self._idx = 0  # 0 = L0 normal; i > 0 = ladder[i-1]
        self.paused = False
        self.steer_text: str | None = None
        self._healthy_streak = 0
        self._soft_limit_sent = False
        self._wind_down_sent = False
        self.session_started_iso = session_started_iso
        self._clock = clock
        # W5-F: scheduler maintenance; None -> dibangun lazy (properti bawah).
        self._maintenance = maintenance

    # ------------------------------------------------------------- maintenance (W5-F)

    @property
    def maintenance(self) -> MaintenanceScheduler:
        """Scheduler dispatch berkala librarian/skill_author (lazy, sekali).

        Instance default memakai job no-op (hanya event ``maintenance_noop``)
        karena membangun LibrarianWorker/SkillAuthorWorker butuh engine NIM +
        WorkerContext milik pool — wiring job NYATA dilakukan integrator pusat
        (pool/main_entry) lewat suntikan ``maintenance=`` atau job callables;
        sentinel tidak boleh menyentuh NIM.
        """
        if self._maintenance is None:
            self._maintenance = MaintenanceScheduler(self.settings, self.db)
        return self._maintenance

    # ------------------------------------------------------------- level ladder

    def level(self) -> str:
        """Level ladder saat ini: "L0" normal atau nama anak tangga aktif."""
        if self._idx <= 0:
            return LEVEL_NORMAL
        return self._ladder[min(self._idx, len(self._ladder)) - 1]

    def _rung_pos(self, name: str) -> int:
        """Posisi (0-based) anak tangga `name` di ladder; -1 bila tidak ada."""
        try:
            return self._ladder.index(name)
        except ValueError:
            return -1

    def media_frozen(self) -> bool:
        """True bila ladder sudah melewati/mencapai anak tangga freeze_media."""
        pos = self._rung_pos("freeze_media")
        return pos >= 0 and self._idx >= pos + 1

    def parallelism(self) -> int:
        """Paralelisme job lokal berat: 1 saat reduce_parallelism aktif."""
        pos = self._rung_pos("reduce_parallelism")
        if pos >= 0 and self._idx >= pos + 1:
            return 1
        return int(self.settings.local_resources.heavy_semaphore)

    def should_stop(self) -> bool:
        """True bila ladder sampai safe_stop penuh ATAU sedang paused steering."""
        return self.paused or self._idx >= len(self._ladder)

    def pending_steer(self) -> str | None:
        """Ambil teks steering tertunda sekali baca (lalu kosongkan)."""
        text = self.steer_text
        self.steer_text = None
        return text

    # ------------------------------------------------------------- siklus utama

    async def evaluate(self) -> str:
        """Satu siklus pemeriksaan (steering → reswatch → jendela → heartbeat).

        Return level ladder saat ini setelah siklus selesai.
        """
        if self.session_memory is not None:
            cmd = await asyncio.to_thread(self.session_memory.consume_steering)
            if cmd is not None:
                await self._apply_steering(cmd)
        if self.reswatch is not None:
            snap = await asyncio.to_thread(self.reswatch.check)
            await self._apply_snapshot(snap)
        await self._apply_window()
        await asyncio.to_thread(
            self.checkpoint.write,
            "heartbeat",
            state={"level": self.level(), "paused": self.paused},
        )
        # (e) W5-F: dispatch berkala maintenance (non-blocking, best-effort).
        self._spawn_maintenance()
        return self.level()

    def _spawn_maintenance(self) -> None:
        """Panggil ``maintenance.maybe_spawn()``; galat apa pun diabaikan.

        Maintenance adalah pelengkap — kegagalannya tidak boleh mengganggu
        siklus sentinel (ladder/heartbeat tetap jalan).
        """
        try:
            self.maintenance.maybe_spawn()
        except Exception as exc:  # noqa: BLE001 — best-effort, jangan ganggu siklus
            logger.warning("maintenance maybe_spawn gagal (diabaikan): %r", exc)

    # ------------------------------------------------------------- sub-langkah

    async def _apply_steering(self, cmd: SteeringCommand) -> None:
        """Terapkan satu perintah steering manusia (PAUSE/RESUME/STEER)."""
        if cmd.kind == "pause":
            self.paused = True
            await self.events.alog("steering_pause", "warn", {"paused": True})
        elif cmd.kind == "resume":
            self.paused = False
            await self.events.alog("steering_resume", "info", {"paused": False})
        elif cmd.kind == "steer":
            self.steer_text = cmd.text
            await self.events.alog("steering_text", "info", {"text": cmd.text})

    async def _apply_snapshot(self, snap: ResourceSnapshot) -> None:
        """Naik/turun satu anak tangga sesuai cuplikan resource lokal."""
        level = str(snap.level)
        if level == "critical":
            self._healthy_streak = 0
            if self._idx < len(self._ladder):
                frm = self.level()
                self._idx += 1
                await self.events.alog(
                    "degrade", "error", {"from": frm, "to": self.level(), "reason": level}
                )
        elif level in HEALTHY_LEVELS:
            self._healthy_streak += 1
            if self._healthy_streak >= RECOVER_STREAK and self._idx > 0:
                frm = self.level()
                self._idx -= 1
                self._healthy_streak = 0
                await self.events.alog("recover", "info", {"from": frm, "to": self.level()})
        else:  # "floor" (termal): tidak sehat, tidak kritikal → reset streak.
            self._healthy_streak = 0

    async def _apply_window(self) -> None:
        """Jendela sesi 12/14 jam: soft limit sekali, hard max → safe_stop penuh."""
        if self.session_started_iso is None:
            return
        started = parse_iso(self.session_started_iso)
        age_h = (parse_iso(now_iso()) - started).total_seconds() / 3600.0
        session = self.settings.meta.session
        if age_h > float(session.hard_max_hours):
            self._idx = len(self._ladder)  # safe_stop penuh (wind-down)
            if not self._wind_down_sent:
                self._wind_down_sent = True
                await self.events.alog(
                    "wind_down",
                    "error",
                    {
                        "from": LEVEL_NORMAL,
                        "to": self.level(),
                        "age_hours": round(age_h, 2),
                        "hard_max_hours": session.hard_max_hours,
                    },
                )
                # W5-F: maintenance wind-down sekali per sesi; gagal maintenance
                # tidak boleh menggagalkan wind-down sentinel.
                try:
                    await self.maintenance.run_winddown()
                except Exception as exc:  # noqa: BLE001 — best-effort saja
                    logger.warning("maintenance wind-down gagal (diabaikan): %r", exc)
        elif age_h > float(session.window_hours) and not self._soft_limit_sent:
            self._soft_limit_sent = True
            await self.events.alog(
                "window_soft_limit",
                "warn",
                {"age_hours": round(age_h, 2), "window_hours": session.window_hours},
            )
