"""tests/unit/test_skills.py — unit test core/skills: registry, loader,
matcher (7 seed asli repo), author (auto-authoring), record_usage.

Embedder memakai engine=None (fallback hashing) sehingga 100% offline;
matcher seed menscan REPO_ROOT/skills secara eksplisit (spec W1-f).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from core.config_loader import Settings
from core.contracts import SkillProposal, SkillProposalTrigger, SkillStatus
from core.memory.embedder import Embedder
from core.skills.author import SkillAuthor
from core.skills.loader import SkillLoader
from core.skills.matcher import SkillMatcher
from core.skills.registry import SkillRegistry
from core.state.db import Database
from core.state.events_repo import EventsRepo

REPO_ROOT = Path(__file__).resolve().parents[2]

Q3D = (
    "modelkan aset 3D low-poly crate dengan Blender geometry nodes, "
    "UV map, PBR, export glb"
)
QTEST = "tulis unit test python pytest"


# --------------------------------------------------------------- helpers

def make_skill_md(
    name: str,
    description: str,
    when_to_use: str,
    *,
    category: str = "general",
    nodes: list[str] | None = None,
    body_lines: int = 30,
) -> str:
    """Susun SKILL.md fixture (frontmatter + body deterministik)."""
    x_mais: dict = {"category": category}
    if nodes:
        x_mais["applies_to_nodes"] = nodes
    fm = {
        "name": name,
        "version": "0.1.0",
        "license": "MIT",
        "when_to_use": when_to_use,
        "description": description,
        "tools": [],
        "x-mais": x_mais,
    }
    body = "\n".join(f"{i}. Langkah SOP {name} baris ke-{i}." for i in range(1, body_lines + 1))
    return (
        "---\n"
        + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False, width=100)
        + "---\n\n"
        + f"# {name}\n\n{body}\n"
    )


def write_skill(root: Path, rel_dir: str, text: str) -> Path:
    """Tulis SKILL.md fixture langsung ke tmp (test boleh tulis bebas)."""
    target = root / "skills" / rel_dir / "SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


@pytest.fixture()
def registry(settings: Settings, db: Database) -> SkillRegistry:
    return SkillRegistry(settings, db)


@pytest.fixture()
def embedder(settings: Settings) -> Embedder:
    return Embedder(settings, engine=None)


# --------------------------------------------------------------- parsing

def test_parse_skill_md_valid(registry: SkillRegistry) -> None:
    text = make_skill_md(
        "usd-blender-tuning",
        "SOP aset 3D low-poly dengan Blender.",
        "Gunakan untuk task asset_3d.",
        category="3d",
        nodes=["asset_3d"],
        body_lines=3,
    )
    fm = registry.parse_skill_md(text)
    assert fm.name == "usd-blender-tuning"
    assert fm.version == "0.1.0"
    assert fm.tools == []
    # ekstensi x-mais (alias "x-mais") terbaca
    assert fm.x_mais is not None
    assert fm.x_mais.category == "3d"
    assert fm.x_mais.applies_to_nodes == ["asset_3d"]


def test_parse_skill_md_invalid(registry: SkillRegistry) -> None:
    with pytest.raises(ValueError, match="frontmatter"):
        registry.parse_skill_md("# tanpa frontmatter\n\nisi saja")
    with pytest.raises(ValueError, match="YAML"):
        registry.parse_skill_md("---\nname: [rusak\n---\n\nbody")
    with pytest.raises(ValueError, match="tidak valid"):
        registry.parse_skill_md("---\nname: foo\n---\n\nbody")  # tanpa description


# --------------------------------------------------------------- scan

def test_scan_upsert_index_and_prune(
    tmp_root: Path, registry: SkillRegistry
) -> None:
    write_skill(
        tmp_root, "cat-a/foo",
        make_skill_md("foo", "Deskripsi foo.", "Gunakan bila butuh foo.", body_lines=5),
    )
    write_skill(
        tmp_root, "_auto/bar",
        make_skill_md("bar", "Deskripsi bar.", "Gunakan bila butuh bar.", body_lines=5),
    )

    assert registry.scan() == 2
    foo, bar = registry.get("foo"), registry.get("bar")
    assert foo is not None and bar is not None
    assert foo["origin"] == "seed" and foo["status"] == "active"
    assert bar["origin"] == "authored" and bar["status"] == "draft"
    assert foo["path"] == "cat-a/foo/SKILL.md"
    assert bar["path"] == "_auto/bar/SKILL.md"

    # index.yaml diregenerasi (root scan == root default)
    index = tmp_root / "skills" / "index.yaml"
    assert index.is_file()
    data = yaml.safe_load(index.read_text(encoding="utf-8"))
    names = {e["name"] for e in data["skills"]}
    assert names == {"foo", "bar"}
    assert all({"name", "path", "category", "description"} <= set(e) for e in data["skills"])

    # idempoten + status existing dipertahankan
    registry.mark_status("foo", SkillStatus.QUARANTINE)
    assert registry.scan() == 2
    assert registry.get("foo")["status"] == "quarantine"

    # file hilang -> baris di-prune
    (tmp_root / "skills" / "cat-a" / "foo" / "SKILL.md").unlink()
    assert registry.scan() == 1
    assert registry.get("foo") is None
    assert registry.get("bar") is not None


def test_scan_skips_invalid_file(tmp_root: Path, registry: SkillRegistry) -> None:
    (tmp_root / "skills" / "cat-b" / "bad").mkdir(parents=True, exist_ok=True)
    (tmp_root / "skills" / "cat-b" / "bad" / "SKILL.md").write_text(
        "bukan frontmatter", encoding="utf-8"
    )
    write_skill(
        tmp_root, "cat-b/good",
        make_skill_md("good", "Deskripsi good.", "Gunakan bila butuh good.", body_lines=3),
    )
    assert registry.scan() == 1
    assert registry.get("good") is not None


# --------------------------------------------------------------- loader

def test_loader_progressive_disclosure(
    tmp_root: Path, settings: Settings, registry: SkillRegistry
) -> None:
    for name in ("alpha", "beta", "gamma"):
        write_skill(
            tmp_root, f"cat-a/{name}",
            make_skill_md(
                name, f"Deskripsi {name}.", f"Gunakan bila butuh {name}.", body_lines=40
            ),
        )
    assert registry.scan() == 3
    loader = SkillLoader(settings, registry)

    t0 = loader.t0()
    assert {row["name"] for row in t0} == {"alpha", "beta", "gamma"}
    assert all(set(row) == {"name", "description"} for row in t0)

    t1 = loader.t1("alpha")
    assert t1.startswith("Gunakan bila butuh alpha.")
    assert len(t1) <= 1200
    t1_short = loader.t1("alpha", max_chars=40)
    assert len(t1_short) == 40

    t2 = loader.t2("alpha")
    assert "# alpha" in t2 and len(t2) > len(t1)
    assert loader.t2("tidak-ada") == ""

    # inject_max_per_task=2 -> 3 nama dipotong 2
    injection = loader.build_injection(["alpha", "beta", "gamma"])
    assert injection.count("### Skill:") == 2
    assert "### Skill: alpha" in injection and "### Skill: beta" in injection
    assert "### Skill: gamma" not in injection

    # param max_skills menimpa
    full = loader.build_injection(["alpha", "beta", "gamma"], max_skills=3)
    assert full.count("### Skill:") == 3

    # budget 15% worker_prompt_max_tokens (1 token ~ 4 char)
    settings.nim.limits.worker_prompt_max_tokens = 100  # budget = 60 char
    tight = loader.build_injection(["alpha", "beta"], max_skills=2)
    assert len(tight) <= 60

    assert loader.build_injection([]) == ""
    assert loader.build_injection(["tidak-ada"]) == ""


# --------------------------------------------------------------- matcher

async def test_matcher_seed_repo(
    settings: Settings, db: Database, embedder: Embedder
) -> None:
    """Scan 7 seed asli repo; dua query wajib mengenai skill yang benar."""
    registry = SkillRegistry(settings, db)
    assert registry.scan(REPO_ROOT / "skills") == 7
    matcher = SkillMatcher(settings, registry, embedder)

    hits = await matcher.match(Q3D)
    assert hits, "query 3D harus menghasilkan skill"
    top_name, top_cos = hits[0]
    assert top_name == "usd-blender-tuning"
    assert top_cos >= 0.72  # cosine aktual ~0.84 (lihat laporan)

    # boost node_type: +0.05 dan tetap teratas
    boosted = await matcher.match(Q3D, node_type="asset_3d")
    assert boosted[0][0] == "usd-blender-tuning"
    assert boosted[0][1] == pytest.approx(top_cos + 0.05)

    # query berbeda -> skill verifikasi kode teratas
    hits_test = await matcher.match(QTEST)
    assert hits_test, "query unit test harus menghasilkan skill"
    assert hits_test[0][0] in {"sandbox-verification", "retrieval-recipes"}
    assert hits_test[0][1] >= 0.72  # cosine aktual ~0.76

    # override parameter: k besar + floor 0 -> semua seed ikut diranking
    ranked = await matcher.match(Q3D, k=7, min_cos=0.0)
    assert len(ranked) == 7
    assert ranked[0][0] == "usd-blender-tuning"
    # floor naik -> hasil menyusut
    strict = await matcher.match(Q3D, k=7, min_cos=0.99)
    assert strict == []

    # cache dipakai ulang: hasil identik pada panggilan berikutnya
    again = await matcher.match(Q3D)
    assert again == hits


async def test_matcher_empty_registry(
    settings: Settings, db: Database, embedder: Embedder
) -> None:
    registry = SkillRegistry(settings, db)
    matcher = SkillMatcher(settings, registry, embedder)
    assert await matcher.match(Q3D) == []


# --------------------------------------------------------------- author

def _proposal(name: str, body: str, *, node_type: str | None = None) -> SkillProposal:
    return SkillProposal(
        trigger=SkillProposalTrigger.PROCEDURE_REPEAT,
        draft_name=name,
        draft_body_md=body,
        node_type=node_type,
    )


async def test_author_pipeline(
    tmp_root: Path,
    settings: Settings,
    db: Database,
    events: EventsRepo,
    embedder: Embedder,
) -> None:
    registry = SkillRegistry(settings, db)
    matcher = SkillMatcher(settings, registry, embedder)
    author = SkillAuthor(settings, registry, matcher, events)

    # skill fixture aktif sebagai pembanding dedup
    write_skill(
        tmp_root, "cat-a/fixture-memory-recipes",
        make_skill_md(
            "fixture-memory-recipes",
            "Resep pencarian memori episodik semantik dengan namespace anti-drift "
            "dan gate cache 0.98.",
            "Gunakan saat mencari memori misi lama secara semantik sebelum riset baru.",
            category="retrieval",
            body_lines=8,
        ),
    )
    registry.scan()

    good_body = (
        "SOP deploy video: siapkan skrip ffmpeg -nostdin untuk encode h264 1080p, "
        "atur hard timeout encode sesuai settings, jalankan fresh process per job, "
        "verifikasi durasi output dengan ffprobe, hitung sha256 artifact, simpan "
        "hasil ke workspace/assets/video, catat artifact kind mp4, lalu laporkan "
        "TaskResult ok bila durasi minimal satu detik dan sample rate benar."
    )
    res = await author.author(
        _proposal("ffmpeg-deploy-pipeline", good_body, node_type="asset_video")
    )
    assert res["status"] == "draft"
    assert res["name"] == "ffmpeg-deploy-pipeline"
    written = tmp_root / "skills" / "_auto" / "ffmpeg-deploy-pipeline" / "SKILL.md"
    assert written.is_file()
    fm = registry.parse_skill_md(written.read_text(encoding="utf-8"))
    assert fm.when_to_use and len(fm.when_to_use) <= 160
    assert fm.x_mais is not None
    assert fm.x_mais.category == "asset_video"
    assert fm.x_mais.applies_to_nodes == ["asset_video"]

    row = registry.get("ffmpeg-deploy-pipeline")
    assert row is not None
    assert row["status"] == "draft" and row["origin"] == "authored"
    assert any(e["kind"] == "skill_authored" for e in events.recent(kind="skill_authored"))

    # duplikat: body memuat teks fixture berulang -> cosine >= dedup 0.90
    fixture_text = (
        "fixture-memory-recipes Resep pencarian memori episodik semantik dengan "
        "namespace anti-drift dan gate cache 0.98. Gunakan saat mencari memori "
        "misi lama secara semantik sebelum riset baru. "
    )
    dup = await author.author(
        _proposal("fixture-memory-recipes-dup", fixture_text * 4, node_type="research")
    )
    assert dup["status"] == "rejected"
    assert "duplikat fixture-memory-recipes" in dup["reason"]
    assert dup["cosine"] >= settings.skills.dedup_cosine
    assert any(e["kind"] == "skill_rejected" for e in events.recent(kind="skill_rejected"))

    # body pendek -> quality gate menolak
    short = await author.author(_proposal("skill-terlalu-pendek", "badan terlalu pendek"))
    assert short["status"] == "rejected"
    assert short["reason"] == "body terlalu pendek"

    # nama bukan kebab-case -> ditolak
    bad_name = await author.author(_proposal("Invalid_Nama", good_body))
    assert bad_name["status"] == "rejected"
    assert "kebab-case" in bad_name["reason"]

    # duplikat tidak menulis file apa pun
    assert not (tmp_root / "skills" / "_auto" / "fixture-memory-recipes-dup").exists()

    # promosi draft -> active + event
    author.mark_active("ffmpeg-deploy-pipeline")
    assert registry.get("ffmpeg-deploy-pipeline")["status"] == "active"
    assert any(e["kind"] == "skill_activated" for e in events.recent(kind="skill_activated"))


# --------------------------------------------------------------- usage

def test_record_usage_stats(tmp_root: Path, db: Database, registry: SkillRegistry) -> None:
    write_skill(
        tmp_root, "cat-a/foo",
        make_skill_md("foo", "Deskripsi foo.", "Gunakan bila butuh foo.", body_lines=3),
    )
    registry.scan()

    registry.record_usage("foo", "task_1", helpful=True)
    registry.record_usage("foo", "task_2", helpful=False)

    row = registry.get("foo")
    assert row is not None
    assert row["usage_count"] == 2
    assert row["success_rate"] == pytest.approx(0.5)
    assert row["last_used_at"] is not None
    usages = db.query_all(
        "SELECT * FROM skill_usage WHERE skill_name=? ORDER BY ts", ("foo",)
    )
    assert len(usages) == 2
    assert [u["helpful"] for u in usages] == [1, 0]

    # statistik dipertahankan lintas scan ulang
    registry.scan()
    row = registry.get("foo")
    assert row is not None
    assert row["usage_count"] == 2
    assert row["success_rate"] == pytest.approx(0.5)
