"""Test unit assets/three_d — CI TANPA blender: jalur primitive_mesh WAJIB jalan.

Kasus: tanpa blender -> fallback primitive_mesh (.glb valid, magic ok,
trimesh validate ok, event asset_fallback); validator flaky (gagal 2x lalu
sukses) -> regen tercatat <= regen_max; jalur blender penuh via stub
executable (sukses + gagal-then-fallback); semua jalur gagal -> placeholder
2D (klien di-inject) atau AssetError E-MED-02.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

import core.paths as paths
from assets.three_d import ThreeD
from assets.validators import AssetError
from core.blender_ctl import BlenderCtl
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.state.events_repo import EventsRepo
from core.trimesh_validator import TrimeshValidator


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable (tempfile + os.chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


def _glb_fixture(tmp_path: Path) -> Path:
    """Fixture .glb valid via trimesh (dipakai stub blender)."""
    import trimesh

    fixture = tmp_path / "fixture.glb"
    trimesh.Scene(trimesh.creation.box(extents=(1.0, 1.0, 1.0))).export(fixture)
    return fixture


def _glb_stub_body(glb_fixture: Path, log_path: Path) -> str:
    """Stub blender: salin fixture GLB ke OUT_PATH skrip bpy + catat skripnya."""
    return rf'''#!/bin/sh
# Stub blender untuk test MAIS: salin fixture GLB ke OUT_PATH skrip bpy.
script=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--python" ]; then script="$a"; break; fi
  prev="$a"
done
out=$(sed -n 's/^OUT_PATH = r"\(.*\)"/\1/p' "$script")
cat "$script" > "{log_path}"
cp "{glb_fixture}" "$out"
echo 'MAIS_JSON: {{"ok": true, "path": "'"$out"'"}}'
exit 0
'''


def _payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event (JSON string di kolom payload) urut kronologis."""
    rows = events.recent(kind=kind, limit=20)  # terbaru dulu -> dibalik
    return [json.loads(r["payload"]) for r in rows][::-1]


def _dead_blender(settings: Settings) -> BlenderCtl:
    """BlenderCtl dengan binary yang PASTI tidak ada (env-independen).

    w6: mesin dev user memiliki blender asli — test 'tanpa blender' tidak
    boleh bergantung pada lingkungan (bug portabilitas ditemukan di laptop
    pemilik repo). Inject binary mati membuat jalur deterministik.
    """
    return BlenderCtl(settings, binary="/tidak-ada/blender-mais-test")


async def test_fallback_primitive_mesh_no_blender(
    settings: Settings, events: EventsRepo, tmp_root: Path
) -> None:
    """Tanpa blender -> jalur primitive_mesh: .glb valid + event asset_fallback."""
    blender = _dead_blender(settings)
    assert blender.available() is False  # dipaksa lewat binary mati
    factory = ThreeD(settings, events, blender=blender)

    ref = await factory.generate(
        "crate kayu untuk dungeon", rel_path="workspace/assets/models/prop.glb"
    )

    target = paths.resolve_write("workspace/assets/models/prop.glb")
    assert target.exists()
    assert target.read_bytes()[:4] == b"glTF"  # magic ok
    report = TrimeshValidator(settings).validate(target)
    assert report["ok"] is True
    assert report["stats"]["vertices"] > 0 and report["stats"]["faces"] > 0
    # ArtifactRef GLB: hash/ukuran via core.paths + info jalur fallback.
    assert ref.kind == ArtifactKind.GLB
    assert ref.path == "workspace/assets/models/prop.glb"
    assert ref.sha256 == paths.sha256_file(target)
    assert ref.bytes_size == target.stat().st_size
    assert ref.validation["jalur"] == "primitive_mesh"
    assert ref.validation["fallback"] is True
    assert ref.validation["mesh_stats"]["vertices"] > 0
    # Satu event fallback (blender tidak tersedia); tidak ada regen.
    fallbacks = _payloads(events, "asset_fallback")
    assert len(fallbacks) == 1
    assert fallbacks[0]["jalur"] == "primitive_mesh"
    assert "blender" in fallbacks[0]["reason"]
    assert _payloads(events, "asset_regenerated") == []


async def test_fallback_regen_flaky_validate(
    settings: Settings, events: EventsRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validator gagal 2x lalu sukses -> regen tercatat (<= regen_max)."""
    regen_max = settings.verification.asset_3d.regen_max
    validator = TrimeshValidator(settings)
    real_validate = validator.validate
    calls = {"n": 0}

    def flaky(path: Path) -> dict:
        calls["n"] += 1
        if calls["n"] <= 2:
            return {"ok": False, "reasons": [f"stub korup #{calls['n']}"], "stats": {}}
        return real_validate(path)

    monkeypatch.setattr(validator, "validate", flaky)
    factory = ThreeD(
        settings, events, mesh_validator=validator, blender=_dead_blender(settings)
    )

    ref = await factory.generate("barel kayu", rel_path="workspace/assets/models/barel.glb")

    assert ref.kind == ArtifactKind.GLB
    assert ref.validation["jalur"] == "primitive_mesh"
    assert calls["n"] == 3
    regen = _payloads(events, "asset_regenerated")
    assert len(regen) == 2 <= regen_max
    assert [r["attempt"] for r in regen] == [1, 2]
    assert "stub korup" in regen[0]["reason"]


async def test_blender_jalur_1_stub_success(
    settings: Settings,
    events: EventsRepo,
    tmp_root: Path,
    tmp_path: Path,
) -> None:
    """Jalur 1 via stub blender: GLB tersalin, brief 'crate' -> primitive cube."""
    log = tmp_path / "script.log"
    stub = _write_stub(_glb_stub_body(_glb_fixture(tmp_path), log))
    blender = BlenderCtl(settings, binary=str(stub))
    assert blender.available() is True
    factory = ThreeD(settings, events, blender=blender)

    ref = await factory.generate("crate kayu", rel_path="workspace/assets/models/crate.glb")

    target = paths.resolve_write("workspace/assets/models/crate.glb")
    assert target.exists() and target.read_bytes()[:4] == b"glTF"
    assert ref.kind == ArtifactKind.GLB
    assert ref.validation["jalur"] == "blender_mcp_geometry_nodes"
    assert ref.validation["fallback"] is False
    assert ref.validation["primitive"] == "cube"
    # Skrip bpy yang dijalankan blender memilih cube dari brief "crate".
    assert "primitive_cube_add" in log.read_text(encoding="utf-8")
    # Jalur 1 sukses -> tidak boleh ada event fallback/regen.
    assert _payloads(events, "asset_fallback") == []
    assert _payloads(events, "asset_regenerated") == []
    # Skrip kerja dibersihkan dari workspace/temp.
    assert not list((tmp_root / "workspace" / "temp").glob("gnodes_*"))


async def test_blender_fail_falls_back_to_primitive_mesh(
    settings: Settings, events: EventsRepo
) -> None:
    """Stub blender selalu gagal -> regen habis -> fallback primitive_mesh."""
    regen_max = settings.verification.asset_3d.regen_max
    stub = _write_stub('#!/bin/sh\necho "export glb gagal: no GPU" >&2\nexit 3\n')
    factory = ThreeD(settings, events, blender=BlenderCtl(settings, binary=str(stub)))

    ref = await factory.generate("rock", rel_path="workspace/assets/models/rock.glb")

    assert ref.kind == ArtifactKind.GLB
    assert ref.validation["jalur"] == "primitive_mesh"
    # Jalur 1 diulang maks regen_max sebelum menyerah ke fallback.
    regen = _payloads(events, "asset_regenerated")
    assert len(regen) == regen_max
    assert "blender gagal" in regen[0]["reason"]
    fallbacks = _payloads(events, "asset_fallback")
    assert len(fallbacks) == 1 and fallbacks[0]["jalur"] == "primitive_mesh"


async def test_placeholder_2d_last_resort(
    settings: Settings,
    events: EventsRepo,
) -> None:
    """Fallback mesh gagal total + klien di-inject -> placeholder PNG 2D."""

    class _OkClient:
        async def generate_image(
            self, prompt: str, *, rel_path: str, params_key: str = "flux_schnell"
        ) -> Path:
            target = paths.resolve_write(rel_path)
            paths.atomic_write_bytes(target, b"\x89PNG\r\n\x1a\n" + b"placeholder" * 512)
            return target

    validator = TrimeshValidator(settings)
    validator.validate = lambda path: {  # type: ignore[method-assign]
        "ok": False, "reasons": ["stub selalu gagal"], "stats": {}
    }
    factory = ThreeD(settings, events, mesh_validator=validator, client=_OkClient())  # type: ignore[arg-type]

    ref = await factory.generate(
        "pet rock", rel_path="workspace/assets/models/petrock.glb", primitive="sphere"
    )

    # Delivery berubah jadi PNG di samping target .glb.
    assert ref.kind == ArtifactKind.PNG
    assert ref.path == "workspace/assets/models/petrock.png"
    assert ref.validation["placeholder"] is True
    assert ref.validation["jalur"] == "2d_placeholder"
    assert paths.resolve_write("workspace/assets/models/petrock.png").exists()
    # Dua fallback berjenjang: primitive_mesh lalu placeholder 2D.
    assert [f["jalur"] for f in _payloads(events, "asset_fallback")] == [
        "primitive_mesh",
        "2d_placeholder",
    ]


async def test_all_jalur_fail_no_client(
    settings: Settings, events: EventsRepo
) -> None:
    """Semua jalur gagal tanpa klien placeholder -> AssetError E-MED-02."""
    regen_max = settings.verification.asset_3d.regen_max
    validator = TrimeshValidator(settings)
    validator.validate = lambda path: {  # type: ignore[method-assign]
        "ok": False, "reasons": ["stub gagal"], "stats": {}
    }
    factory = ThreeD(
        settings, events, mesh_validator=validator, blender=_dead_blender(settings)
    )

    with pytest.raises(AssetError) as excinfo:
        await factory.generate("menara", rel_path="workspace/assets/models/menara.glb")
    assert excinfo.value.reason == "E-MED-02"
    # Jalur 2 diulang maks regen_max (jalur 1 dilewati: blender tak ada).
    assert len(_payloads(events, "asset_regenerated")) == regen_max
