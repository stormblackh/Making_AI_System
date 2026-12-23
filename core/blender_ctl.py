"""blender_ctl — kontrol Blender headless: render 3D + video orbit (E-MED-01/02).

Dua bagian terpisah:
1. Runner subprocess — `run_script` mengeksekusi `blender --background
   --factory-startup --python <skrip>` dengan hard timeout
   `settings.nim.timeouts.blender_render_s`; binary hilang ->
   BlenderUnavailable; exit != 0 / timeout -> BlenderRunError(stderr_tail).
   Output diambil dari marker `MAIS_JSON: {...}` via `parse_markers`.
2. Builder skrip murni — `build_*_script` MENGEMBALIKAN string skrip
   python-bpy (tidak menjalankan blender); path absolut target di-resolve
   via core.paths SAAT MEMBANGUN sehingga PathViolation terjadi sebelum
   subprocess spawn. `--factory-startup` adalah arg CLI (tidak ada di skrip).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from pathlib import Path

import core.paths as paths
from core.config_loader import Settings

logger = logging.getLogger(__name__)

_STDERR_TAIL = 500  # potongan stderr untuk diagnosis
_MARKER_PREFIX = "MAIS_JSON:"

# Pemetaan nama primitive -> operator bpy (konstanta teknis API bpy).
_PRIMITIVES: dict[str, str] = {
    "cube": 'bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0.0, 0.0, 0.0))',
    "sphere": 'bpy.ops.mesh.primitive_uv_sphere_add(radius=1.0, location=(0.0, 0.0, 0.0))',
    "cylinder": (
        'bpy.ops.mesh.primitive_cylinder_add(radius=1.0, depth=2.0, location=(0.0, 0.0, 0.0))'
    ),
    "plane": 'bpy.ops.mesh.primitive_plane_add(size=2.0, location=(0.0, 0.0, 0.0))',
    "monkey": 'bpy.ops.mesh.primitive_monkey_add(size=2.0, location=(0.0, 0.0, 0.0))',
}


class BlenderUnavailable(Exception):
    """Binary blender tidak ditemukan — jalur 3D lokal tidak bisa berjalan."""


class BlenderRunError(Exception):
    """Eksekusi blender gagal: exit != 0 atau timeout (E-MED-01)."""

    def __init__(self, stderr_tail: str) -> None:
        self.stderr_tail = stderr_tail
        super().__init__(f"blender gagal: {stderr_tail}")


class BlenderCtl:
    """Kontrol async Blender headless + pabrik skrip python-bpy."""

    def __init__(self, settings: Settings, *, binary: str | None = None) -> None:
        self._settings = settings
        self._binary = binary

    # ------------------------------------------------------------------
    # Deteksi binary & runner subprocess
    # ------------------------------------------------------------------

    def available(self) -> bool:
        """True bila binary blender (token pertama nim.lokal.blender_mcp) ada."""
        candidate = self._binary or self._settings.nim.lokal.blender_mcp.split()[0]
        return shutil.which(candidate) is not None

    async def run_script(
        self,
        script_path: Path,
        *,
        timeout_s: int | None = None,
        args: list[str] | None = None,
    ) -> str:
        """Jalankan skrip bpy headless; kembalikan stdout penuh.

        Raise BlenderUnavailable bila binary hilang, BlenderRunError bila
        exit != 0 atau timeout (proses di-kill lalu di-reap).
        """
        first_token = self._settings.nim.lokal.blender_mcp.split()[0]
        binary = self._binary or shutil.which(first_token)
        if binary is None:
            raise BlenderUnavailable(f"binary blender tidak ditemukan: {first_token}")
        timeout = (
            float(self._settings.nim.timeouts.blender_render_s)
            if timeout_s is None
            else float(timeout_s)
        )
        argv = [
            binary,
            "--background",
            "--factory-startup",
            "--python", str(script_path),
            *(args or []),
        ]
        logger.info("blender: jalankan %s (timeout %gs)", script_path.name, timeout)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise BlenderUnavailable(f"binary blender hilang saat spawn: {binary}") from e
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()  # reap manual, jangan tunggu reaper
            raise BlenderRunError(f"timeout {timeout:g}s (E-MED-01)") from None
        if proc.returncode != 0:
            tail = stderr.decode("utf-8", "replace")[-_STDERR_TAIL:].strip()
            raise BlenderRunError(f"exit={proc.returncode}: {tail}")
        return stdout.decode("utf-8", "replace")

    def parse_markers(self, stdout: str) -> list[dict]:
        """Kumpulkan seluruh baris `MAIS_JSON: {...}` menjadi list[dict].

        Baris marker dengan JSON rusak / bukan objek diabaikan (bukan error) —
        stdout blender penuh noise log sehingga parsing harus toleran.
        """
        markers: list[dict] = []
        for line in stdout.splitlines():
            stripped = line.strip()
            if not stripped.startswith(_MARKER_PREFIX):
                continue
            payload = stripped[len(_MARKER_PREFIX):].strip()
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                logger.debug("blender: marker MAIS_JSON rusak diabaikan: %.80s", payload)
                continue
            if isinstance(obj, dict):
                markers.append(obj)
        return markers

    # ------------------------------------------------------------------
    # Builder skrip python-bpy (murni string, TANPA menjalankan blender)
    # ------------------------------------------------------------------

    def build_glb_export_script(
        self, *, target_rel: str, primitive: str = "cube", subdivisions: int = 2
    ) -> str:
        """Skrip bpy: primitive mesh + subsurf -> export GLB -> marker hasil."""
        if primitive not in _PRIMITIVES:
            raise ValueError(
                f"primitive tidak dikenal: {primitive!r} (pilih: {sorted(_PRIMITIVES)})"
            )
        out_abs = paths.resolve_write(target_rel)  # PathViolation fail-fast di sini
        script = f'''# Skrip bpy MAIS — export GLB primitive (dibangun otomatis BlenderCtl).
# Dijalankan via BlenderCtl.run_script (blender --background --python <skrip ini>).
import bpy
import json

bpy.ops.wm.read_factory_settings(use_empty=True)

# Buat primitive mesh sesuai parameter pabrik (fallback E-MED-02).
{_PRIMITIVES[primitive]}
obj = bpy.context.active_object
obj.name = "mais_asset"

# Modifier subsurf: penghalusan permukaan agar siluet tidak pecah.
subsurf = obj.modifiers.new(name="MAIS_subsurf", type="SUBSURF")
subsurf.levels = {subdivisions}
subsurf.render_levels = {subdivisions}

# Export GLB ke path absolut jail yang sudah divalidasi sebelum spawn.
OUT_PATH = r"{out_abs}"
bpy.ops.export_scene.gltf(filepath=OUT_PATH, export_format="GLB")

print("{_MARKER_PREFIX}" + json.dumps({{"ok": True, "path": OUT_PATH}}))
'''
        logger.debug("blender: skrip export GLB dibangun untuk %s", out_abs.name)
        return script

    def build_render_script(
        self,
        *,
        model_rel: str,
        out_dir_rel: str,
        angles: list[int] | None = None,
        elevation: int | None = None,
        px: int | None = None,
        samples: int | None = None,
    ) -> str:
        """Skrip bpy: import GLB -> kamera per sudut (azimuth+elevasi) -> PNG/angka.

        Default angka dari settings.models.blender (render_angles,
        render_elevation) dan settings.verification.asset_3d.render
        (px, samples).
        """
        model_abs = paths.resolve_read(model_rel)
        out_abs = paths.resolve_write(out_dir_rel)
        blender = self._settings.models.blender
        render = self._settings.verification.asset_3d.render
        angles = list(angles) if angles is not None else list(blender.render_angles)
        elevation = elevation if elevation is not None else blender.render_elevation
        px = px if px is not None else render.px
        samples = samples if samples is not None else render.samples
        script = f'''# Skrip bpy MAIS — render multi-sudut GLB (dibangun otomatis BlenderCtl).
# Dijalankan via BlenderCtl.run_script (blender --background --python <skrip ini>).
import bpy
import json
import math
import os

bpy.ops.wm.read_factory_settings(use_empty=True)

MODEL_PATH = r"{model_abs}"
OUT_DIR = r"{out_abs}"
ANGLES = {angles!r}
ELEVATION = {elevation}
PX = {px}
SAMPLES = {samples}
RADIUS = 4.0  # jarak kamera dari origin (unit meter scene bpy)

os.makedirs(OUT_DIR, exist_ok=True)
bpy.ops.import_scene.gltf(filepath=MODEL_PATH)

# Cahaya matahari netral agar silhouette terbaca rubrik vision.
bpy.ops.object.light_add(type="SUN", location=(3.0, -4.0, 5.0))
bpy.context.object.data.energy = 3.0

# Empty target di origin + kamera TRACK_TO: arah bidik selalu benar.
bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.0, 0.0))
target = bpy.context.active_object
bpy.ops.object.camera_add(location=(RADIUS, 0.0, 0.0))
cam = bpy.context.active_object
track = cam.constraints.new(type="TRACK_TO")
track.target = target
bpy.context.scene.camera = cam

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = SAMPLES
scene.render.resolution_x = PX
scene.render.resolution_y = PX
scene.render.image_settings.file_format = "PNG"

for az in ANGLES:
    rad = math.radians(az)
    elev = math.radians(ELEVATION)
    cam.location = (
        RADIUS * math.cos(elev) * math.sin(rad),
        RADIUS * math.cos(elev) * math.cos(rad),
        RADIUS * math.sin(elev),
    )
    out_png = os.path.join(OUT_DIR, "render_%03d.png" % az)
    scene.render.filepath = out_png
    bpy.ops.render.render(write_still=True)
    print("{_MARKER_PREFIX}" + json.dumps({{"ok": True, "angle": az, "path": out_png}}))
'''
        logger.debug(
            "blender: skrip render dibangun (%d sudut, px=%d, samples=%d)", len(angles), px, samples
        )
        return script

    def build_video_script(
        self,
        *,
        model_rel: str,
        out_dir_rel: str,
        frames: int | None = None,
        elevation: int | None = None,
        width: int | None = None,
        height: int | None = None,
        samples: int | None = None,
    ) -> str:
        """Skrip bpy: kamera orbit N frame -> PNG sequence frame_####.png.

        Sequence dirangkai FFmpegCtl.encode_video_h264 menjadi mp4.
        Default: frames = video_fps (orbit 1 detik), width/height =
        video_resolution, elevation = render_elevation, samples dari
        settings.verification.asset_3d.render.
        """
        model_abs = paths.resolve_read(model_rel)
        out_abs = paths.resolve_write(out_dir_rel)
        blender = self._settings.models.blender
        render = self._settings.verification.asset_3d.render
        frames = frames if frames is not None else blender.video_fps
        elevation = elevation if elevation is not None else blender.render_elevation
        width = width if width is not None else blender.video_resolution[0]
        height = height if height is not None else blender.video_resolution[1]
        samples = samples if samples is not None else render.samples
        if frames < 1:
            raise ValueError(f"frames harus >= 1, dapat {frames}")
        script = f'''# Skrip bpy MAIS — orbit kamera N frame (dibangun otomatis BlenderCtl).
# Output: PNG sequence frame_####.png di OUT_DIR (dirangkai FFmpeg jadi mp4).
# Dijalankan via BlenderCtl.run_script (blender --background --python <skrip ini>).
import bpy
import json
import math
import os

bpy.ops.wm.read_factory_settings(use_empty=True)

MODEL_PATH = r"{model_abs}"
OUT_DIR = r"{out_abs}"
FRAMES = {frames}
ELEVATION = {elevation}
WIDTH = {width}
HEIGHT = {height}
SAMPLES = {samples}
RADIUS = 4.0  # jarak kamera orbit (unit meter scene bpy)

os.makedirs(OUT_DIR, exist_ok=True)
bpy.ops.import_scene.gltf(filepath=MODEL_PATH)
bpy.ops.object.light_add(type="SUN", location=(3.0, -4.0, 5.0))
bpy.context.object.data.energy = 3.0
bpy.ops.object.empty_add(type="PLAIN_AXES", location=(0.0, 0.0, 0.0))
target = bpy.context.active_object
bpy.ops.object.camera_add(location=(RADIUS, 0.0, 0.0))
cam = bpy.context.active_object
track = cam.constraints.new(type="TRACK_TO")
track.target = target
bpy.context.scene.camera = cam

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.samples = SAMPLES
scene.render.resolution_x = WIDTH
scene.render.resolution_y = HEIGHT
scene.render.image_settings.file_format = "PNG"

# Satu putaran penuh 360 derajat dibagi rata ke FRAMES frame.
for f in range(1, FRAMES + 1):
    az = 360.0 * (f - 1) / FRAMES
    rad = math.radians(az)
    elev = math.radians(ELEVATION)
    cam.location = (
        RADIUS * math.cos(elev) * math.sin(rad),
        RADIUS * math.cos(elev) * math.cos(rad),
        RADIUS * math.sin(elev),
    )
    scene.frame_set(f)
    scene.render.filepath = os.path.join(OUT_DIR, "frame_%04d.png" % f)
    bpy.ops.render.render(write_still=True)

print("{_MARKER_PREFIX}" + json.dumps({{"ok": True, "frames": FRAMES, "out_dir": OUT_DIR}}))
'''
        logger.debug("blender: skrip video orbit dibangun (%d frame)", frames)
        return script
