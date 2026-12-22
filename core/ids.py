"""ULID & helper waktu — murni stdlib, tanpa dependensi eksternal.

ULID: 128-bit (48-bit timestamp ms + 80-bit random), encoding Crockford Base32,
26 karakter, sortable-by-string, monotonic dalam satu proses (guard counter).
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # 32 simbol, tanpa I L O U
_ENC = {c: i for i, c in enumerate(_CROCKFORD)}
_lock = threading.Lock()
_last_ms: int = 0
_last_rand: bytes = b""


def now_ms() -> int:
    """Waktu epoch dalam milidetik (UTC)."""
    return int(time.time_ns() // 1_000_000)


def now_iso() -> str:
    """Timestamp UTC ISO-8601 berakhuran 'Z' (standar seluruh DB MAIS)."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(ts: str) -> datetime:
    """Parse ISO-8601 hasil now_iso() menjadi datetime timezone-aware."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _encode_ulid(ms: int, rand: bytes) -> str:
    value = (ms << 80) | int.from_bytes(rand, "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def ulid() -> str:
    """Generate ULID 26 karakter, monotonic dalam proses (aman dipakai paralel)."""
    global _last_ms, _last_rand
    with _lock:
        ms = now_ms()
        if ms == _last_ms:
            # increment random part 80-bit agar tetap monotonic di ms sama
            r = int.from_bytes(_last_rand, "big") + 1
            rand = (r & ((1 << 80) - 1)).to_bytes(10, "big")
            if rand == b"\x00" * 10:  # overflow: geser ke ms berikutnya
                ms += 1
        else:
            rand = os.urandom(10)
        _last_ms, _last_rand = ms, rand
        return _encode_ulid(ms, rand)


def ulid_timestamp(ulid_str: str) -> int:
    """Ekstrak epoch-ms dari ULID (untuk pengurutan/debug)."""
    if len(ulid_str) != 26:
        raise ValueError(f"ULID tidak valid: {ulid_str!r}")
    value = 0
    for ch in ulid_str:
        value = (value << 5) | _ENC[ch]
    return value >> 80


def new_id(prefix: str) -> str:
    """ID bertipe '<prefix>_<ULID>' — dipakai untuk node, task, agent, dsb."""
    return f"{prefix}_{ulid()}"
