"""tests/chaos/test_e_loc_02_blender_crash.py — chaos E-LOC-02: blender crash mid-render.

Skenario (EDGE_CASES §5.2): proses blender mati di tengah render (exit != 0)
meninggalkan artifact SETENGAH (100 byte garbage — bukan GLB). Pipeline 3D
harus mendeteksi, me-retry dengan FRESH PROCESS (satu job = satu proses baru,
CONVENTIONS §4.9) sampai ``regen_max``, lalu jatuh ke fallback
``local:primitive_mesh`` (trimesh) yang menghasilkan artifact VALID.

Yang dikunci regresi:
  (1) deteksi: ``BlenderCtl.run_script`` raise ``BlenderRunError`` (exit=1,
      stderr tail membawa kode "E-LOC-02") dan GLB setengah ditolak gate
      ``TrimeshValidator`` (magic bukan glTF, validate ok=False);
  (2) pemulihan: ``ThreeD.generate`` me-retry jalur blender TEPAT
      ``regen_max`` (3) kali — tiap retry adalah PROSES BARU (PID stub
      berbeda semua) — lalu fallback ``primitive_mesh`` dieksekusi;
  (3) artifact final VALID lolos gate (magic glTF + faces > 0) dan menimpa
      file korup hasil crash;
  (4) retry tercatat dengan kode edge-case: payload event ``asset_regenerated``
      kolom ``reason`` (cara kode 3D mencatat retries, lihat assets/three_d.py)
      memuat "E-LOC-02" dari stderr crash; event ``asset_fallback`` juga
      tercatat dengan jalur primitive_mesh.

Fake executable (pola test_blender_ctl/test_three_d): stub shell chmod +x
menjalankan diri sebagai "blender", mem-parsing OUT_PATH dari skrip bpy,
menulis 100 byte NUL lalu exit 1 — crash nyata di level subprocess, tanpa
blender terpasang. Test SKIP rapih bila trimesh (dependensi opsional) absen.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

import core.paths as paths
from assets.three_d import ThreeD
from core.blender_ctl import BlenderCtl, BlenderRunError
from core.config_loader import Settings
from core.contracts import ArtifactKind
from core.state.events_repo import EventsRepo
from core.trimesh_validator import TrimeshValidator

# SKIP rapih bila trimesh (dependensi opsional) absen — gate validasi maupun
# fallback primitive_mesh tidak bisa jalan. Diletakkan setelah import karena
# modul terkait mengimpor trimesh secara lazy (impor selalu aman).
trimesh = pytest.importorskip("trimesh")  # noqa: F401

_REL = "workspace/assets/models/chaos_loc02.glb"
_CRASH_BYTES = 100  # ukuran artifact setengah (garbage NUL) yang ditulis stub
_STDERR_LINE = (
    "Traceback (most recent call last): RuntimeError: segfault mid-render —"
    " GLB korup (E-LOC-02)"
)


def _write_stub(body: str) -> Path:
    """Tulis stub shell executable pengganti blender (tempfile + chmod 0o755)."""
    fd, name = tempfile.mkstemp(suffix=".sh", text=True)
    os.close(fd)
    stub = Path(name)
    stub.write_text(body, encoding="utf-8")
    os.chmod(stub, 0o755)
    return stub


def _crash_stub_body(pid_log: Path) -> str:
    """Stub blender chaos E-LOC-02: tulis .glb SETENGAH lalu crash exit 1.

    - mengambil path skrip bpy setelah argumen ``--python`` (pola stub lama);
    - OUT_PATH diekstrak dari skrip (baris ``OUT_PATH = r"..."``);
    - 100 byte NUL ditulis ke target (export GLB putus di tengah);
    - PID dicatat ke ``pid_log`` untuk membuktikan retry = fresh process;
    - stderr membawa kode edge-case E-LOC-02 lalu exit 1 (crash mid-render).
    """
    return f'''#!/bin/sh
# Stub blender chaos E-LOC-02 — crash mid-render, GLB setengah tertulis.
script=""
prev=""
for a in "$@"; do
  if [ "$prev" = "--python" ]; then script="$a"; break; fi
  prev="$a"
done
out=$(sed -n 's/^OUT_PATH = r"\\(.*\\)"/\\1/p' "$script")
echo $$ >> "{pid_log}"
head -c {_CRASH_BYTES} /dev/zero > "$out"
echo "{_STDERR_LINE}" >&2
exit 1
'''


def _payloads(events: EventsRepo, kind: str) -> list[dict]:
    """Payload event urut kronologis (recent() mengembalikan terbaru dulu)."""
    rows = events.recent(kind=kind, limit=20)
    return [json.loads(r["payload"]) for r in rows][::-1]


async def test_crash_terdeteksi_artefak_setengah_ditolak_gate(
    settings: Settings, tmp_path: Path
) -> None:
    """Exit != 0 + GLB 100 byte garbage -> BlenderRunError + gate menolak."""
    stub = _write_stub(_crash_stub_body(tmp_path / "pids_deteksi.log"))
    ctl = BlenderCtl(settings, binary=str(stub))
    assert ctl.available() is True  # stub executable terdeteksi sebagai blender

    # Bangun skrip export bpy nyata, lalu jalankan lewat runner subprocess.
    script = ctl.build_glb_export_script(target_rel=_REL, primitive="cube")
    script_path = paths.resolve_write("workspace/temp/gnodes_precheck_e_loc_02.py")
    paths.atomic_write_text(script_path, script)
    try:
        with pytest.raises(BlenderRunError) as excinfo:
            await ctl.run_script(script_path)
    finally:
        script_path.unlink(missing_ok=True)

    # Deteksi crash: exit != 0 + stderr tail membawa kode edge-case E-LOC-02.
    assert "exit=1" in str(excinfo.value)
    assert "E-LOC-02" in excinfo.value.stderr_tail

    # Artifact SETENGAH ditinggalkan proses yang mati: tepat 100 byte NUL...
    target = paths.resolve_write(_REL)
    assert target.stat().st_size == _CRASH_BYTES
    assert target.read_bytes() == b"\x00" * _CRASH_BYTES

    # ...dan DITOLAK gate validasi trimesh (magic bukan glTF, validate gagal).
    validator = TrimeshValidator(settings)
    assert validator.magic_ok(target) is False
    report = validator.validate(target)
    assert report["ok"] is False
    assert report["reasons"]


async def test_crash_mid_render_retry_fresh_process_lalu_fallback_valid(
    settings: Settings, events: EventsRepo, tmp_path: Path
) -> None:
    """Crash berulang -> retry <= regen_max fresh-process -> fallback trimesh."""
    regen_max = settings.verification.asset_3d.regen_max
    pid_log = tmp_path / "pids_pemulihan.log"
    stub = _write_stub(_crash_stub_body(pid_log))
    ctl = BlenderCtl(settings, binary=str(stub))
    factory = ThreeD(settings, events, blender=ctl)

    ref = await factory.generate("crate kayu untuk dungeon", rel_path=_REL)

    # Fallback local:primitive_mesh (trimesh) dieksekusi — delivery tetap .glb.
    assert ref.kind == ArtifactKind.GLB
    assert ref.path == _REL
    assert ref.validation["jalur"] == "primitive_mesh"
    assert ref.validation["fallback"] is True
    assert ref.validation["mesh_stats"]["faces"] > 0

    # Artifact final VALID lolos gate dan MENIMPA file korup hasil crash.
    target = paths.resolve_write(_REL)
    validator = TrimeshValidator(settings)
    assert validator.magic_ok(target) is True
    report = validator.validate(target)
    assert report["ok"] is True
    assert report["stats"]["faces"] > 0

    # Retry jalur blender: tepat regen_max percobaan (<= regen_max), tiap
    # percobaan PROSES BARU — PID stub yang tercatat semuanya berbeda.
    regen_rows = events.recent(kind="asset_regenerated", limit=20)
    assert len(regen_rows) == regen_max
    assert all(row["severity"] == "warn" for row in regen_rows)
    regen = [json.loads(row["payload"]) for row in regen_rows][::-1]
    assert [r["attempt"] for r in regen] == list(range(1, regen_max + 1))
    # retries.reason (payload asset_regenerated) membawa kode E-LOC-02.
    assert all("blender gagal" in r["reason"] for r in regen)
    assert all("E-LOC-02" in r["reason"] for r in regen)
    pids = [int(line) for line in pid_log.read_text(encoding="utf-8").split()]
    assert len(pids) == regen_max  # satu spawn per percobaan, tanpa reuse proses
    assert len(set(pids)) == regen_max  # semua PID berbeda -> fresh process

    # Fallback tercatat sebagai event dengan alasan crash jalur 1.
    fallbacks = _payloads(events, "asset_fallback")
    assert [f["jalur"] for f in fallbacks] == ["primitive_mesh"]
    assert "blender gagal" in fallbacks[0]["reason"]
