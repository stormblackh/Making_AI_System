"""tests/conftest.py — fixture umum seluruh test MAIS (CONVENTIONS §5).

Semua test OFFLINE: klien httpx disuntik httpx.MockTransport — tidak ada
panggilan API sungguhan, tidak ada akses file di luar tmp.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import core.paths as paths
from core.config_loader import Settings, load_config
from core.nimmesh import NimEngine
from core.state.db import Database
from core.state.events_repo import EventsRepo

REPO_ROOT = Path(__file__).resolve().parents[1]

# Struktur direktori runtime standar di bawah root proyek palsu.
_TEST_DIRS = (
    "config",
    "state",
    "state/backups",
    "workspace/code",
    "workspace/assets",
    "workspace/assets/images",
    "workspace/assets/models",
    "workspace/assets/video",
    "workspace/assets/audio",
    "workspace/temp",
    "memory",
    "memory/session",
    "logs",
    "logs/report",
    "skills",
    "skills/_auto",
    "contracts",
)


@pytest.fixture()
def tmp_root(tmp_path: Path) -> Path:
    """Root proyek terisolasi — PathJail dan Settings mengarah ke sini."""
    root = tmp_path / "maisroot"
    for sub in _TEST_DIRS:
        (root / sub).mkdir(parents=True, exist_ok=True)
    paths.set_project_root(root)
    yield root
    paths.set_project_root(REPO_ROOT)


@pytest.fixture()
def settings(tmp_root: Path) -> Settings:
    """Settings dari config SSOT asli, di-root-kan ke tmp (path runtime ke tmp)."""
    return load_config(REPO_ROOT / "config" / "swarm_config.yaml", root=tmp_root)


@pytest.fixture()
def db(tmp_root: Path) -> Database:
    """Database WAL dengan migrasi penuh, di state/mais.db milik tmp_root."""
    database = Database(
        tmp_root / "state" / "mais.db",
        migrations_dir=REPO_ROOT / "core" / "state" / "migrations",
    )
    yield database
    database.close()


@pytest.fixture()
def events(db: Database) -> EventsRepo:
    return EventsRepo(db)


@pytest.fixture()
def fake_keys() -> list[str]:
    return [f"test-nim-key-{i}" for i in range(1, 6)]


def build_sse(
    content: str,
    *,
    finish_reason: str | None = "stop",
    prompt_tokens: int = 12,
    output_tokens: int = 7,
) -> str:
    """Balasan SSE chat-completion ala NIM untuk MockTransport."""
    parts: list[str] = [
        json.dumps(
            {"id": "chatcmpl-test",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}
        ),
        json.dumps(
            {"id": "chatcmpl-test",
             "choices": [{"index": 0, "delta": {"content": content}}]}
        ),
    ]
    if finish_reason is not None:
        parts.append(
            json.dumps(
                {"id": "chatcmpl-test",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]}
            )
        )
    parts.append(
        json.dumps(
            {
                "id": "chatcmpl-test",
                "choices": [{"index": 0, "delta": {}}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": output_tokens},
            }
        )
    )
    parts.append("[DONE]")
    return "".join(f"data: {p}\n\n" for p in parts)


def default_nim_handler(request: httpx.Request) -> httpx.Response:
    """Handler NIM default: chat SSE 'ok' + embeddings deterministik dim 64."""
    if request.url.path.endswith("/embeddings"):
        body = json.loads(request.content)
        raw = body.get("input", "")
        texts = raw if isinstance(raw, list) else [raw]
        data = [
            {
                "object": "embedding",
                "index": i,
                "embedding": [0.01 * ((i + j) % 17) / 17 for j in range(64)],
            }
            for i in range(len(texts))
        ]
        usage = {"prompt_tokens": 1, "total_tokens": 1}
        return httpx.Response(200, json={"data": data, "usage": usage})
    return httpx.Response(
        200,
        text=build_sse("ok"),
        headers={"content-type": "text/event-stream"},
    )


@pytest.fixture()
def make_nim(settings: Settings, db: Database, fake_keys: list[str]):
    """Pabrik NimEngine dengan MockTransport + 5 key palsu."""

    def _make(handler: Any = None, *, keys: list[str] | None = None) -> NimEngine:
        transport = httpx.MockTransport(handler or default_nim_handler)
        return NimEngine(settings, db, transport=transport, keys=keys or fake_keys)

    return _make


@pytest.fixture()
def fake_nim(make_nim):
    """NimEngine dengan handler default (chat → 'ok', embeddings → vektor dim 64)."""
    return make_nim()
