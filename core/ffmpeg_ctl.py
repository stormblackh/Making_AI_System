"""ffmpeg_ctl — kontrol FFmpeg/ffprobe headless untuk pabrik video & audio.

Kontrak (ARCHITECTURE §6.6, E-MED-01/03/04):
- fresh process per job via asyncio.create_subprocess_exec (tanpa shell);
- hard timeout `settings.nim.timeouts.ffmpeg_encode_s` per job;
- `-nostdin` SELALU untuk ffmpeg (ffprobe tidak punya opsi itu — cukup
  stdin=DEVNULL yang sudah diterapkan di runner);
- output di-encode ke workspace/temp (streaming-to-disk) lalu dipindah
  atomik (os.replace) ke resolve_write(rel_out) — tanpa jendela
  "byte besar di RAM" (mitigasi preventif E-MED-04).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path

import core.ids as ids
import core.paths as paths
from core.config_loader import Settings

logger = logging.getLogger(__name__)

_STDERR_TAIL = 500  # potongan stderr untuk diagnosis
_MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*(-?\d+(?:\.\d+)?)\s*dB")
# Target loudness EBU R128 broadcast — nilai standar industri (konstanta teknis).
_LOUDNORM = "loudnorm=I=-16:TP=-1.5:LRA=11"


class FFmpegError(Exception):
    """Kegagalan ffprobe/ffmpeg: exit != 0, timeout, atau output tidak terparse."""

    def __init__(self, message: str, stderr_tail: str = "") -> None:
        self.stderr_tail = stderr_tail
        super().__init__(f"{message} [{stderr_tail}]" if stderr_tail else message)


class FFmpegCtl:
    """Kontrol async ffmpeg: probe, slideshow, normalize audio, encode h264."""

    def __init__(
        self,
        settings: Settings,
        *,
        binary: str | None = None,
        ffprobe_binary: str | None = None,
    ) -> None:
        self._settings = settings
        self._binary = binary or settings.nim.lokal.video_encode
        # ffprobe biasanya terpasang berdampingan dengan ffmpeg; turunkan namanya
        # dari konfigurasi (bisa dioverride via parameter).
        if ffprobe_binary is not None:
            self._ffprobe = ffprobe_binary
        elif "ffmpeg" in os.path.basename(self._binary):
            self._ffprobe = self._binary.replace("ffmpeg", "ffprobe", 1)
        else:
            self._ffprobe = "ffprobe"

    # ------------------------------------------------------------------
    # Probe
    # ------------------------------------------------------------------

    async def probe(self, path: Path) -> dict:
        """ffprobe -show_format -show_streams sebagai dict; error -> FFmpegError."""
        argv = [
            self._ffprobe,
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ]
        stdout, _ = await self._run(argv)
        try:
            info = json.loads(stdout.decode("utf-8", "replace"))
        except json.JSONDecodeError as e:
            raise FFmpegError(f"output ffprobe bukan JSON: {path.name}") from e
        if not isinstance(info, dict):
            raise FFmpegError(f"output ffprobe tidak berbentuk objek: {path.name}")
        return info

    async def duration_s(self, path: Path) -> float:
        """Durasi media (detik) dari format.duration hasil probe."""
        info = await self.probe(path)
        raw = (info.get("format") or {}).get("duration")
        if raw is None:
            raise FFmpegError(f"duration tidak tersedia: {path.name}")
        try:
            return float(raw)
        except (TypeError, ValueError) as e:
            raise FFmpegError(f"duration tidak tersedia: {path.name}") from e

    # ------------------------------------------------------------------
    # Produksi media
    # ------------------------------------------------------------------

    async def make_slideshow(
        self,
        image_paths: list[Path],
        rel_out: str,
        *,
        fps: int | None = None,
        width: int | None = None,
        height: int | None = None,
        per_image_s: float | None = None,
    ) -> Path:
        """Rangkai daftar gambar menjadi mp4 h264 (fallback komposisional E-MED-03).

        Default fps/resolusi dari settings.models.blender (video_fps,
        video_resolution). Durasi per gambar default = video_min_duration_s
        supaya slideshow 1 gambar pun lolos gate durasi media_validation.
        Memakai concat demuxer (daftar file+duration ditulis ke workspace/temp).
        """
        if not image_paths:
            raise FFmpegError("slideshow butuh minimal 1 gambar")
        target = paths.resolve_write(rel_out)  # PathViolation fail-fast sebelum encode
        blender = self._settings.models.blender
        fps = fps if fps is not None else blender.video_fps
        width = width if width is not None else blender.video_resolution[0]
        height = height if height is not None else blender.video_resolution[1]
        per = (
            per_image_s
            if per_image_s is not None
            else float(self._settings.verification.media_validation.video_min_duration_s)
        )
        # ffconcat: duration terakhir diabaikan ffmpeg 7 bila tidak ada entri
        # file sesudahnya (terverifikasi empiris: 1 gambar → ~0.03 s) → ulang
        # baris file terakhir agar gambar terakhir tampil selama durasinya.
        lines: list[str] = []
        for img in image_paths:
            lines.append(f"file '{img}'")
            lines.append(f"duration {per:g}")
        lines.append(f"file '{image_paths[-1]}'")
        list_path = paths.resolve_write(f"{self._temp_dir()}/concat_{ids.ulid()}.txt")
        paths.atomic_write_text(list_path, "\n".join(lines) + "\n")
        vf = (
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
        )
        out_tmp = paths.resolve_write(
            f"{self._temp_dir()}/slideshow_{ids.ulid()}{Path(rel_out).suffix or '.mp4'}"
        )
        argv = [
            self._binary, "-nostdin", "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(list_path),
            "-vf", vf,
            "-r", str(fps),
            "-c:v", self._h264_codec(),
            "-pix_fmt", "yuv420p",
            str(out_tmp),
        ]
        try:
            await self._run(argv)
            return self._finalize(target, out_tmp)
        finally:
            list_path.unlink(missing_ok=True)
            out_tmp.unlink(missing_ok=True)

    async def normalize_audio(self, in_path: Path, rel_out: str) -> Path:
        """Normalize loudness EBU R128 -> WAV 48 kHz mono 16-bit."""
        target = paths.resolve_write(rel_out)  # PathViolation fail-fast sebelum encode
        out_tmp = paths.resolve_write(
            f"{self._temp_dir()}/norm_{ids.ulid()}{Path(rel_out).suffix or '.wav'}"
        )
        argv = [
            self._binary, "-nostdin", "-y",
            "-i", str(in_path),
            "-af", _LOUDNORM,
            "-ar", "48000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            str(out_tmp),
        ]
        try:
            await self._run(argv)
            return self._finalize(target, out_tmp)
        finally:
            out_tmp.unlink(missing_ok=True)

    async def audio_rms_db(self, path: Path) -> float:
        """Rata-rata volume (dB) via volumedetect — dipakai gate audio_rms_floor_db.

        Audio silent (< -60 dB) -> caller memperlakukan E-MED-03.
        """
        argv = [
            self._binary, "-nostdin",
            "-i", str(path),
            "-af", "volumedetect",
            "-f", "null", "-",
        ]
        _, stderr = await self._run(argv)
        match = _MEAN_VOLUME_RE.search(stderr.decode("utf-8", "replace"))
        if match is None:
            raise FFmpegError(f"mean_volume tidak ditemukan di output: {path.name}")
        return float(match.group(1))

    async def encode_video_h264(
        self, in_path: Path, rel_out: str, *, fps: int | None = None
    ) -> Path:
        """Re-encode video ke h264 yuv420p (kompatibel luas) pada `fps` target."""
        target = paths.resolve_write(rel_out)  # PathViolation fail-fast sebelum encode
        fps = fps if fps is not None else self._settings.models.blender.video_fps
        out_tmp = paths.resolve_write(
            f"{self._temp_dir()}/vid_{ids.ulid()}{Path(rel_out).suffix or '.mp4'}"
        )
        argv = [
            self._binary, "-nostdin", "-y",
            "-i", str(in_path),
            "-c:v", self._h264_codec(),
            "-pix_fmt", "yuv420p",
            "-r", str(fps),
            str(out_tmp),
        ]
        try:
            await self._run(argv)
            return self._finalize(target, out_tmp)
        finally:
            out_tmp.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _run(self, argv: list[str], *, timeout_s: float | None = None) -> tuple[bytes, bytes]:
        """Jalankan fresh subprocess dengan hard timeout; return (stdout, stderr)."""
        timeout = (
            float(self._settings.nim.timeouts.ffmpeg_encode_s)
            if timeout_s is None
            else timeout_s
        )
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
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()  # reap manual, jangan tunggu reaper
            raise FFmpegError(
                f"timeout {timeout:g}s (E-MED-01): {' '.join(argv[:3])}"
            ) from None
        if proc.returncode != 0:
            tail = stderr.decode("utf-8", "replace")[-_STDERR_TAIL:].strip()
            raise FFmpegError(f"exit={proc.returncode}: {' '.join(argv[:2])}", tail)
        return stdout, stderr

    def _finalize(self, target: Path, tmp_path: Path) -> Path:
        """Pindah atomik hasil encode dari workspace/temp ke target jail."""
        paths.ensure_parent(target)
        os.replace(tmp_path, target)  # atomic: masih di dalam filesystem root
        logger.info("ffmpeg: output tersimpan %s", target.name)
        return target

    def _h264_codec(self) -> str:
        """Nama encoder dari settings.models.blender.video_codec (h264 -> libx264)."""
        codec = self._settings.models.blender.video_codec
        return "libx264" if codec == "h264" else codec

    def _temp_dir(self) -> str:
        """Direktori kerja sementara (workspace/temp) relatif root, dari settings."""
        return f"{self._settings.paths.workspace.rstrip('/')}/temp"
