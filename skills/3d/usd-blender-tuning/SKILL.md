---
name: usd-blender-tuning
version: "0.1.0"
license: MIT
when_to_use: "Gunakan setiap task asset_3d: modelkan aset 3D low-poly dengan Blender geometry nodes, UV map, PBR, export glb, render validasi."
description: "SOP membuat aset 3D low-poly crate dengan Blender headless: geometry nodes, UV map, PBR, export glb, lalu validasi."
tools: ["blender", "trimesh"]
x-mais:
  category: "3d"
  applies_to_nodes: ["asset_3d"]
  trigger_patterns: ["blender", "geometry nodes", "asset 3d", "low-poly", "glb", "pbr", "uv"]
---

# USD/Blender Tuning — SOP Aset 3D

## Kapan dipakai

Node `asset_3d` apa pun: prop, crate, senjata, kendaraan, atau environment kit
yang harus jadi file `.glb` game-ready (low-poly, PBR, UV rapi).

## Langkah

1. Siapkan skrip Python driver `workspace/temp/build_<name>.py`; jangan pernah
   membuka GUI Blender.
2. Jalankan Blender headless dengan flag wajib:
   `blender --background --factory-startup --python build_<name>.py`.
   Flag `--factory-startup` menjamin state add-on bersih dan reproducible.
3. Impor basis mesh (primitif atau glb referensi), terapkan modifier:
   - `Decimate` rasio sesuai budget tris target (mis. 2.500 tris untuk prop kecil).
   - `Shade Smooth` + `Auto Smooth` untuk silhouette low-poly yang bersih.
4. Prosedural via Geometry Nodes (bukan manual editing) untuk detail berulang:
   panel, bibiran, lubang, atau bevel. Simpan node group bernama agar reusable.
5. UV: `Smart UV Project` dengan `angle_limit=66deg`, margin island 0.02,
   lalu periksa overlapping via overlay di skrip (bake check area > 0).
6. Material PBR: basecolor, metallic, roughness dari texture set 1024px;
   pakai Principled BSDF, jangan shader emissive untuk permukaan statis.
7. Export glb: `bpy.ops.export.scene.gltf(...)` dengan `export_materials=EXPORT`,
   `export_yup=True`, `export_draco_mesh_compression_enable=True`.
8. Validasi pre-render dengan trimesh: file harus punya scene, manifold watertight
   untuk mesh solid, UV ada di semua primitive, dan jumlah tris sesuai budget.
9. Render validasi 4 sudut (45/135/225/315 derajat, elevasi 20, 512px, 32 samples)
   via skrip kamera loop; simpan PNG ke `workspace/assets/models/<name>/`.
10. Lampirkan hasil render + sha256 file glb ke `TaskResult.artifacts`.

## Kriteria lolos

- File glb terbuka trimesh tanpa error, tris di bawah budget.
- 4 render PNG semua di atas `png_min_bytes` dan tidak ada artifacts vertex.
- Vision rubric (silhouette/artifacts/readability/texture) total >= pass_threshold.

## Referensi

- `core/blender_ctl.py` — wrapper subprocess + hard timeout render.
- `core/trimesh_validator.py` — gate 3D pre-validation.
- `assets/three_d/` — pabrik aset 3D.
