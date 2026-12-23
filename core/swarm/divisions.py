"""divisions — Division Head: routing tipe node → worker kind/agent + critic.

DivisionHead (ARCHITECTURE §6.2, hierarki komando swarm) adalah pemetaan TABEL
murni tanpa state, dipakai SwarmPool untuk memilih worker eksekutor dan critic
verifikator per node DAG:

  - research/code/asset_* dieksekusi worker kind sejenis;
  - node qa dieksekusi langsung oleh worker auditor (agent head_qa_sre) dan
    TIDAK dikritik lagi — qa adalah critic-nya sendiri (spec W3-c);
  - node integration dieksekusi kind code dengan agent coder kedua
    (worker_coder_2) agar jalur integrasi tidak berebut coder utama;
  - kritik aset visual (asset_2d/3d/video/audio) → VisionQa; node teks/kode
    (code/research/qa/integration) → Auditor.

Agent_id default di bawah identik dengan kunci settings.agent_model_map
(SSOT config) sehingga chain model tiap agen terbaca dari config, bukan hardcode
di sini — kelas ini hanya memegang TOPOLOGI routing (spec W3-c).
"""

from __future__ import annotations

from core.contracts import NodeType

# Tipe node aset visual — kritiknya VisionQa (inspeksi visual 4 sudut).
_MEDIA_TYPES = frozenset(
    {NodeType.ASSET_2D, NodeType.ASSET_3D, NodeType.ASSET_VIDEO, NodeType.ASSET_AUDIO}
)


class DivisionHead:
    """Router divisi: worker_for / critic_for / needs_critic per NodeType."""

    # kind worker eksekutor per tipe node (critic tidak dilewatkan di sini).
    WORKER_KIND: dict[NodeType, str] = {
        NodeType.RESEARCH: "research",
        NodeType.CODE: "code",
        NodeType.ASSET_2D: "asset_2d",
        NodeType.ASSET_3D: "asset_3d",
        NodeType.ASSET_VIDEO: "asset_video",
        NodeType.ASSET_AUDIO: "asset_audio",
        NodeType.QA: "qa",  # dieksekusi worker auditor (lihat pool._WORKER_MODULES)
        NodeType.INTEGRATION: "code",
    }

    # agent_id default eksekutor per tipe node (kunci agent_model_map).
    _WORKER_AGENT: dict[NodeType, str] = {
        NodeType.RESEARCH: "worker_research_1",
        NodeType.CODE: "worker_coder_1",
        NodeType.ASSET_2D: "worker_asset_2d",
        NodeType.ASSET_3D: "worker_asset_3d",
        NodeType.ASSET_VIDEO: "worker_asset_video",
        NodeType.ASSET_AUDIO: "worker_asset_audio",
        NodeType.QA: "head_qa_sre",
        NodeType.INTEGRATION: "worker_coder_2",
    }

    def worker_for(self, node_type: NodeType) -> tuple[str, str]:
        """Return (worker kind, agent_id default) untuk tipe node."""
        nt = NodeType(str(node_type))
        kind = self.WORKER_KIND.get(nt)
        if kind is None:
            raise ValueError(f"tipe node tanpa divisi worker: {nt}")
        return kind, self._WORKER_AGENT[nt]

    def critic_for(self, node_type: NodeType) -> tuple[str, str]:
        """Return (critic kind, agent_id) pemeriksa hasil worker tipe node."""
        nt = NodeType(str(node_type))
        if nt in _MEDIA_TYPES:
            return "vision_qa", "worker_vision_qa"
        return "auditor", "head_qa_sre"

    def needs_critic(self, node_type: NodeType) -> bool:
        """True bila hasil worker tipe node harus dikritik dulu sebelum passed.

        Node qa TIDAK dikritik lagi: qa adalah critic-nya sendiri dan hasil
        eksekusinya (oleh worker auditor) dianggap final (spec W3-c).
        """
        return NodeType(str(node_type)) != NodeType.QA


# ---------------------------------------------------------------------------
# Pabrik worker/critic default (dipindah dari pool.py W5 agar pool < 400 baris)
# ---------------------------------------------------------------------------

# kind worker → modul core.swarm.workers.<modul> (node qa → auditor).
WORKER_MODULES: dict[str, str] = {
    "research": "research", "code": "coder", "qa": "auditor",
    "asset_2d": "asset_2d", "asset_3d": "asset_3d",
    "asset_video": "asset_video", "asset_audio": "asset_audio",
}
CRITIC_MODULES: dict[str, str] = {"auditor": "auditor", "vision_qa": "vision_qa"}


def worker_class(module_path: str, kind: str):
    """Kelas BaseWorker dari core.swarm.workers.* — LAZY, tahan beda penamaan.

    Pilih kelas BaseWorker subclass yang KIND-nya cocok; bila tidak ada, kelas
    pertama modul itu (modul dibangun agen paralel, nama kelas belum dikunci).
    """
    import importlib
    import inspect

    from core.swarm.worker_base import BaseWorker

    module = importlib.import_module(module_path)
    classes = [obj for obj in vars(module).values()
               if inspect.isclass(obj) and issubclass(obj, BaseWorker)
               and obj is not BaseWorker and obj.__module__ == module.__name__]
    for cls in classes:
        if str(getattr(cls, "KIND", "")) == kind:
            return cls
    if classes:
        return classes[0]
    raise ImportError(f"tidak ada kelas BaseWorker di {module_path}")


def default_workers(ctx, divisions: DivisionHead) -> dict:
    """Instans worker asli per kind (LAZY import core.swarm.workers.*)."""
    workers: dict = {}
    for node_type in NodeType:
        kind, agent_id = divisions.worker_for(node_type)
        if kind not in workers:
            module = WORKER_MODULES.get(kind, kind)
            workers[kind] = worker_class(
                f"core.swarm.workers.{module}", kind)(ctx, agent_id)
    return workers


def default_critics(ctx, divisions: DivisionHead) -> dict:
    """Instans critic: vision_qa (aset visual) + auditor (teks/kode)."""
    anchor = {"auditor": NodeType.CODE, "vision_qa": NodeType.ASSET_2D}
    critics: dict = {}
    for kind, module in CRITIC_MODULES.items():
        _ckind, agent_id = divisions.critic_for(anchor[kind])
        critics[kind] = worker_class(
            f"core.swarm.workers.{module}", kind)(ctx, agent_id)
    return critics
