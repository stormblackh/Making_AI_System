"""trimesh_validator — gate pre-validasi 3D headless sebelum render (E-MED-02).

Rantai cek sesuai EDGE_CASES §3.2: (a) magic bytes `glTF`, (b) load trimesh,
(c) statistik mesh (vertices/faces > 0); watertight & bounds dikumpulkan
sebagai info tambahan untuk log/QA. `trimesh` adalah dependensi OPSIONAL —
diimpor DI DALAM fungsi supaya modul tetap impor-aman di lingkungan minimal
(import gagal -> reasons "trimesh tidak terpasang", bukan crash).
"""

from __future__ import annotations

import logging
from pathlib import Path

from core.config_loader import Settings

logger = logging.getLogger(__name__)

_GLB_MAGIC = b"glTF"  # magic bytes kontainer GLB (konstanta teknis)


class TrimeshValidator:
    """Validator .glb: cek murah dulu (magic), parse penuh kemudian."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def magic_ok(self, path: Path) -> bool:
        """Cek murah magic bytes GLB (tanpa parse, tanpa dependensi)."""
        try:
            with open(path, "rb") as f:
                return f.read(4) == _GLB_MAGIC
        except OSError:
            return False

    def validate(self, path: Path) -> dict:
        """Validasi penuh; return {"ok": bool, "reasons": list[str], "stats": dict}.

        Kriteria ok: magic ok + trimesh load sukses + vertices > 0 + faces > 0.
        Semua kegagalan terkumpul di `reasons` (bukan exception) supaya
        caller bisa memutuskan retry/regenerasi (protokol E-MED-02).
        """
        reasons: list[str] = []
        stats: dict = {
            "n_meshes": 0,
            "vertices": 0,
            "faces": 0,
            "watertight": False,
            "bounds_m": [],
            "file_mb": 0.0,
        }
        if not path.exists():
            reasons.append(f"file tidak ditemukan: {path}")
            return {"ok": False, "reasons": reasons, "stats": stats}
        stats["file_mb"] = round(path.stat().st_size / (1 << 20), 4)
        if not self.magic_ok(path):
            reasons.append("magic bytes bukan glTF")
        # Dependensi opsional: import di dalam fungsi (bukan di level modul).
        try:
            import trimesh
        except ImportError as e:
            reasons.append(f"trimesh tidak terpasang: {e}")
            return {"ok": False, "reasons": reasons, "stats": stats}
        try:
            loaded = trimesh.load(path)
        except Exception as e:  # semua kegagalan parse -> reasons, bukan crash
            reasons.append(f"gagal load mesh: {type(e).__name__}: {e}")
            return {"ok": False, "reasons": reasons, "stats": stats}

        if isinstance(loaded, trimesh.Scene):
            meshes = [g for g in loaded.geometry.values() if isinstance(g, trimesh.Trimesh)]
            bounds = loaded.bounds
        elif isinstance(loaded, trimesh.Trimesh):
            meshes = [loaded]
            bounds = loaded.bounds
        else:
            meshes = []
            bounds = None
        stats["n_meshes"] = len(meshes)
        stats["vertices"] = int(sum(len(m.vertices) for m in meshes))
        stats["faces"] = int(sum(len(m.faces) for m in meshes))
        stats["watertight"] = bool(meshes) and all(m.is_watertight for m in meshes)
        if bounds is not None:
            stats["bounds_m"] = [[float(x) for x in row] for row in bounds]
        if stats["vertices"] == 0:
            reasons.append("mesh tanpa vertices")
        if stats["faces"] == 0:
            reasons.append("mesh tanpa faces")
        ok = not reasons
        logger.info(
            "trimesh: %s ok=%s meshes=%d verts=%d faces=%d watertight=%s",
            path.name,
            ok,
            stats["n_meshes"],
            stats["vertices"],
            stats["faces"],
            stats["watertight"],
        )
        return {"ok": ok, "reasons": reasons, "stats": stats}

    def quick_ok(self, path: Path, max_mb: float | None = None) -> bool:
        """Cek cepat tanpa parse: file ada + magic GLB + ukuran <= max_mb.

        Default max_mb dari settings.nim.media_response_max_mb (batas umum
        aset media). Dipakai untuk gate murah sebelum parse penuh.
        """
        limit_mb = self._settings.nim.media_response_max_mb if max_mb is None else max_mb
        if not path.exists() or not self.magic_ok(path):
            return False
        return path.stat().st_size <= limit_mb * (1 << 20)
