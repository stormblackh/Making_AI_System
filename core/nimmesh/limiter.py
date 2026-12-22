"""limiter — AIMD rate limiter per (key_idx, model) — E-API-01 preventif.

Dua gerbang per pasangan (key, model), keduanya deterministik & cepat di test
(sembilan via clock injectable atau kwarg now):
1. Sliding window 60 detik: tolak jika jumlah request >= capacity RPM.
2. Burst guard 1 detik: tolak jika >= burst_max_close request dalam <1 detik.

AIMD (pilar §6.7):
- on_429     : capacity *= aimd.decrease_factor, clamp ke bawah floor_rpm.
- on_success : capacity naik proporsional durasi sehat beruntun,
               capacity = min(assumed_rpm, capacity * (1 + increase * dt/60)).
"""

from __future__ import annotations

import time
from collections.abc import Callable

from core.config_loader import LimitsCfg

WINDOW_S = 60.0  # jendela RPM sliding
BURST_WINDOW_S = 1.0  # jendela burst "request < 1 detik"


class AimdLimiter:
    """Token-budget RPM per (key_idx, model) dengan AIMD + burst guard."""

    def __init__(self, cfg: LimitsCfg, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._cfg = cfg
        self._clock = clock
        # (key_idx, model) -> daftar timestamp request yang diizinkan
        self._stamps: dict[tuple[int, str], list[float]] = {}
        self._cap: dict[tuple[int, str], float] = {}
        # waktu monotonic penyesuaian capacity terakhir (baseline AIMD naik)
        self._last_change: dict[tuple[int, str], float | None] = {}

    # ------------------------------------------------------------------ baca

    def capacity(self, key_idx: int, model: str) -> float:
        """Kapasitas RPM saat ini untuk (key, model); default assumed_rpm."""
        k = (key_idx, model)
        if k not in self._cap:
            self._cap[k] = float(self._cfg.assumed_rpm_per_key_model)
        return self._cap[k]

    # ------------------------------------------------------------------ gerbang

    def allow(self, key_idx: int, model: str, *, now: float | None = None) -> bool:
        """True jika request BOLEH dikirim (masih ada budget RPM + burst).

        Kwarg now disediakan untuk test deterministik; default clock internal.
        Request yang ditolak TIDAK menghabiskan budget.
        """
        t = self._clock() if now is None else float(now)
        k = (key_idx, model)
        stamps = self._stamps.setdefault(k, [])
        cutoff = t - WINDOW_S
        while stamps and stamps[0] <= cutoff:  # geser jendela 60 detik
            stamps.pop(0)
        if len(stamps) >= self.capacity(key_idx, model):
            return False  # budget RPM habis (E-API-01)
        bcut = t - BURST_WINDOW_S
        if sum(1 for s in stamps if s > bcut) >= self._cfg.burst_max_close:
            return False  # burst: maks N request < 1 detik per key
        stamps.append(t)
        return True

    # ------------------------------------------------------------------ AIMD

    def on_429(self, key_idx: int, model: str, *, now: float | None = None) -> None:
        """Multiplicative decrease: capacity turun, clamp ke floor_rpm."""
        k = (key_idx, model)
        t = self._clock() if now is None else float(now)
        turun = self.capacity(key_idx, model) * self._cfg.aimd.decrease_factor
        self._cap[k] = max(float(self._cfg.aimd.floor_rpm), turun)
        self._last_change[k] = t

    def on_success(self, key_idx: int, model: str, *, now: float | None = None) -> None:
        """Additive-increase: naikkan capacity proporsional durasi sehat (dt/60).

        Penyesuaian pertama hanya memasang baseline (belum menaikkan).
        """
        k = (key_idx, model)
        t = self._clock() if now is None else float(now)
        last = self._last_change.get(k)
        if last is None:
            self._last_change[k] = t  # baseline AIMD naik
            return
        dt = t - last
        if dt <= 0:
            return
        naik = self.capacity(key_idx, model) * (1.0 + self._cfg.aimd.increase * dt / WINDOW_S)
        self._cap[k] = min(float(self._cfg.assumed_rpm_per_key_model), naik)
        self._last_change[k] = t
