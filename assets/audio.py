"""audio — pabrik audio narasi: edge-tts -> retry voice -> placeholder lavfi.

Alur (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-03):
  edge-tts -> WAV kerja di workspace/temp -> normalize EBU R128 (FFmpegCtl)
  -> final .wav di jail -> gate `audio_rms_db >= audio_rms_floor_db`.
  Gate gagal -> SATU percobaan ulang dengan voice alternatif
  (voice_id vs voice_id_id) + event `asset_regenerated`; masih gagal ->
  AssetError("E-MED-03").
  TtsUnavailable (binary hilang) -> fallback `local:ffmpeg_normalize`:
  placeholder sine 440 Hz 2 s via lavfi ffmpeg -> normalize -> validation
  {placeholder: True} + event `asset_fallback`.

Catatan kontrak: EdgeTts.synthesize tidak mengekspos param `rate` (selalu
dari settings.models.edge_tts), sehingga mutasi retry yang tersedia adalah
pergantian voice — rate "+20%" tidak bisa dioperasikan lewat klien core.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import core.ids as ids
import core.paths as paths
from assets.validators import AssetError
from core.config_loader import Settings
from core.contracts import ArtifactKind, ArtifactRef
from core.edge_tts_client import EdgeTts, TtsFailed, TtsUnavailable
from core.ffmpeg_ctl import FFmpegCtl, FFmpegError
from core.state.events_repo import EventsRepo

logger = logging.getLogger(__name__)

_STDERR_TAIL = 500  # potongan stderr untuk diagnosis
# Sumber lavfi placeholder (konstanta teknis per spesifikasi Pabrik Aset):
# sine 440 Hz 2 detik, cukup nyaring untuk lolos gate RMS.
_PLACEHOLDER_LAVFI = "sine=frequency=440:duration=2"
_TOTAL_ATTEMPTS = 2  # 1 percobaan + 1 retry voice alternatif (spesifikasi E-MED-03)


class AudioFactory:
    """Pabrik audio: TTS -> normalize -> gate RMS, dengan fallback placeholder."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        tts: EdgeTts | None = None,
        ffmpeg: FFmpegCtl | None = None,
    ) -> None:
        self._settings = settings
        self._events = events
        self._tts = tts if tts is not None else EdgeTts(settings)
        self._ffmpeg = ffmpeg if ffmpeg is not None else FFmpegCtl(settings)

    async def generate(
        self, text: str, *, rel_path: str, lang: str = "id", voice: str | None = None
    ) -> ArtifactRef:
        """Sintesis satu audio ke `rel_path` (jail, WAV 48 kHz mono); return ref.

        Raise AssetError("E-MED-03") bila setelah retry voice alternatif
        hasil masih silent/gagal. TtsUnavailable dialihkan ke placeholder.
        """
        floor = self._settings.verification.media_validation.audio_rms_floor_db
        last = "belum ada percobaan"
        for attempt in range(1, _TOTAL_ATTEMPTS + 1):
            cur_voice = voice if attempt == 1 else self._alt_voice(lang, voice)
            try:
                wav = await self._synthesize_normalized(
                    text, rel_path, lang=lang, voice=cur_voice
                )
            except TtsUnavailable:
                # Binary hilang: retry voice tidak akan menolong — placeholder.
                return await self._placeholder(rel_path, "binary edge-tts tidak tersedia")
            except TtsFailed as e:
                last = f"tts: {e}"
            except FFmpegError as e:
                last = f"normalize: {e}"
            else:
                rms = await self._ffmpeg.audio_rms_db(wav)
                if rms >= floor:
                    return await self._ref(
                        wav, rel_path, {"rms_db": rms, "placeholder": False, "jalur": "edge-tts"}
                    )
                last = f"rms {rms:g} dB < floor {floor:g} dB (audio silent, E-MED-03)"
                # Media silent tidak boleh tertinggal di jail (purge artefak gagal).
                wav.unlink(missing_ok=True)
            await self._events.alog(
                "asset_regenerated",
                "warn",
                {"rel_path": rel_path, "attempt": attempt, "reason": last},
            )
        raise AssetError(
            "E-MED-03", f"audio gagal setelah retry voice alternatif; terakhir: {last}"
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _synthesize_normalized(
        self, text: str, rel_path: str, *, lang: str, voice: str | None
    ) -> Path:
        """Sintesis TTS ke workspace/temp lalu normalize ke `rel_path` (WAV)."""
        tmp_rel = f"{self._temp_rel()}/tts_{ids.ulid()}.wav"
        raw = await self._tts.synthesize(text, rel_path=tmp_rel, lang=lang, voice=voice)
        try:
            return await self._ffmpeg.normalize_audio(raw, rel_path)
        finally:
            raw.unlink(missing_ok=True)

    def _alt_voice(self, lang: str, voice: str | None) -> str:
        """Voice alternatif retry: saling menukar voice_id dan voice_id_id."""
        cfg = self._settings.models.edge_tts
        if voice is None:
            return cfg.voice_id if lang == "id" else cfg.voice_id_id
        return cfg.voice_id_id if voice == cfg.voice_id else cfg.voice_id

    async def _placeholder(self, rel_path: str, reason: str) -> ArtifactRef:
        """Fallback `local:ffmpeg_normalize`: sine lavfi -> normalize -> WAV."""
        await self._events.alog(
            "asset_fallback", "warn", {"reason": reason, "jalur": "ffmpeg_normalize"}
        )
        tmp_rel = f"{self._temp_rel()}/sine_{ids.ulid()}.wav"
        tmp = paths.resolve_write(tmp_rel)
        argv = [
            self._settings.nim.lokal.video_encode, "-nostdin", "-y",
            "-f", "lavfi", "-i", _PLACEHOLDER_LAVFI,
            "-c:a", "pcm_s16le", str(tmp),
        ]
        try:
            await self._run_ffmpeg(argv)
            wav = await self._ffmpeg.normalize_audio(tmp, rel_path)
        finally:
            tmp.unlink(missing_ok=True)
        rms = await self._ffmpeg.audio_rms_db(wav)
        logger.info("audio: placeholder sine tersimpan %s (rms %.1f dB)", wav.name, rms)
        return await self._ref(
            wav, rel_path, {"rms_db": rms, "placeholder": True, "jalur": "ffmpeg_normalize"}
        )

    async def _ref(self, wav: Path, rel_path: str, validation: dict) -> ArtifactRef:
        """ArtifactRef WAV + sha256/ukuran via core.paths (to_thread)."""
        sha = await asyncio.to_thread(paths.sha256_file, wav)
        return ArtifactRef(
            kind=ArtifactKind.WAV,
            path=rel_path,
            sha256=sha,
            bytes_size=wav.stat().st_size,
            validation=validation,
        )

    async def _run_ffmpeg(self, argv: list[str]) -> None:
        """Runner subprocess internal: fresh process, -nostdin, hard timeout."""
        timeout = float(self._settings.nim.timeouts.ffmpeg_encode_s)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise FFmpegError(f"binary tidak ditemukan: {argv[0]}") from e
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()  # reap manual, jangan tunggu reaper
            raise FFmpegError(f"timeout {timeout:g}s (E-MED-01)") from None
        if proc.returncode != 0:
            tail = stderr.decode("utf-8", "replace")[-_STDERR_TAIL:].strip()
            raise FFmpegError(f"exit={proc.returncode}: {' '.join(argv[:3])}", tail)

    def _temp_rel(self) -> str:
        """Direktori kerja sementara (workspace/temp) relatif root, dari settings."""
        return f"{self._settings.paths.workspace.rstrip('/')}/temp"
