"""edge_tts_client — klien TTS lokal Microsoft Edge Neural (100% offline).

Alur `synthesize` (ARCHITECTURE §6.6, E-MED-03):
  fresh subprocess per job (`edge-tts` CLI) dengan hard timeout
  `settings.nim.timeouts.tts_s` -> media ditulis dulu ke workspace/temp ->
  validasi non-kosong -> pindah atomik ke jail via core.paths.
Binary hilang -> TtsUnavailable (fallback komposisional diserukan caller);
exit != 0 / file kosong / timeout -> TtsFailed(stderr_tail).

KEAMANAN: stdout/stderr subprocess dipotong ekornya saja untuk diagnosis;
tidak ada nilai rahasia yang terlibat di CLI TTS.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from pathlib import Path

import core.ids as ids
import core.paths as paths
from core.config_loader import Settings

logger = logging.getLogger(__name__)

_STDERR_TAIL = 400  # potongan stderr untuk diagnosis


class TtsUnavailable(Exception):
    """Binary edge-tts tidak ditemukan — modality TTS tidak bisa berjalan."""


class TtsFailed(Exception):
    """Sintesis gagal: exit != 0, file media kosong, atau timeout."""

    def __init__(self, stderr_tail: str) -> None:
        self.stderr_tail = stderr_tail
        super().__init__(f"TTS gagal: {stderr_tail}")


class EdgeTts:
    """Klien async edge-tts: teks -> file audio di jail workspace/assets."""

    def __init__(self, settings: Settings, *, binary: str | None = None) -> None:
        self._settings = settings
        self._binary = binary

    def available(self) -> bool:
        """True bila binary TTS ditemukan (param `binary` atau konfigurasi)."""
        return shutil.which(self._binary or self._settings.nim.lokal.tts) is not None

    async def synthesize(
        self,
        text: str,
        *,
        rel_path: str,
        lang: str = "id",
        voice: str | None = None,
    ) -> Path:
        """Sintesis `text` menjadi audio di `rel_path` (jail); return Path absolut.

        Voice default: lang=="id" -> voice_id_id, selain itu voice_id
        (semua dari settings.models.edge_tts). Raise TtsUnavailable /
        TtsFailed / PathViolation (di-log caller sebagai event security).
        """
        # Fail-fast: target wajib sah di jail sebelum spawn subprocess.
        target = paths.resolve_write(rel_path)
        binary = shutil.which(self._binary or self._settings.nim.lokal.tts)
        if binary is None:
            raise TtsUnavailable(
                f"binary TTS tidak ditemukan: {self._binary or self._settings.nim.lokal.tts}"
            )
        cfg = self._settings.models.edge_tts
        if voice is None:
            voice = cfg.voice_id_id if lang == "id" else cfg.voice_id
        tmp_path = paths.resolve_write(f"{self._temp_dir()}/tts_{ids.ulid()}.mp3")
        argv = [
            binary,
            "--voice", voice,
            "--rate", cfg.rate,
            "--volume", cfg.volume,
            "--text", text,
            "--write-media", str(tmp_path),
        ]
        timeout_s = float(self._settings.nim.timeouts.tts_s)
        logger.info("edge-tts: sintesis %d karakter voice=%s", len(text), voice)
        try:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as e:
                raise TtsUnavailable(f"binary TTS hilang saat spawn: {binary}") from e
            try:
                _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
            except TimeoutError:
                proc.kill()
                await proc.wait()  # reap manual, jangan tunggu reaper
                raise TtsFailed(f"timeout {timeout_s:g}s (E-MED-01)") from None
            stderr_tail = stderr.decode("utf-8", "replace")[-_STDERR_TAIL:].strip()
            if proc.returncode != 0:
                raise TtsFailed(f"exit={proc.returncode}: {stderr_tail}")
            if not tmp_path.exists() or tmp_path.stat().st_size == 0:
                # E-MED-03: media kosong = gagal, jangan lempar file 0-byte.
                raise TtsFailed("file media kosong / tidak dibuat (E-MED-03)")
            # File TTS berukuran kecil: baca lalu tulis atomik ke target jail.
            data = tmp_path.read_bytes()
            paths.atomic_write_bytes(target, data)
            logger.info("edge-tts: audio tersimpan %s (%d B)", target.name, len(data))
            return target
        finally:
            # Bersihkan file kerja apa pun hasilnya (sukses maupun gagal).
            tmp_path.unlink(missing_ok=True)

    def _temp_dir(self) -> str:
        """Direktori kerja sementara (workspace/temp) relatif root, dari settings."""
        return f"{self._settings.paths.workspace.rstrip('/')}/temp"
