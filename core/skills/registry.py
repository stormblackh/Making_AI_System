"""registry — pemeliharaan skills_registry: scan SKILL.md, parse frontmatter,
upsert baris, regenerasi skills/index.yaml, dan pencatatan pemakaian.

Sinkronisasi (SCHEMAS §11): boot = scan ``skills/**/SKILL.md`` -> parse
frontmatter -> upsert ``skills_registry``; baris yang file-nya hilang dihapus.
Format SKILL.md kompatibel repo github.com/NVIDIA/skills + ekstensi ``x-mais``.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import yaml
from pydantic import ValidationError

import core.paths as paths
from core.config_loader import Settings
from core.contracts import SkillFrontmatter, SkillStatus
from core.ids import new_id, now_iso
from core.state.db import Database

logger = logging.getLogger("mais.skills")

# Pola frontmatter YAML di awal SKILL.md (spec W1-f).
_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---", re.DOTALL)


class SkillRegistry:
    """Single source of truth baris ``skills_registry`` + index.yaml."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        # Root scan terakhir — dipakai loader/matcher membaca ulang file skill.
        self._scan_root: Path = settings.path(settings.paths.skills_root)

    # ------------------------------------------------------------ parsing

    def split_skill_md(self, text: str) -> tuple[SkillFrontmatter, str]:
        """Pisahkan SKILL.md -> (frontmatter tervalidasi, body markdown).

        Raise ``ValueError`` bila frontmatter tidak ada / YAML rusak /
        validasi kontrak gagal (pesan jelas untuk keperluan scan).
        """
        m = _FRONTMATTER_RE.match(text)
        if not m:
            raise ValueError("frontmatter tidak ditemukan (wajib diawali '---')")
        try:
            raw = yaml.safe_load(m.group(1))
        except yaml.YAMLError as e:
            raise ValueError(f"frontmatter YAML tidak valid: {e}") from e
        if not isinstance(raw, dict):
            raise ValueError("frontmatter harus berupa mapping YAML")
        try:
            fm = SkillFrontmatter.model_validate(raw)
        except ValidationError as e:
            name = raw.get("name", "<tanpa nama>")
            raise ValueError(f"frontmatter skill {name!r} tidak valid: {e}") from e
        body = text[m.end() :].lstrip("\n")
        return fm, body

    def parse_skill_md(self, text: str) -> SkillFrontmatter:
        """Parse frontmatter SKILL.md -> ``SkillFrontmatter`` (raise ValueError)."""
        fm, _ = self.split_skill_md(text)
        return fm

    # -------------------------------------------------------------- scan

    def scan(self, root: Path | None = None) -> int:
        """Walk root cari SKILL.md -> upsert registry -> regenerasi index.yaml.

        - path tersimpan relatif terhadap root scan;
        - origin: "authored" bila file di bawah ``settings.skills.auto_dir``,
          selain itu "seed";
        - status: dipertahankan bila baris sudah ada; baris baru -> "active"
          untuk seed / "draft" untuk authored;
        - usage_count/success_rate/last_used_at dipertahankan;
        - baris yang file-nya hilang dihapus;
        - index.yaml ditulis ulang hanya bila root == root skills default.
        Return: jumlah skill terdaftar.
        """
        root = (root or self.settings.path(self.settings.paths.skills_root)).resolve()
        self._scan_root = root
        existing = {r["name"]: r for r in self.db.query_all("SELECT * FROM skills_registry")}
        found: dict[str, dict] = {}

        for file in sorted(root.rglob("SKILL.md")):
            rel = file.relative_to(root).as_posix()
            try:
                text = file.read_text(encoding="utf-8")
                fm, _body = self.split_skill_md(text)
            except (ValueError, OSError) as e:
                logger.warning("skip SKILL.md %s: %s", rel, e)
                continue
            prev = existing.get(fm.name)
            origin = self._origin_for(file, rel)
            new_status = (
                prev["status"] if prev else ("draft" if origin == "authored" else "active")
            )
            row = {
                "name": fm.name,
                "path": rel,
                "description": fm.description,
                "version": fm.version,
                "origin": origin,
                # status existing dipertahankan; baris baru sesuai origin
                "status": new_status,
                "embed_model": "",
                "usage_count": prev["usage_count"] if prev else 0,
                "success_rate": prev["success_rate"] if prev else None,
                "last_used_at": prev["last_used_at"] if prev else None,
                "updated_at": now_iso(),
                # kategori x-mais untuk index.yaml (tidak disimpan di DB)
                "category": fm.x_mais.category if fm.x_mais else "general",
            }
            found[fm.name] = row
            self._upsert(row)

        self._prune(root, found)
        if root == self.settings.path(self.settings.paths.skills_root):
            self._write_index(root, found)
        return len(self.all())

    def _upsert(self, row: dict) -> None:
        self.db.execute(
            """
            INSERT OR REPLACE INTO skills_registry
                (name, path, description, version, origin, status, embed_model,
                 usage_count, success_rate, last_used_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """.strip(),
            (
                row["name"], row["path"], row["description"], row["version"],
                row["origin"], row["status"], row["embed_model"],
                row["usage_count"], row["success_rate"], row["last_used_at"],
                row["updated_at"],
            ),
        )

    def _prune(self, root: Path, found: dict[str, dict]) -> None:
        """Hapus baris registry yang file-nya sudah tidak ada di root scan."""
        for row in self.db.query_all("SELECT name, path FROM skills_registry"):
            if row["name"] in found:
                continue
            if not (root / row["path"]).exists():
                self.db.execute("DELETE FROM skills_registry WHERE name=?", (row["name"],))
                logger.info("prune skill registry: %s (file hilang)", row["name"])

    def _origin_for(self, file: Path, rel: str) -> str:
        """Origin: "authored" bila file di bawah auto_dir, selain itu "seed"."""
        auto_abs = self.settings.path(self.settings.skills.auto_dir.rstrip("/"))
        try:
            file.relative_to(auto_abs)
            return "authored"
        except ValueError:
            pass
        # Root scan eksplisit (mis. repo seed): bandingkan prefix relatif.
        auto_dir, skills_root = self.settings.skills.auto_dir, self.settings.skills.root
        if auto_dir.startswith(skills_root) and rel.startswith(auto_dir[len(skills_root):]):
            return "authored"
        return "seed"

    def _write_index(self, root: Path, found: dict[str, dict]) -> None:
        """Regenerasi skills/index.yaml ({name, path, category, description})."""
        entries = [
            {
                "name": name,
                "path": row["path"],
                "category": row["category"],
                "description": row["description"],
            }
            for name, row in sorted(found.items())
        ]
        text = yaml.safe_dump(
            {"skills": entries}, allow_unicode=True, sort_keys=False, width=100
        )
        # skills/ hanya writable utk _auto di PathJail; index.yaml adalah tulisan
        # pemeliharaan registry sendiri -> tulis atomik via util core.paths.
        paths.atomic_write_text(root / "index.yaml", text)

    # -------------------------------------------------------------- baca

    def get(self, name: str) -> dict | None:
        """Satu baris registry (dict) atau None."""
        return self.db.query_one("SELECT * FROM skills_registry WHERE name=?", (name,))

    def all(self, status: str | None = None) -> list[dict]:
        """Seluruh baris (urut name), opsional difilter status."""
        if status is not None:
            return self.db.query_all(
                "SELECT * FROM skills_registry WHERE status=? ORDER BY name", (status,)
            )
        return self.db.query_all("SELECT * FROM skills_registry ORDER BY name")

    def read_skill_md(self, name: str) -> str | None:
        """Baca isi SKILL.md milik skill terdaftar (jail-first), None bila hilang."""
        row = self.get(name)
        if row is None:
            return None
        rel = row["path"]
        candidates: list[Path] = []
        try:
            candidates.append(paths.resolve_read(f"{self.settings.paths.skills_root}{rel}"))
        except paths.PathViolation:
            pass
        candidates.append(self._scan_root / rel)
        candidates.append(self.settings.path(self.settings.paths.skills_root) / rel)
        for cand in candidates:
            if cand.is_file():
                try:
                    return cand.read_text(encoding="utf-8")
                except OSError:
                    continue
        return None

    # -------------------------------------------------------------- mutasi

    def mark_status(self, name: str, status: SkillStatus) -> None:
        """Ubah status skill (draft/active/quarantine/archived)."""
        new = self.db.execute(
            "UPDATE skills_registry SET status=?, updated_at=? WHERE name=?",
            (SkillStatus(status).value, now_iso(), name),
        )
        if new == 0:
            raise ValueError(f"skill {name!r} tidak terdaftar di registry")

    def record_usage(self, name: str, task_id: str, helpful: bool) -> None:
        """Catat 1 pemakaian: INSERT skill_usage + UPDATE usage_count/success_rate."""
        self.db.execute(
            "INSERT INTO skill_usage(id, skill_name, task_id, helpful, ts) VALUES(?,?,?,?,?)",
            (new_id("usage_"), name, task_id, 1 if helpful else 0, now_iso()),
        )
        self.db.execute(
            """
            UPDATE skills_registry SET
                usage_count = usage_count + 1,
                last_used_at = ?,
                success_rate = (
                    SELECT CAST(SUM(u.helpful) AS REAL) / COUNT(*)
                    FROM skill_usage u WHERE u.skill_name = ?
                ),
                updated_at = ?
            WHERE name = ?
            """.strip(),
            (now_iso(), name, now_iso(), name),
        )
