"""blender_mcp_server — server MCP minimal untuk kontrol Blender headless.

Pola sama dengan ``filesystem_mcp_server``: JSON-RPC 2.0 over stdio murni
stdlib, satu objek per baris, tanpa paket ``mcp`` eksternal.

Tool:
  - status()          : ketersediaan binary blender (shutil.which) + baris
                        versi dari ``blender --version``;
  - run_script(rel)   : jalankan skrip python-bpy headless via
                        ``BlenderCtl.run_script`` lalu kumpulkan marker
                        ``MAIS_JSON: {...}`` dari stdout;
  - list_primitives() : daftar primitive yang didukung pabrik 3D.

Binary blender hilang -> ``BlenderUnavailable`` -> error JSON-RPC -32003
``blender_unavailable`` (E-MED-01). Skrip dibaca via ``core.paths``
(PathJail) sehingga path ilegal -> -32002 ``path_violation``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from collections.abc import Coroutine
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TextIO

# Server bisa di-spawn dari cwd mana pun oleh klien MCP: pastikan repo root
# ada di sys.path sebelum impor core/*.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import core.paths as paths  # noqa: E402
from core.blender_ctl import BlenderCtl, BlenderUnavailable  # noqa: E402
from core.config_loader import Settings, load_config  # noqa: E402

# Konstanta teknis murni protokol/batas proses versi.
PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "mais-blender-mcp"
SERVER_VERSION = "0.1.0"
VERSION_TIMEOUT_S = 30.0  # batas `blender --version` (hanya mencetak lalu keluar)

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
PATH_VIOLATION = -32002
BLENDER_UNAVAILABLE = -32003

# Primitive yang diadvertise ke klien MCP (identik daftar ROADMAP pabrik 3D).
PRIMITIVES: list[str] = ["cube", "cylinder", "sphere", "icosphere"]


class _McpError(Exception):
    """Error protokol JSON-RPC (kode + pesan) — dipakai dispatch internal."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error(
    req_id: Any, code: int, message: str, data: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Bangun respons error JSON-RPC 2.0."""
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Bangun respons sukses JSON-RPC 2.0."""
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _text_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Bungkus payload tool sebagai result MCP standar (content[0].text = JSON)."""
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]}


def _run_coro_sync(coro: Coroutine[Any, Any, Any]) -> Any:
    """Jalankan koroutin (BlenderCtl async) dari fungsi handle_request sync.

    Dari konteks sync: asyncio.run biasa. Dari konteks yang sudah punya event
    loop (mis. dipanggil dari test async): loop baru di thread terpisah.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# --------------------------------------------------------------------------
# Katalog tool
# --------------------------------------------------------------------------

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "status",
        "description": "Cek ketersediaan binary blender + baris versinya.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "run_script",
        "description": "Jalankan skrip python-bpy headless (blender --background "
        "--factory-startup --python) lalu kumpulkan marker MAIS_JSON dari stdout.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script_rel": {
                    "type": "string",
                    "description": "Path skrip .py relatif root proyek (area readable jail).",
                }
            },
            "required": ["script_rel"],
        },
    },
    {
        "name": "list_primitives",
        "description": "Daftar primitive mesh yang didukung pabrik aset 3D.",
        "inputSchema": {"type": "object", "properties": {}, "required": []},
    },
]


# --------------------------------------------------------------------------
# Eksekusi tool
# --------------------------------------------------------------------------


def _tool_status(settings: Settings) -> dict[str, Any]:
    """status: binary tersedia? bila ya, ambil baris versi `blender --version`."""
    first_token = settings.nim.lokal.blender_mcp.split()[0]
    binary = shutil.which(first_token)
    if binary is None:
        raise BlenderUnavailable(f"binary blender tidak ditemukan: {first_token}")
    proc = subprocess.run(
        [binary, "--version"],
        capture_output=True,
        text=True,
        timeout=VERSION_TIMEOUT_S,
        check=False,
    )
    version_line = proc.stdout.splitlines()[0].strip() if proc.stdout else ""
    return {"available": True, "binary": binary, "version": version_line}


def _tool_run_script(args: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """run_script: resolve_read skrip -> BlenderCtl.run_script -> parse_markers."""
    rel = args.get("script_rel")
    if not isinstance(rel, str) or not rel:
        raise _McpError(INVALID_PARAMS, "argumen 'script_rel' wajib berupa string terisi")
    script_path = paths.resolve_read(rel)  # PathViolation -> -32002
    if not script_path.is_file():
        raise FileNotFoundError(f"skrip tidak ditemukan: {rel}")
    ctl = BlenderCtl(settings)
    stdout = _run_coro_sync(ctl.run_script(script_path))
    markers = ctl.parse_markers(stdout)
    return {"script_rel": rel, "markers": markers, "stdout_tail": stdout[-500:]}


def _tool_list_primitives() -> dict[str, Any]:
    """list_primitives: daftar statis primitive pabrik 3D."""
    return {"primitives": list(PRIMITIVES)}


# --------------------------------------------------------------------------
# Dispatch JSON-RPC
# --------------------------------------------------------------------------


def _dispatch(req: dict[str, Any], settings: Settings) -> dict[str, Any]:
    """Route satu request ke method/tool; raise _McpError untuk error protokol."""
    method = req.get("method")
    if method == "initialize":
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }
    if method == "tools/list":
        return {"tools": _TOOLS}
    if method == "tools/call":
        params = req.get("params") or {}
        if not isinstance(params, dict):
            raise _McpError(INVALID_PARAMS, "params tools/call harus objek")
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise _McpError(INVALID_PARAMS, "arguments harus objek")
        if name == "status":
            return _text_result(_tool_status(settings))
        if name == "run_script":
            return _text_result(_tool_run_script(arguments, settings))
        if name == "list_primitives":
            return _text_result(_tool_list_primitives())
        raise _McpError(INVALID_PARAMS, f"tool tidak dikenal: {name!r}")
    raise _McpError(METHOD_NOT_FOUND, f"method tidak dikenal: {method!r}")


def handle_request(
    req: dict[str, Any], *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """Proses SATU request JSON-RPC; return respons atau None (notification).

    Pemetaan error: BlenderUnavailable -> -32003 blender_unavailable;
    PathViolation -> -32002 path_violation; method tak dikenal -> -32601;
    params/tool tidak valid -> -32602; error lain -> -32603.
    """
    if not isinstance(req, dict):
        return _error(None, INVALID_REQUEST, "request harus objek JSON-RPC")
    req_id = req.get("id")
    if settings is None:
        settings = load_config()
    try:
        result = _dispatch(req, settings)
    except BlenderUnavailable as e:
        resp = _error(req_id, BLENDER_UNAVAILABLE, "blender_unavailable", {"detail": str(e)})
    except paths.PathViolation as e:
        resp = _error(
            req_id, PATH_VIOLATION, "path_violation", {"path": e.path, "reason": e.reason}
        )
    except _McpError as e:
        resp = _error(req_id, e.code, e.message)
    except Exception as e:  # noqa: BLE001 — error tool apa pun jadi respons, bukan crash
        resp = _error(req_id, INTERNAL_ERROR, f"internal error: {type(e).__name__}: {e}")
    else:
        resp = _ok(req_id, result)
    return None if req_id is None else resp


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
    """Loop stdio: baca satu JSON per baris, tulis respons (flush per baris)."""
    settings = load_config()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            resp: dict[str, Any] | None = _error(None, PARSE_ERROR, f"parse error: {e}")
        else:
            resp = handle_request(req, settings=settings)
        if resp is not None:
            stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve()
