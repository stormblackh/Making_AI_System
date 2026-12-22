"""breaker — circuit breaker per model (global) + per (model, key) — E-API-04.

Transisi: CLOSED -> (fail_threshold gagal beruntun) -> OPEN
        -> (setelah half_open_after_s) -> HALF_OPEN (izinkan 1 probe)
        -> sukses -> CLOSED / gagal -> OPEN lagi.

`check(model, key_idx)` menilai unit global model DAN unit (model, key):
 False jika salah satunya OPEN yang belum waktunya, atau HALF_OPEN yang
 probenya sudah terpakai. `state(model)` mengembalikan agregat terburuk
 lintas unit dan mempersistnya ke tabel model_health (err_rate_15m dihitung
 dari riwayat in-memory 15 menit terakhir; p95_latency dibiarkan NULL —
 diisi Wave observability).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from core.ids import now_iso
from core.state.db import Database

ERR_WINDOW_S = 900.0  # jendela 15 menit untuk err_rate_15m
_HISTORY_KEEP = 1000  # batas riwayat in-memory per model

_RANK = {"closed": 0, "half_open": 1, "open": 2}


class _Unit:
    """State satu unit breaker: global model atau pasangan (model, key)."""

    __slots__ = ("state", "fails", "opened_at", "probe_in_flight")

    def __init__(self) -> None:
        self.state: str = "closed"
        self.fails: int = 0
        self.opened_at: float | None = None
        self.probe_in_flight: bool = False


class CircuitBreaker:
    """Breaker per model + per key dengan persist ke model_health."""

    def __init__(
        self,
        db: Database,
        *,
        fail_threshold: int = 3,
        half_open_after_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.db = db
        self._fail_threshold = fail_threshold
        self._half_open_after_s = half_open_after_s
        self._clock = clock
        # (model, key_idx|None) -> unit; key_idx None = unit global model
        self._units: dict[tuple[str, int | None], _Unit] = {}
        # model -> riwayat (t, ok) untuk err_rate_15m
        self._history: dict[str, list[tuple[float, bool]]] = {}
        # model -> ISO saat probe half-open terakhir diizinkan
        self._probe_at: dict[str, str] = {}

    # ------------------------------------------------------------------ unit

    def _unit(self, model: str, key_idx: int | None) -> _Unit:
        k = (model, key_idx)
        if k not in self._units:
            self._units[k] = _Unit()
        return self._units[k]

    def _units_of(self, model: str) -> list[_Unit]:
        return [u for (m, _k), u in self._units.items() if m == model]

    def _worst(self, model: str) -> str:
        """State agregat terburuk lintas unit untuk satu model.

        Unit OPEN yang sudah lewat jendela half-open dihitung 'half_open'
        (transisi lazy read-only; mutasi tetap hanya lewat check()).
        """
        now = self._clock()
        worst = "closed"
        for u in self._units_of(model):
            st = u.state
            if (
                st == "open"
                and u.opened_at is not None
                and (now - u.opened_at) >= self._half_open_after_s
            ):
                st = "half_open"
            if _RANK[st] > _RANK[worst]:
                worst = st
        return worst

    # ------------------------------------------------------------------ API

    def check(self, model: str, key_idx: int | None = None) -> bool:
        """True = boleh mengirim request; False = breaker menahan."""
        ok = True
        units = [self._unit(model, None)]
        if key_idx is not None:
            units.append(self._unit(model, key_idx))
        for u in units:
            now = self._clock()
            if u.state == "open":
                if u.opened_at is not None and (now - u.opened_at) >= self._half_open_after_s:
                    # waktunya half-open: check INI adalah probe tunggal
                    u.state = "half_open"
                    u.probe_in_flight = True
                    self._probe_at[model] = now_iso()
                else:
                    ok = False
            elif u.state == "half_open":
                if u.probe_in_flight:
                    ok = False  # probe tunggal sudah berjalan
                else:
                    u.probe_in_flight = True  # izinkan tepat 1 probe
        return ok

    def record(self, model: str, key_idx: int | None, ok: bool) -> None:
        """Catat hasil percobaan; gerakkan transisi CLOSED/OPEN/HALF_OPEN."""
        now = self._clock()
        units = [self._unit(model, None)]
        if key_idx is not None:
            units.append(self._unit(model, key_idx))
        for u in units:
            if ok:
                u.fails = 0
                if u.state != "closed":
                    u.state = "closed"
                    u.opened_at = None
                    u.probe_in_flight = False
            else:
                if u.state == "half_open":
                    # probe gagal -> OPEN lagi (reset jendela)
                    u.state = "open"
                    u.opened_at = now
                    u.probe_in_flight = False
                else:
                    u.fails += 1
                    if u.fails >= self._fail_threshold:
                        u.state = "open"
                        u.opened_at = now
        hist = self._history.setdefault(model, [])
        hist.append((now, ok))
        if len(hist) > _HISTORY_KEEP:
            del hist[:-_HISTORY_KEEP]
        self._persist(model)

    def state(self, model: str) -> str:
        """Agregat terburuk per model ('closed'|'open'|'half_open') + persist."""
        worst = self._worst(model)
        self._persist(model)
        return worst

    def err_rate_15m(self, model: str) -> float:
        """Rasio panggilan gagal dalam 15 menit terakhir (0.0 jika kosong)."""
        now = self._clock()
        hist = [(t, ok) for t, ok in self._history.get(model, []) if now - t <= ERR_WINDOW_S]
        if not hist:
            return 0.0
        gagal = sum(1 for _t, ok in hist if not ok)
        return gagal / len(hist)

    # ------------------------------------------------------------------ persist

    def _persist(self, model: str) -> None:
        """Upsert baris model_health dengan agregat terburuk model ini."""
        self.db.execute(
            "INSERT INTO model_health(model, breaker, err_rate_15m, p95_latency, last_probe_at) "
            "VALUES(?,?,?,NULL,?) "
            "ON CONFLICT(model) DO UPDATE SET breaker=excluded.breaker, "
            "err_rate_15m=excluded.err_rate_15m, p95_latency=NULL, "
            "last_probe_at=excluded.last_probe_at",
            (model, self._worst(model), self.err_rate_15m(model), self._probe_at.get(model)),
        )
