"""session_memory — memori sesi 4-file markdown (nemo-rl-session-memory).

SCHEMAS §12 + ARCHITECTURE §6.8/§13c: file `session_state.md`, `timeline.md`,
`files.md`, `handoff.md` di `memory/session/<run_id>/`. Semua penulisan
atomik via core.paths (PathJail) dengan pola baca-modify-tulis; penulisan
dalam satu instance diserialisasi threading.Lock.

Steering manusia (human-in-the-loop) dibaca dari `steering.md` pada direktori
sesi: baris pertama "PAUSE" / "RESUME" / "STEER <teks>" (case-insensitive,
di-trim). `consume_steering()` membaca lalu menghapus file — sekali baca.
"""

from __future__ import annotations

import threading

from pydantic import BaseModel

import core.paths as paths
from core.config_loader import Settings
from core.ids import now_iso

_STATE = "session_state.md"
_TIMELINE = "timeline.md"
_FILES = "files.md"
_HANDOFF = "handoff.md"
_STEERING = "steering.md"


class SteeringCommand(BaseModel):
    """Perintah steering dari manusia (ARCHITECTURE §13c).

    kind: "pause" | "resume" | "steer"; text hanya terisi untuk "steer".
    """

    kind: str
    text: str | None = None


def _split_table_row(line: str) -> list[str] | None:
    """Pecah baris tabel markdown `| a | b |` menjadi [a, b]; None bila bukan tabel."""
    s = line.strip()
    if not (s.startswith("|") and s.endswith("|")):
        return None
    parts = [p.strip() for p in s[1:-1].split("|")]
    return parts if len(parts) >= 2 else None


class SessionMemory:
    """Baca/tulis memori sesi satu run (4 file markdown + steering)."""

    def __init__(self, settings: Settings, run_id: str) -> None:
        self.settings = settings
        self.run_id = run_id
        base = settings.paths.memory_session.rstrip("/")
        self.base = f"{base}/{run_id}"
        self._lock = threading.Lock()

    # ------------------------------------------------------------- internal
    def _rel(self, name: str) -> str:
        return f"{self.base}/{name}"

    def _write(self, rel: str, text: str) -> None:
        paths.atomic_write_text(paths.resolve_write(rel), text)

    def _read(self, rel: str) -> str | None:
        """Baca file dalam jail; None bila belum ada."""
        path = paths.resolve_read(rel)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")

    def _append(self, rel: str, line: str, *, header: str) -> None:
        """Baca-modify-tulis atomik: tambah satu baris di akhir file."""
        current = self._read(rel)
        if current is None or not current.strip():
            current = header
        self._write(rel, current.rstrip("\n") + "\n" + line + "\n")

    # ------------------------------------------------------------ 4 file inti
    def init(self, *, goal: str, mission_id: str | None = None, now: str | None = None) -> None:
        """Tulis template 4 file sesi (menimpa isi lama — dipakai saat sesi baru).

        session_state.md berisi tabel "Field|Nilai": status=running, goal,
        mission_id, started; timeline/files berupa heading; handoff berupa
        placeholder section "## Handoff".
        """
        now = now if now is not None else now_iso()
        state = (
            f"# Session State — {self.run_id}\n"
            "\n"
            "| Field | Nilai |\n"
            "| ----- | ----- |\n"
            "| status | running |\n"
            f"| goal | {goal} |\n"
            f"| mission_id | {mission_id if mission_id is not None else '-'} |\n"
            f"| started | {now} |\n"
        )
        timeline = f"# Timeline — {self.run_id}\n"
        files = (
            f"# Files Index — {self.run_id}\n"
            "\n"
            "| Path | Catatan |\n"
            "| ---- | ------- |\n"
        )
        handoff = (
            f"# Handoff — {self.run_id}\n"
            "\n"
            "## Handoff\n"
            "\n"
            "Belum ada catatan handoff untuk sesi ini.\n"
        )
        with self._lock:
            self._write(self._rel(_STATE), state)
            self._write(self._rel(_TIMELINE), timeline)
            self._write(self._rel(_FILES), files)
            self._write(self._rel(_HANDOFF), handoff)

    def append_timeline(self, text: str, *, ts: str | None = None) -> None:
        """Tambah entri kronologi berformat `- **<ts>** — <text>`."""
        ts = ts if ts is not None else now_iso()
        header = f"# Timeline — {self.run_id}\n"
        with self._lock:
            self._append(self._rel(_TIMELINE), f"- **{ts}** — {text}", header=header)

    def record_file(self, rel_path: str, description: str) -> None:
        """Tambah baris indeks file berformat `| rel_path | description |`."""
        header = (
            f"# Files Index — {self.run_id}\n"
            "\n"
            "| Path | Catatan |\n"
            "| ---- | ------- |\n"
        )
        with self._lock:
            self._append(self._rel(_FILES), f"| {rel_path} | {description} |", header=header)

    def set_state(self, key: str, value: str) -> None:
        """Perbarui (atau tambah bila belum ada) baris `key|value` session_state.md."""
        with self._lock:
            current = self._read(self._rel(_STATE))
            if current is None:
                current = (
                    f"# Session State — {self.run_id}\n\n"
                    "| Field | Nilai |\n| ----- | ----- |\n"
                )
            out: list[str] = []
            replaced = False
            target = f"| {key} | {value} |"
            for line in current.splitlines():
                parts = _split_table_row(line)
                if parts is not None and parts[0] == key:
                    out.append(target)
                    replaced = True
                else:
                    out.append(line)
            if not replaced:
                out.append(target)
            self._write(self._rel(_STATE), "\n".join(out).rstrip("\n") + "\n")

    def write_handoff(self, text: str) -> None:
        """Ganti seluruh isi section `## Handoff` dengan `text` (atomik)."""
        body = text.strip()
        with self._lock:
            current = self._read(self._rel(_HANDOFF))
            head: list[str] = []
            found = False
            if current is not None:
                for line in current.splitlines():
                    if line.strip().lower() == "## handoff":
                        found = True
                        break
                    head.append(line)
            if found:
                new = "\n".join(head).rstrip("\n") + "\n\n## Handoff\n\n" + body + "\n"
            else:
                # file belum ada / tanpa heading → buat struktur lengkap
                new = (
                    f"# Handoff — {self.run_id}\n\n## Handoff\n\n" + body + "\n"
                )
            self._write(self._rel(_HANDOFF), new)

    # ---------------------------------------------------------------- steering
    def read_steering(self) -> SteeringCommand | None:
        """Baca steering.md → SteeringCommand; None bila tidak ada/valid.

        Hanya baris pertama yang tidak kosong dipakai; case-insensitive dan
        di-trim: "PAUSE", "RESUME", "STEER <teks>".
        """
        raw = self._read(self._rel(_STEERING))
        if raw is None:
            return None
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            upper = line.upper()
            if upper == "PAUSE":
                return SteeringCommand(kind="pause")
            if upper == "RESUME":
                return SteeringCommand(kind="resume")
            if upper == "STEER" or upper.startswith("STEER "):
                text = line[len("STEER"):].strip()
                return SteeringCommand(kind="steer", text=text or None)
            return None  # baris pertama tidak dikenali
        return None

    def consume_steering(self) -> SteeringCommand | None:
        """Baca steering lalu HAPUS file steering.md (konsumsi sekali).

        File hanya dihapus bila perintah valid terbaca — konten tidak dikenal
        dibiarkan agar tidak menghilangkan input manusia. Penghapusan memakai
        Path langsung karena jail sudah tervalidasi resolve_read.
        """
        cmd = self.read_steering()
        if cmd is None:
            return None
        path = paths.resolve_read(self._rel(_STEERING))
        path.unlink(missing_ok=True)
        return cmd
