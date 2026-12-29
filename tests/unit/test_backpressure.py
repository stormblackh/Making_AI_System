"""Unit test core/backpressure.py — zona watermark, imunitas VIP, cooldown event.

Semua keputusan murni dari settings.backpressure (SSOT); cooldown diuji dengan
fake clock (tanpa sleep nyata) mengikuti pola chaos test rate-storm.
"""

from __future__ import annotations

import json

from core.backpressure import BackpressureController, BackpressureDecision


class FakeClock:
    """Jam monotonic palsu — dimajukan manual untuk melintasi jendela cooldown."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


def test_allow_di_bawah_semua_watermark(settings) -> None:
    """Kedalaman kecil → semua lane ALLOW."""
    bp = BackpressureController(settings)
    for lane in ("control", "critic", "worker_chat", "worker_media"):
        assert bp.evaluate(10, lane, 3) is BackpressureDecision.ALLOW


def test_media_disiksa_pertama_di_zona_high_watermark(settings) -> None:
    """total di zona high-watermark: media SHED, lane lain (termasuk non-VIP) masih ALLOW.

    w6: ambang diambil DARI settings (anti-brittle — tuning SSOT tidak merusak test).
    """
    bp = BackpressureController(settings)
    total = settings.backpressure.queue_high_watermark + 5
    assert bp.evaluate(total, "worker_media", 0) is BackpressureDecision.SHED
    assert bp.evaluate(total, "worker_chat", 0) is BackpressureDecision.ALLOW
    assert bp.evaluate(total, "critic", 0) is BackpressureDecision.ALLOW
    assert bp.evaluate(total, "control", 0) is BackpressureDecision.ALLOW


def test_shed_media_first_nonaktif(settings) -> None:
    """shed_media_first=False → media pun masih ALLOW di zona high watermark."""
    settings.backpressure.shed_media_first = False
    bp = BackpressureController(settings)
    total = settings.backpressure.queue_high_watermark + 5
    assert bp.evaluate(total, "worker_media", 0) is BackpressureDecision.ALLOW
    assert bp.evaluate(total, "worker_chat", 0) is BackpressureDecision.ALLOW


def test_lane_watermark_shed(settings) -> None:
    """lane_depth >= lane_high_watermark → SHED untuk lane mana pun (bukan hanya media)."""
    bp = BackpressureController(settings)
    lane_wm = settings.backpressure.lane_high_watermark
    assert bp.evaluate(5, "critic", lane_wm) is BackpressureDecision.SHED
    assert bp.evaluate(5, "worker_chat", lane_wm - 1) is BackpressureDecision.ALLOW


def test_reject_pada_queue_reject_at(settings) -> None:
    """total >= queue_reject_at → REJECT untuk seluruh lane non-VIP."""
    bp = BackpressureController(settings)
    reject = settings.backpressure.queue_reject_at
    assert bp.evaluate(reject, "worker_chat", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(reject + 40, "worker_media", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(reject, "critic", 0) is BackpressureDecision.REJECT


def test_vip_tidak_pernah_reject(settings) -> None:
    """Lane VIP (control) kebal REJECT — paling jauh SHED via lane watermark."""
    bp = BackpressureController(settings)
    assert bp.evaluate(500, "control", 0) is BackpressureDecision.ALLOW
    assert bp.evaluate(500, "control", 99) is BackpressureDecision.SHED  # bukan REJECT


def test_mode_reject_non_vip(settings) -> None:
    """Mode darurat skeleton: non-VIP REJECT bahkan di kedalaman 0; VIP kebal."""
    bp = BackpressureController(settings)
    bp.set_reject_non_vip(True)
    assert bp.reject_non_vip() is True
    assert bp.evaluate(0, "worker_chat", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(0, "worker_media", 0) is BackpressureDecision.REJECT
    assert bp.evaluate(500, "control", 0) is BackpressureDecision.ALLOW  # VIP kebal
    bp.set_reject_non_vip(False)
    assert bp.evaluate(0, "worker_chat", 0) is BackpressureDecision.ALLOW


def test_disabled_selalu_allow(settings) -> None:
    """enabled=False → semua keputusan ALLOW (tidak ada tekan balik)."""
    settings.backpressure.enabled = False
    bp = BackpressureController(settings)
    assert bp.evaluate(9_999, "worker_chat", 9_999) is BackpressureDecision.ALLOW


def test_set_total_depth(settings) -> None:
    """Helper sinkronisasi depth dari queue repo (negatif dijepit ke 0)."""
    bp = BackpressureController(settings)
    bp.set_total_depth(42)
    assert bp.total_depth() == 42
    bp.set_total_depth(-5)
    assert bp.total_depth() == 0


async def test_aevaluate_menulis_event_shed(settings, events) -> None:
    """SHED lewat aevaluate → event backpressure_shed severity warn."""
    bp = BackpressureController(settings, events)
    zone = settings.backpressure.queue_high_watermark + 5
    decision = await bp.aevaluate(zone, "worker_media", 2)
    assert decision is BackpressureDecision.SHED
    rows = events.recent(kind="backpressure_shed")
    assert len(rows) == 1
    assert rows[0]["severity"] == "warn"
    payload = json.loads(rows[0]["payload"])
    assert payload["lane"] == "worker_media"
    assert payload["total_depth"] == zone
    assert payload["lane_depth"] == 2


async def test_aevaluate_reject_dengan_cooldown(settings, events) -> None:
    """REJECT pertama menulis event; REJECT berikutnya dalam cooldown tidak."""
    clock = FakeClock()
    bp = BackpressureController(settings, events, clock=clock)
    reject_zone = settings.backpressure.queue_reject_at + 5
    cooldown = settings.backpressure.cooldown_s
    assert (
        await bp.aevaluate(reject_zone, "worker_chat", 0) is BackpressureDecision.REJECT
    )

    clock.advance(cooldown - 30)  # masih dalam jendela cooldown SSOT
    assert (
        await bp.aevaluate(reject_zone, "worker_chat", 0) is BackpressureDecision.REJECT
    )
    assert len(events.recent(kind="backpressure_reject")) == 1

    clock.advance(31)  # total melewati cooldown → event berikutnya tertulis
    assert (
        await bp.aevaluate(reject_zone + 5, "critic", 0) is BackpressureDecision.REJECT
    )
    assert len(events.recent(kind="backpressure_reject")) == 2
    assert json.loads(events.recent(kind="backpressure_reject")[0]["payload"])["lane"] == "critic"


async def test_cooldown_menjinakkan_banjir_event_shed(settings, events) -> None:
    """50 SHED beruntun dalam satu jendela cooldown → tepat 1 event."""
    clock = FakeClock()
    bp = BackpressureController(settings, events, clock=clock)
    zone = settings.backpressure.queue_high_watermark + 5
    for _ in range(50):
        await bp.aevaluate(zone, "worker_media", 0)
    assert len(events.recent(kind="backpressure_shed")) == 1


async def test_aevaluate_allow_tanpa_event(settings, events) -> None:
    """ALLOW tidak pernah menulis event backpressure_*."""
    bp = BackpressureController(settings, events)
    await bp.aevaluate(1, "control", 0)
    assert not events.recent(kind="backpressure_shed")
    assert not events.recent(kind="backpressure_reject")


async def test_aevaluate_tanpa_events_repo(settings) -> None:
    """events=None (modul berdiri sendiri) → keputusan tetap, tanpa crash."""
    bp = BackpressureController(settings)
    assert (
        await bp.aevaluate(
            settings.backpressure.queue_reject_at + 5, "worker_chat", 0
        )
        is BackpressureDecision.REJECT
    )
    assert (
        await bp.aevaluate(
            settings.backpressure.queue_high_watermark + 5, "worker_media", 0
        )
        is BackpressureDecision.SHED
    )
    assert await bp.aevaluate(1, "control", 0) is BackpressureDecision.ALLOW


def test_evaluate_murni_tanpa_event(settings, events) -> None:
    """evaluate() sinkron tidak menulis event apa pun (hot-path pool)."""
    bp: BackpressureController = BackpressureController(settings, events)
    assert (
        bp.evaluate(settings.backpressure.queue_reject_at + 5, "worker_chat", 0)
        is BackpressureDecision.REJECT
    )
    assert (
        bp.evaluate(settings.backpressure.queue_high_watermark + 5, "worker_media", 0)
        is BackpressureDecision.SHED
    )
    assert not events.recent(kind="backpressure_reject")
    assert not events.recent(kind="backpressure_shed")
