"""three_d — pabrik aset 3D: Blender -> primitive mesh trimesh -> placeholder 2D.

Tiga jalur berjenjang (ARCHITECTURE §6.6, EDGE_CASES §3.2 E-MED-02):
  1. Blender headless (bila tersedia): skrip export GLB dibangun BlenderCtl,
     primitive dipilih dari brief (crate/chest -> cube, barrel/tree/rock ->
     cylinder, default cube); gagal validasi mesh -> regen maks
     `regen_max` dengan primitive berbeda + event `asset_regenerated`.
  2. Fallback `local:primitive_mesh` (blender tak ada ATAU jalur 1 habis):
     mesh primitif trimesh (box/sphere/cylinder sesuai hash brief) di-export
     .glb ke workspace/temp lalu dipindah atomik; event `asset_fallback`.
     Jalur ini WAJIB jalan di CI tanpa blender.
  3. Placeholder 2D (opsional; hanya bila klien pollinations di-inject dan
     jalur 2 juga gagal): gambar placeholder supaya misi tetap berjalan.
Seluruh jalur gagal -> AssetError("E-MED-02").
"""

from __future__ import annotations

import asyncio
import logging
import zlib
from pathlib import Path

import core.ids as ids
import core.paths as paths
from assets.art2d import chain_params_keys
from assets.validators import AssetError
from core.blender_ctl import BlenderCtl, BlenderRunError, BlenderUnavailable
from core.config_loader import Settings
from core.contracts import ArtifactKind, ArtifactRef
from core.pollinations_client import ImageGenerationError, PollinationsClient
from core.state.events_repo import EventsRepo
from core.trimesh_validator import TrimeshValidator

logger = logging.getLogger(__name__)

# Rotasi primitive untuk mutasi regen (semua dikenal Blender & trimesh).
_PRIMITIVE_ORDER = ("cube", "cylinder", "sphere")
# Kata kunci brief -> primitive silinder; selain itu cube (crate/chest cube).
_BRIEF_CYLINDER = ("barrel", "tree", "rock")
# Nama bentuk mesh trimesh untuk jalur primitive_mesh.
_FALLBACK_SHAPES = ("box", "sphere", "cylinder")
_SHAPE_BY_PRIMITIVE = {"cube": "box", "sphere": "sphere", "cylinder": "cylinder"}


class ThreeD:
    """Pabrik mesh 3D: jalur blender -> fallback trimesh -> placeholder 2D."""

    def __init__(
        self,
        settings: Settings,
        events: EventsRepo,
        *,
        blender: BlenderCtl | None = None,
        mesh_validator: TrimeshValidator | None = None,
        client: PollinationsClient | None = None,
    ) -> None:
        self._settings = settings
        self._events = events
        self._blender = blender if blender is not None else BlenderCtl(settings)
        self._mesh = mesh_validator if mesh_validator is not None else TrimeshValidator(settings)
        # Klien None -> jalur placeholder 2D dimatikan (delivery tetap .glb/AssetError).
        self._client = client

    async def generate(
        self, brief: str, *, rel_path: str, primitive: str | None = None
    ) -> ArtifactRef:
        """Generate satu aset 3D ke `rel_path` (jail); return ArtifactRef.

        Raise AssetError("E-MED-02") bila seluruh jalur gagal dan tidak ada
        klien placeholder yang tersedia.
        """
        ref, reason = await self._via_blender(brief, rel_path, primitive)
        if ref is not None:
            return ref
        ref, mesh_reason = await self._via_primitive_mesh(brief, rel_path, primitive, reason)
        if ref is not None:
            return ref
        placeholder = await self._placeholder_2d(brief, rel_path, mesh_reason)
        if placeholder is not None:
            return placeholder
        raise AssetError("E-MED-02", f"3D gagal semua jalur; terakhir: {mesh_reason}")

    # ------------------------------------------------------------------
    # Jalur 1: Blender headless
    # ------------------------------------------------------------------

    async def _via_blender(
        self, brief: str, rel_path: str, primitive: str | None
    ) -> tuple[ArtifactRef | None, str]:
        """Skrip export GLB via blender + validasi mesh; None + alasan bila gagal."""
        if not self._blender.available():
            return None, "blender tidak tersedia"
        regen_max = self._settings.verification.asset_3d.regen_max
        reason = "belum ada percobaan"
        for attempt in range(1, regen_max + 1):
            prim = self._pick_primitive(brief, primitive, attempt)
            try:
                script = self._blender.build_glb_export_script(
                    target_rel=rel_path, primitive=prim
                )
            except ValueError as e:
                # Primitive tak dikenal bpy: tidak ada gunanya diulang di jalur ini.
                return None, f"parameter blender ilegal: {e}"
            script_path = paths.resolve_write(f"{self._temp_rel()}/gnodes_{ids.ulid()}.py")
            await asyncio.to_thread(paths.atomic_write_text, script_path, script)
            try:
                await self._blender.run_script(script_path)
            except BlenderUnavailable as e:
                # Binary hilang di tengah jalan: langsung ke fallback mesh.
                return None, f"blender hilang: {e}"
            except BlenderRunError as e:
                reason = f"blender gagal: {e}"
            else:
                ok, why, stats = await self._validate_glb(rel_path)
                if ok:
                    ref = await self._build_ref(
                        rel_path, "blender_mcp_geometry_nodes", prim, stats, fallback=False
                    )
                    return ref, ""
                reason = why
            finally:
                script_path.unlink(missing_ok=True)
            await self._events.alog(
                "asset_regenerated",
                "warn",
                {"rel_path": rel_path, "attempt": attempt, "reason": reason},
            )
        return None, reason

    # ------------------------------------------------------------------
    # Jalur 2: primitive mesh trimesh (fallback, WAJIB jalan tanpa blender)
    # ------------------------------------------------------------------

    async def _via_primitive_mesh(
        self, brief: str, rel_path: str, primitive: str | None, reason: str
    ) -> tuple[ArtifactRef | None, str]:
        """Mesh primitif trimesh -> GLB; None + alasan bila seluruh regen gagal."""
        await self._events.alog(
            "asset_fallback", "warn", {"reason": reason, "jalur": "primitive_mesh"}
        )
        regen_max = self._settings.verification.asset_3d.regen_max
        target = paths.resolve_write(rel_path)
        last = reason
        for attempt in range(1, regen_max + 1):
            shape = self._fallback_shape(brief, primitive, attempt)
            tmp = paths.resolve_write(f"{self._temp_rel()}/prim_{ids.ulid()}.glb")
            try:
                await asyncio.to_thread(self._export_primitive, shape, tmp)
                data = await asyncio.to_thread(tmp.read_bytes)
                await asyncio.to_thread(paths.atomic_write_bytes, target, data)
            except Exception as e:  # ekspor trimesh gagal -> coba bentuk lain
                tmp.unlink(missing_ok=True)
                last = f"ekspor primitive gagal: {e}"
                await self._events.alog(
                    "asset_regenerated",
                    "warn",
                    {"rel_path": rel_path, "attempt": attempt, "reason": last},
                )
                continue
            finally:
                tmp.unlink(missing_ok=True)
            ok, why, stats = await self._validate_glb(rel_path)
            if ok:
                ref = await self._build_ref(
                    rel_path, "primitive_mesh", shape, stats, fallback=True
                )
                return ref, ""
            last = why
            await self._events.alog(
                "asset_regenerated",
                "warn",
                {"rel_path": rel_path, "attempt": attempt, "reason": last},
            )
        return None, last

    def _export_primitive(self, shape: str, out_path: Path) -> None:
        """Bentuk mesh primitif + export .glb (sinkron; dipanggil via to_thread).

        trimesh adalah dependensi OPSIONAL — diimpor lokal supaya kegagalan
        impor terjadi sebagai exception biasa yang ditangkap alur regen.
        """
        import trimesh

        if shape == "sphere":
            mesh = trimesh.creation.icosphere(subdivisions=2, radius=1.0)
        elif shape == "cylinder":
            mesh = trimesh.creation.cylinder(radius=0.5, height=1.6)
        else:
            mesh = trimesh.creation.box(extents=(1.2, 1.2, 1.2))
        trimesh.Scene(mesh).export(out_path)

    def _fallback_shape(self, brief: str, primitive: str | None, attempt: int) -> str:
        """Bentuk mesh jalur 2: param eksplisit > hash brief; rotasi per attempt."""
        if primitive is not None:
            base = _SHAPE_BY_PRIMITIVE.get(primitive, "box")
        else:
            # Hash stabil (crc32, bukan hash() yang di-salt per proses).
            idx = zlib.crc32(brief.encode("utf-8")) % len(_FALLBACK_SHAPES)
            base = _FALLBACK_SHAPES[idx]
        pos = _FALLBACK_SHAPES.index(base) if base in _FALLBACK_SHAPES else 0
        return _FALLBACK_SHAPES[(pos + attempt - 1) % len(_FALLBACK_SHAPES)]

    # ------------------------------------------------------------------
    # Jalur 3: placeholder 2D (opsional)
    # ------------------------------------------------------------------

    async def _placeholder_2d(
        self, brief: str, rel_path: str, reason: str
    ) -> ArtifactRef | None:
        """Placeholder 2D supaya delivery tetap ada; None bila tidak memungkinkan.

        Hanya aktif bila klien pollinations di-inject. File PNG ditulis di
        samping target .glb (suffix diganti .png) supaya tipe file sesuai isi.
        """
        if self._client is None:
            return None
        keys = chain_params_keys(self._settings)
        if not keys:
            logger.warning("placeholder 2D dilewati: chain asset_2d kosong")
            return None
        png_rel = str(Path(rel_path).with_suffix(".png"))
        try:
            await self._client.generate_image(
                f"concept art placeholder: {brief}", rel_path=png_rel, params_key=keys[0]
            )
        except ImageGenerationError as e:
            logger.warning("placeholder 2D gagal: %s", e.detail)
            return None
        await self._events.alog(
            "asset_fallback", "warn", {"reason": reason, "jalur": "2d_placeholder"}
        )
        target = paths.resolve_write(png_rel)
        sha = await asyncio.to_thread(paths.sha256_file, target)
        return ArtifactRef(
            kind=ArtifactKind.PNG,
            path=png_rel,
            sha256=sha,
            bytes_size=target.stat().st_size,
            validation={"placeholder": True, "jalur": "2d_placeholder"},
        )

    # ------------------------------------------------------------------
    # Utilitas bersama
    # ------------------------------------------------------------------

    async def _validate_glb(self, rel_path: str) -> tuple[bool, str, dict]:
        """Gate .glb: mesh_validator.validate (termasuk cek magic) via to_thread."""
        target = paths.resolve_write(rel_path)
        report = await asyncio.to_thread(self._mesh.validate, target)
        magic = await asyncio.to_thread(self._mesh.magic_ok, target)
        if report["ok"] and magic:
            return True, "", report["stats"]
        if not magic:
            return False, "magic bytes bukan glTF", report["stats"]
        why = "; ".join(report["reasons"]) or "validasi mesh gagal"
        return False, why, report["stats"]

    def _pick_primitive(self, brief: str, primitive: str | None, attempt: int) -> str:
        """Primitive bpy percobaan ke-`attempt`: brief/param + rotasi mutasi."""
        base = primitive if primitive is not None else self._brief_primitive(brief)
        pos = _PRIMITIVE_ORDER.index(base) if base in _PRIMITIVE_ORDER else 0
        return _PRIMITIVE_ORDER[(pos + attempt - 1) % len(_PRIMITIVE_ORDER)]

    def _brief_primitive(self, brief: str) -> str:
        """Pilihan primitive dari kata kunci brief (default cube)."""
        text = brief.lower()
        if any(k in text for k in _BRIEF_CYLINDER):
            return "cylinder"
        return "cube"

    async def _build_ref(
        self, rel_path: str, jalur: str, shape: str, stats: dict, *, fallback: bool
    ) -> ArtifactRef:
        """ArtifactRef GLB + sha256/ukuran via core.paths."""
        target = paths.resolve_write(rel_path)
        sha = await asyncio.to_thread(paths.sha256_file, target)
        return ArtifactRef(
            kind=ArtifactKind.GLB,
            path=rel_path,
            sha256=sha,
            bytes_size=target.stat().st_size,
            validation={
                "jalur": jalur,
                "primitive": shape,
                "fallback": fallback,
                "mesh_stats": stats,
            },
        )

    def _temp_rel(self) -> str:
        """Direktori kerja sementara (workspace/temp) relatif root, dari settings."""
        return f"{self._settings.paths.workspace.rstrip('/')}/temp"
