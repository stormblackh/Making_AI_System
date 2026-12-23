"""tests/chaos/test_e_med_02_glb_regen.py — chaos E-MED-02: .glb korup.

Skenario (EDGE_CASES §3.2): hasil export mesh gagal validasi berulang.

Yang dikunci regresi:
  (1) mesh_validator FAKE gagal 2x ({"ok": False, "reasons": ["corrupt"]})
      lalu sukses — jalur primitive_mesh (blender tidak tersedia) harus
      menuntaskan generate SETELAH regenerasi: event ``asset_regenerated``
      muncul >= 2 dan <= ``regen_max`` (payload attempt), file .glb akhir
      valid menurut TrimeshValidator ASLI (magic_ok + faces > 0);
  (2) validator selalu gagal -> seluruh regen habis -> ``AssetError``
      reason "E-MED-02" (client=None -> placeholder 2D dimatikan).

Offline: trimesh lokal (dependensi opsional terpasang), tanpa blender —
stub ``available() -> False`` membuat jalur 1 deterministik dilewati.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import core.paths as paths
from assets.three_d import ThreeD
from assets.validators import AssetError
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.state.events_repo import EventsRepo
from core.trimesh_validator import TrimeshValidator

_REGEN_REL = "workspace/assets/models/chaos_regen.glb"
_HABIS_REL = "workspace/assets/models/chaos_habis.glb"


class _NoBlender:
    """Stub BlenderCtl: binary tidak ada -> jalur 1 dilewati deterministik."""

    def available(self) -> bool:
        return False


def _payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    rows = events.recent(kind=kind, limit=20)
    return [json.loads(r["payload"]) for r in rows][::-1]


async def test_glb_regen_setelah_validasi_gagal_dua_kali(
    settings: Settings, events: EventsRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validator gagal 2x lalu sukses -> regen ke-3 lolos, file valid."""
    regen_max = settings.verification.asset_3d.regen_max
    validator = TrimeshValidator(settings)
    real_validate = validator.validate
    calls = {"n": 0}

    def flaky(path: Path) -> dict:
        calls["n"] += 1
        if calls["n"] <= 2:  # dua export pertama "korup"
            return {"ok": False, "reasons": ["corrupt"], "stats": {}}
        return real_validate(path)  # regen ke-3: mesh nyata -> ok, faces > 0

    monkeypatch.setattr(validator, "validate", flaky)
    factory = ThreeD(
        settings, events, blender=_NoBlender(), mesh_validator=validator, client=None
    )

    ref = await factory.generate("crate kayu korup", rel_path=_REGEN_REL)

    # Sukses via jalur primitive_mesh setelah regenerasi.
    assert ref.kind == ArtifactKind.GLB
    assert ref.path == _REGEN_REL
    assert ref.validation["jalur"] == "primitive_mesh"
    assert ref.validation["fallback"] is True
    assert ref.validation["mesh_stats"]["faces"] > 0
    assert calls["n"] == 3  # gagal 2x, sukses pada percobaan ke-3
    # Event regen tercatat per percobaan gagal: >= 2 dan tidak melebihi regen_max.
    regen = _payloads(events, "asset_regenerated")
    assert 2 <= len(regen) <= regen_max
    assert [r["attempt"] for r in regen] == [1, 2]
    assert all(r["reason"] == "corrupt" for r in regen)
    # Jalur fallback dicatat (blender tidak tersedia -> primitive_mesh).
    fallback = _payloads(events, "asset_fallback")
    assert [f["jalur"] for f in fallback] == ["primitive_mesh"]
    # File .glb akhir VALID menurut validator ASLI (bukan stub).
    target = paths.resolve_write(_REGEN_REL)
    asli = TrimeshValidator(settings)
    assert asli.magic_ok(target) is True
    report = asli.validate(target)
    assert report["ok"] is True
    assert report["stats"]["faces"] > 0


async def test_glb_regen_habis_asset_error_e_med_02(
    settings: Settings, events: EventsRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validator selalu gagal + client=None -> AssetError reason E-MED-02."""
    regen_max = settings.verification.asset_3d.regen_max
    validator = TrimeshValidator(settings)
    monkeypatch.setattr(
        validator,
        "validate",
        lambda path: {"ok": False, "reasons": ["corrupt"], "stats": {}},
    )
    factory = ThreeD(
        settings, events, blender=_NoBlender(), mesh_validator=validator, client=None
    )

    with pytest.raises(AssetError) as excinfo:
        await factory.generate("menara batu", rel_path=_HABIS_REL)

    assert excinfo.value.reason == "E-MED-02"
    assert excinfo.value.detail
    # Seluruh budget regen terpakai (regen_max percobaan) sebelum menyerah.
    regen = _payloads(events, "asset_regenerated")
    assert len(regen) == regen_max
    assert [r["attempt"] for r in regen] == list(range(1, regen_max + 1))
