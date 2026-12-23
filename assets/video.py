"""video — pabrik video: Blender camera-rig -> fallback slideshow FFmpeg.

Dua jalur berjenjang (ARCHITECTURE §6.6, EDGE_CASES §3.3 E-MED-03):
  1. Blender orbit kamera (bila blender tersedia + `model_rel` diberikan):
     skrip frame sequence dibangun BlenderCtl -> frame PNG dirangkai ffmpeg
     image2 (`-framerate <fps> -i frame_%04d.png`, h264, yuv420p, resolusi
     `settings.models.blender.video_resolution`, `-nostdin`, hard timeout
     `ffmpeg_encode_s` via runner subprocess internal).
  2. Fallback `local:ffmpeg_slideshow`: daftar gambar 2D dirangkai
     FFmpegCtl.make_slideshow + event `asset_fallback`.
Gate akhir (E-MED-02/03): probe ok + durasi >= `video_min_duration_s`;
gagal -> AssetError("E-MED-02") — media kosong/korup tidak boleh lewat.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from pathlib import Path

import core.ids as ids
import core.paths as paths
from assets.validators import AssetError
from core.blender_ctl import BlenderCtl, BlenderRunError, BlenderUnavailable
from core.config_loader import Settings
from core.contracts import ArtifactKind, ArtifactRef
from core.ffmpeg_ctl import FFmpegCtl, FFmpegError
from core.pollinations_client import PollinationsClient
from core.state.events_repo import EventsRepo

logger = logging.getLogger(__name__)

_STDERR_TAIL = 500  # potongan stderr untuk diagnosis

# Nama jalur (slug chain asset_video tanpa prefix "local:").
_RIG_JALUR = "blender_camera_rig_ffmpeg"
_SLIDESHOW_JALUR = "ffmpeg_slideshow"


def _libx264(codec: str) -> str:
    """Nama encoder ffmpeg: slug config "h264" -> encoder "libx264"."""
    return "libx264" if codec == "h264" else codec


def _has_video_stream(info: dict) -> bool:
    """True bila hasil probe punya minimal satu stream video."""
    return any(s.get("codec_type") == "video" for s in info.get("streams", []))


class VideoFactory:
    """Pabrik video: camera-rig blender -> slideshow ffmpeg + gate durasi."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        blender: BlenderCtl | None = None,
        ffmpeg: FFmpegCtl | None = None,
        client: PollinationsClient | None = None,
    ) -> None:
        self._settings = settings
        self._events = events
        self._blender = blender if blender is not None else BlenderCtl(settings)
        self._ffmpeg = ffmpeg if ffmpeg is not None else FFmpegCtl(settings)
        # Disimpan untuk perluasan jalur placeholder frame; belum dipakai.
        self._client = client

    async def generate(
        self,
        brief: str,
        *,
        rel_path: str,
        images: list[Path] | None = None,
        model_rel: str | None = None,
    ) -> ArtifactRef:
        """Generate satu video ke `rel_path` (jail); return ArtifactRef MP4.

        Raise AssetError("E-MED-02") bila tidak ada jalur yang menghasilkan
        media valid (durasi < minimum / probe gagal / tanpa sumber fallback).
        """
        fps = self._settings.models.blender.video_fps
        out: Path | None = None
        jalur = _RIG_JALUR
        if model_rel is None:
            reason = "model 3D tidak disediakan"
        elif not self._blender.available():
            reason = "blender tidak tersedia"
        else:
            reason = ""
            try:
                out = await self._via_blender_rig(model_rel, rel_path, fps)
            except (BlenderUnavailable, BlenderRunError, FFmpegError, ValueError, OSError) as e:
                reason = f"jalur blender gagal: {type(e).__name__}: {e}"
        if out is None:
            if not images:
                raise AssetError(
                    "E-MED-02", f"video gagal tanpa fallback slideshow; alasan: {reason}"
                )
            await self._events.alog(
                "asset_fallback", "warn", {"reason": reason, "jalur": _SLIDESHOW_JALUR}
            )
            out = await self._ffmpeg.make_slideshow(list(images), rel_path)
            jalur = _SLIDESHOW_JALUR
        # Gate media (E-MED-02/03): probe ok + durasi >= video_min_duration_s.
        min_s = self._settings.verification.media_validation.video_min_duration_s
        try:
            info = await self._ffmpeg.probe(out)
            duration = await self._ffmpeg.duration_s(out)
        except FFmpegError as e:
            raise AssetError("E-MED-02", f"probe video gagal: {e}") from e
        if duration < min_s or not _has_video_stream(info):
            raise AssetError(
                "E-MED-02", f"durasi {duration:.2f}s tidak memenuhi minimum {min_s:g}s"
            )
        sha = await asyncio.to_thread(paths.sha256_file, out)
        return ArtifactRef(
            kind=ArtifactKind.MP4,
            path=rel_path,
            sha256=sha,
            bytes_size=out.stat().st_size,
            validation={"duration_s": duration, "fps": fps, "jalur": jalur},
        )

    # ------------------------------------------------------------------
    # Jalur 1: Blender camera-rig -> frame PNG -> encode image2
    # ------------------------------------------------------------------

    async def _via_blender_rig(self, model_rel: str, rel_out: str, fps: int) -> Path:
        """Skrip orbit kamera blender -> frame PNG -> mp4; raise bila gagal."""
        frames_rel = f"{self._temp_rel()}/frames_{ids.ulid()}"
        script = self._blender.build_video_script(
            model_rel=model_rel, out_dir_rel=frames_rel, frames=fps
        )
        script_path = paths.resolve_write(f"{self._temp_rel()}/rig_{ids.ulid()}.py")
        frames_dir = paths.resolve_write(frames_rel)
        try:
            await asyncio.to_thread(paths.atomic_write_text, script_path, script)
            await self._blender.run_script(script_path)
            if not any(frames_dir.glob("frame_*.png")):
                raise BlenderRunError("blender tidak menghasilkan frame PNG")
            return await self._encode_frames(frames_dir, rel_out, fps=fps)
        finally:
            script_path.unlink(missing_ok=True)
            await asyncio.to_thread(shutil.rmtree, frames_dir, True)

    async def _encode_frames(self, frames_dir: Path, rel_out: str, *, fps: int) -> Path:
        """Rangkai frame_%04d.png -> mp4 h264 yuv420p (runner internal).

        Fresh subprocess ffmpeg `-nostdin` + hard timeout `ffmpeg_encode_s`
        (CONVENTIONS §4.9); output di-encode ke workspace/temp lalu dipindah
        atomik ke jail (mitigasi preventif E-MED-04).
        """
        blender = self._settings.models.blender
        target = paths.resolve_write(rel_out)
        width, height = blender.video_resolution
        out_tmp = paths.resolve_write(
            f"{self._temp_rel()}/rigenc_{ids.ulid()}{Path(rel_out).suffix or '.mp4'}"
        )
        argv = [
            self._settings.nim.lokal.video_encode, "-nostdin", "-y",
            "-framerate", str(fps),
            "-i", str(frames_dir / "frame_%04d.png"),
            "-vf", (
                f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
            ),
            "-c:v", _libx264(blender.video_codec),
            "-pix_fmt", "yuv420p",
            str(out_tmp),
        ]
        try:
            await self._run_ffmpeg(argv)
            paths.ensure_parent(target)
            os.replace(out_tmp, target)  # atomic: masih di filesystem yang sama
            logger.info("video: output tersimpan %s", target.name)
            return target
        finally:
            out_tmp.unlink(missing_ok=True)

    async def _run_ffmpeg(self, argv: list[str]) -> None:
        """Runner subprocess internal: fresh process, hard timeout, reap."""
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
