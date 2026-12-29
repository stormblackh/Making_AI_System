"""worker_base — fondasi worker specialist: konteks dependensi + helper LLM/artefak.

WorkerContext (ARCHITECTURE §6.2/§6.9) merangkai seluruh dependensi seorang
worker di SATU objek agar subclass worker hanya menerima (ctx, agent_id).
Komponen yang tidak disuntikkan dibangun LAZY saat propertinya pertama kali
diakses (embedder → vector → episodic → cache; sandbox; guard; registry →
loader/matcher; self_healing; trace) — pola ini menjaga test tetap ringan:
cukup suntik yang mau diuji.

BaseWorker menyediakan kemampuan umum semua worker (SCHEMAS §7):
  - chain()    : [primary] + fallback milik agent dari settings.agent_model_map;
  - llm()      : semantic cache dulu (E-MEM-02), lalu NimEngine.chat per chain;
  - build_task(): dag_node + misi → TaskAssign (ContextPack ringkas anti
                 context-overflow E-SW-02 + injeksi skill matcher);
  - artifact_ref()/record_artifacts(): hash sha256 + INSERT OR REPLACE idempoten
                 per (task_id, kind).
Subclass konkret meng-override KIND dan run_task().
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import core.paths as paths
from core.contracts import (
    NODE_TYPE_TO_RUNNER,
    ArtifactKind,
    ArtifactRef,
    ContextPack,
    FileRef,
    NodeType,
    TaskAssign,
    TaskResult,
)
from core.ids import new_id, now_iso
from core.localguard.guard import ResourceGuard
from core.localguard.sandbox import Sandbox
from core.memory import Embedder, EpisodicMemory, VectorStore
from core.memory.cache import SemanticCache
from core.nimmesh import ChatRequest
from core.observability.trace_recorder import TraceRecorder
from core.self_healing import SelfHealing
from core.skills.loader import SkillLoader
from core.skills.matcher import SkillMatcher
from core.skills.registry import SkillRegistry

if TYPE_CHECKING:
    from collections.abc import Sequence

    from core.config_loader import Settings
    from core.nimmesh import NimEngine
    from core.state.db import Database
    from core.state.events_repo import EventsRepo

logger = logging.getLogger("mais.worker")

# Batas teknis pemotongan konteks (SCHEMAS §7: ringkasan <= 600 token ~ 500 char
# aman; potongan memori 150 char per episode; maks 5 FileRef per tugas).
MISSION_SUMMARY_MAX_CHARS = 500
MEMORY_HIT_SNIPPET_CHARS = 150
MEMORY_HIT_QUERY_CHARS = 200
FILE_REFS_MAX = 5
# w6.2: cap sampel saat eskalasi adaptif (attempt >= 2) — 40 RPM free tier
# membuat 4 sampel x 3 chain mulai terasa; di atas ini lebih baik tunggu
# fallback model / ronde reflexion berikutnya.
ESCALATION_SAMPLE_CAP = 4


class WorkerContext:
    """Wadah dependensi worker; komponen None dibangun lazy saat diakses."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        events: EventsRepo,
        engine: NimEngine,
        *,
        embedder: Embedder | None = None,
        episodic: EpisodicMemory | None = None,
        cache: SemanticCache | None = None,
        sandbox: Sandbox | None = None,
        guard: ResourceGuard | None = None,
        registry: SkillRegistry | None = None,
        loader: SkillLoader | None = None,
        matcher: SkillMatcher | None = None,
        self_healing: SelfHealing | None = None,
        trace: TraceRecorder | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.events = events
        self.engine = engine
        self._embedder = embedder
        self._vector: VectorStore | None = None
        self._episodic = episodic
        self._cache = cache
        self._sandbox = sandbox
        self._guard = guard
        self._registry = registry
        self._loader = loader
        self._matcher = matcher
        self._self_healing = self_healing
        self._trace = trace

    # ------------------------------------------------------------- lazy property

    @property
    def embedder(self) -> Embedder:
        """Embedder NIM (fallback hashing otomatis bila engine/gagal embed)."""
        if self._embedder is None:
            self._embedder = Embedder(self.settings, engine=self.engine, events=self.events)
        return self._embedder

    @property
    def vector(self) -> VectorStore:
        """Vector store memori (sqlite WAL, namespace per embed model)."""
        if self._vector is None:
            self._vector = VectorStore(self.db)
        return self._vector

    @property
    def episodic(self) -> EpisodicMemory:
        """Memori episodik jangka panjang (tulis/cari/decay)."""
        if self._episodic is None:
            self._episodic = EpisodicMemory(self.db, self.embedder, self.vector)
        return self._episodic

    @property
    def cache(self) -> SemanticCache:
        """Semantic cache respons LLM (gate SSOT similarity_gate, E-MEM-02)."""
        if self._cache is None:
            self._cache = SemanticCache(self.db, self.embedder, self.settings)
        return self._cache

    @property
    def sandbox(self) -> Sandbox:
        """Eksekusi kode terisolasi (runner local_sandbox, E-LOC-05)."""
        if self._sandbox is None:
            self._sandbox = Sandbox(self.settings, self.events)
        return self._sandbox

    @property
    def guard(self) -> ResourceGuard:
        """Semaphore job lokal berat (E-LOC-04)."""
        if self._guard is None:
            self._guard = ResourceGuard(self.settings)
        return self._guard

    @property
    def registry(self) -> SkillRegistry:
        """Registry skill; default: scan root skills dari settings + index.yaml."""
        if self._registry is None:
            registry = SkillRegistry(self.settings, self.db)
            registry.scan()
            self._registry = registry
        return self._registry

    @property
    def loader(self) -> SkillLoader:
        """Dynamic skill loader (progressive disclosure T0/T1/T2)."""
        if self._loader is None:
            self._loader = SkillLoader(self.settings, self.registry)
        return self._loader

    @property
    def matcher(self) -> SkillMatcher:
        """Pencocokan skill via embedding cosine (top inject_max_per_task)."""
        if self._matcher is None:
            self._matcher = SkillMatcher(self.settings, self.registry, self.embedder)
        return self._matcher

    @property
    def self_healing(self) -> SelfHealing:
        """Protokol pemulihan node gagal (ladder aksi E-XXX)."""
        if self._self_healing is None:
            self._self_healing = SelfHealing(self.settings, self.db, self.events)
        return self._self_healing

    @property
    def trace(self) -> TraceRecorder:
        """Perekam span terdistribusi (Pilar 15)."""
        if self._trace is None:
            self._trace = TraceRecorder(self.db)
        return self._trace


def _prompt_text(messages: Sequence[dict[str, Any]]) -> str:
    """Gabung messages menjadi satu teks prompt untuk kunci semantic cache."""
    return "\n".join(
        f"{m.get('role', '')}: {m.get('content', '')}" for m in messages
    ).strip()


class BaseWorker:
    """Kelas dasar semua specialist worker; subclass override KIND + run_task()."""

    KIND: str = "base"  # classvar — dioverride subclass (mis. "worker_coder")

    def __init__(self, ctx: WorkerContext, agent_id: str) -> None:
        self.ctx = ctx
        self.agent_id = agent_id

    # ------------------------------------------------------------- model chain

    def chain(self) -> list[str]:
        """Chain model worker: [primary] + fallback dari agent_model_map.

        agent_id tidak terdaftar → fallback ke chain role generik
        settings.models.worker (KeyError tidak boleh menggugurkan worker).
        """
        entry = self.ctx.settings.agent_model_map.get(self.agent_id)
        if entry is None:
            return list(self.ctx.settings.models.worker)
        return [entry.primary, *entry.fallback]

    # ------------------------------------------------- w6.1 complexity routing

    async def mission_complexity(self, mission_id: str | None) -> str:
        """Kompleksitas misi (kolom missions.complexity, migrasi 003).

        NULL / baris tak ada / gate off -> "medium" (kebijakan menengah) —
        routing kompleksitas tidak pernah menggugurkan worker.
        """
        if mission_id is None:
            return "medium"
        try:
            row = await self.ctx.db.aquery_one(
                "SELECT complexity FROM missions WHERE id=?", (mission_id,)
            )
        except Exception:  # noqa: BLE001 — kolom lama/tanpa migrasi -> default
            return "medium"
        if row is None:
            return "medium"
        value = str(row["complexity"] or "medium")
        return value if value in ("easy", "medium", "hard", "critical") else "medium"

    async def ensemble_policy(
        self, mission_id: str | None, attempt: int = 1
    ) -> dict[str, object]:
        """Kebijakan test-time-compute untuk misi ini (n_samples/debate/moa).

        Gate ``ensembles`` OFF -> kebijakan minimal (perilaku pra-w6).

        w6.2 eskalasi adaptif: node yang SUDAH gagal sekali (attempt >= 2)
        mendapat lebih banyak compute saat dicoba ulang — attempt-2: +1
        sampel, attempt-3: +2 sampel (cap ESCALATION_SAMPLE_CAP). Kegagalan
        adalah sinyal bahwa jawaban mudah tidak cukup; retry dengan compute
        sama cenderung gagal lagi (pelajaran Reflexion).
        """
        from core.nimmesh.ensembles import policy_for

        if not self.ctx.settings.ensembles.enabled:
            return {"n_samples": 1, "debate": False, "moa": False}
        policy = policy_for(self.ctx.settings, await self.mission_complexity(mission_id))
        if attempt > 1:
            base_n = int(policy.get("n_samples", 1))
            bumped = min(ESCALATION_SAMPLE_CAP, base_n + attempt - 1)
            policy = {**policy, "n_samples": bumped}
            await self.ctx.events.alog(
                "ensemble_escalated",
                "info",
                {"node": self.agent_id, "attempt": attempt, "n_samples": bumped},
            )
        return policy

    # ------------------------------------------------------------- panggilan LLM

    async def llm(
        self,
        messages: list[dict[str, Any]],
        *,
        lane: str = "worker_chat",
        task_id: str | None = None,
        mission_id: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.3,
        use_cache: bool = True,
    ) -> str:
        """Chat LLM dengan semantic cache (E-MEM-02) + fallback chain engine.

        - cache dulu: cache.get(model=primary, prompt=gabungan messages,
          params={max_tokens, temperature}) bila use_cache;
        - miss → engine.chat(ChatRequest, chain) → cache.put → return content.
        """
        chain = self.chain()
        params = {"max_tokens": max_tokens, "temperature": temperature}
        prompt = _prompt_text(messages)
        if use_cache:
            cached = await self.ctx.cache.get(model=chain[0], prompt=prompt, params=params)
            if cached is not None:
                return cached
        request = ChatRequest(
            model=chain[0],
            messages=list(messages),
            lane=lane,
            max_tokens=max_tokens,
            temperature=temperature,
            task_id=task_id,
            mission_id=mission_id,
        )
        result = await self.ctx.engine.chat(request, chain)
        if use_cache:
            await self.ctx.cache.put(
                model=chain[0], prompt=prompt, params=params, response=result.content
            )
        return result.content

    # ------------------------------------------------------------- penugasan

    async def build_task(self, node: dict[str, Any], mission: dict[str, Any]) -> TaskAssign:
        """Susun TaskAssign dari baris dag_node + misi (ContextPack ringkas).

        - mission_summary: raw_input misi dipotong 500 char;
        - node_brief: judul + daftar acceptance;
        - file_refs: maks 5 artifacts milik misi ini (FileRef(path, kind));
        - memory_hits: episodic.search(judul+brief, k=2) → title+content 150 char;
        - skill_refs: skill node + hasil matcher (top inject_max_per_task);
          matcher gagal (mis. embed down) → tetrangkap, skill node tetap utuh;
        - attempt = attempt node + 1; runner dari NODE_TYPE_TO_RUNNER.
        """
        node_type = NodeType(str(node["node_type"]))
        title = str(node["title"])
        acceptance = [str(a) for a in (node.get("acceptance_criteria") or [])]
        node_brief = f"{title}\nAcceptance:\n- " + "\n- ".join(acceptance)

        kinds = [kind.value for kind in ArtifactKind]
        placeholders = ",".join("?" * len(kinds))
        art_rows = await self.ctx.db.aquery_all(
            f"SELECT path, kind FROM artifacts WHERE mission_id=? AND kind IN ({placeholders})"
            " ORDER BY created_at ASC, id ASC LIMIT ?",
            (str(mission["id"]), *kinds, FILE_REFS_MAX),
        )
        file_refs = [
            FileRef(path=str(row["path"]), description=str(row["kind"])) for row in art_rows
        ]

        episodes = await self.ctx.episodic.search(
            f"{title} {node_brief[:MEMORY_HIT_QUERY_CHARS]}", k=2
        )
        memory_hits = [
            f"{str(ep['title'])}: {str(ep['content'])[:MEMORY_HIT_SNIPPET_CHARS]}"
            for ep in episodes
        ]
        pack = ContextPack(
            mission_summary=str(mission.get("raw_input") or "")[:MISSION_SUMMARY_MAX_CHARS],
            node_brief=node_brief,
            file_refs=file_refs,
            memory_hits=memory_hits,
            prior_verdicts=[],
        )

        skill_refs = [str(s) for s in (node.get("skill_refs") or [])]
        try:
            matched = await self.ctx.matcher.match(
                f"{title} {node_brief}", node_type=node_type.value
            )
        except Exception as exc:  # noqa: BLE001 — matcher opsional, jangan gagalkan tugas
            logger.warning(
                "skill matcher gagal untuk node %s (%s) — pakai skill_refs node",
                node.get("id"),
                exc,
            )
            matched = []
        for name, _cosine in matched:
            if name not in skill_refs:
                skill_refs.append(name)

        return TaskAssign(
            node_id=str(node["id"]),
            node_type=node_type,
            title=title,
            acceptance_criteria=acceptance,
            context_pack=pack,
            skill_refs=skill_refs,
            runner=NODE_TYPE_TO_RUNNER[node_type],
            attempt=int(node.get("attempt") or 0) + 1,
        )

    # ------------------------------------------------------------- artefak

    def artifact_ref(
        self,
        kind: ArtifactKind,
        rel_path: str,
        validation: dict[str, Any] | None = None,
    ) -> ArtifactRef:
        """Bungkus file hasil kerja jadi ArtifactRef (sha256 + ukuran via PathJail).

        rel_path selalu relatif jail; resolve_read memvalidasi allowlist
        (PathViolation diteruskan ke pemanggil untuk di-log `path_violation`).
        """
        path = paths.resolve_read(rel_path)
        return ArtifactRef(
            kind=kind,
            path=rel_path,
            sha256=paths.sha256_file(path),
            bytes_size=path.stat().st_size,
            validation=validation,
        )

    async def record_artifacts(
        self, task_id: str, mission_id: str, artifacts: list[ArtifactRef]
    ) -> int:
        """INSERT OR REPLACE artifacts per item (idempoten per task_id+kind).

        Return jumlah baris yang ditulis pada pemanggilan ini.
        """
        if not artifacts:
            return 0
        statements: list[tuple[str, tuple[Any, ...]]] = []
        for art in artifacts:
            validation_json = (
                json.dumps(art.validation, ensure_ascii=False, default=str)
                if art.validation is not None
                else None
            )
            statements.append(
                (
                    "INSERT OR REPLACE INTO artifacts"
                    "(id, task_id, mission_id, kind, path, sha256, bytes_size,"
                    " validation, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        new_id("art"),
                        task_id,
                        mission_id,
                        art.kind.value,
                        art.path,
                        art.sha256,
                        art.bytes_size,
                        validation_json,
                        now_iso(),
                    ),
                )
            )
        await self.ctx.db.atransaction(statements)
        return len(statements)

    # ------------------------------------------------------------- eksekusi

    async def run_task(self, task: TaskAssign) -> TaskResult:
        """Loop eksekusi tugas — wajib dioverride subclass konkret."""
        raise NotImplementedError(f"worker KIND={self.KIND!r} belum mengimplementasi run_task")


# ---------------------------------------------------------------------------
# Helper konstruksi penugasan (dipakai SwarmPool; dipindah dari pool W5)
# ---------------------------------------------------------------------------


async def build_task(worker: Any, node: dict[str, Any],
                     mission: dict[str, Any]) -> TaskAssign:
    """Susun TaskAssign via worker.build_task; fallback duck-type minimal.

    Worker asli (BaseWorker) menyediakan ``build_task`` kontekstual (context
    lazy + injeksi skill); FAKE worker test tanpa build_task mendapat
    TaskAssign minimal dari kolom node + misi.
    """
    builder = getattr(worker, "build_task", None)
    if builder is not None:
        return await builder(node, mission)
    from core.contracts import NODE_TYPE_TO_RUNNER, ContextPack, NodeType

    node_type = NodeType(str(node["node_type"]))
    return TaskAssign(
        node_id=str(node["id"]), node_type=node_type, title=str(node["title"]),
        acceptance_criteria=[str(a) for a in (node.get("acceptance_criteria") or [])],
        context_pack=ContextPack(
            mission_summary=str(mission.get("raw_input") or "")[:500],
            node_brief=str(node["title"]),
        ),
        skill_refs=[str(s) for s in (node.get("skill_refs") or [])],
        runner=NODE_TYPE_TO_RUNNER[node_type],
        attempt=int(node.get("attempt") or 0) + 1,
    )
