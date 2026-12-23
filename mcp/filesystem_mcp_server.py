"""filesystem_mcp_server — server MCP minimal untuk akses file dalam jail MAIS.

Protokol: JSON-RPC 2.0 over stdio, satu objek JSON per baris
(newline-delimited), murni stdlib — TANPA paket ``mcp`` eksternal (ROADMAP §2).

Keamanan (E-SW-03): SEMUA akses file lewat ``core.paths`` (PathJail) —
permintaan di luar allowlist ditolak dengan error JSON-RPC -32002
``path_violation``, server tidak pernah crash karena path ilegal.

Method yang didukung:
  - initialize : handshake -> {protocolVersion, capabilities, serverInfo};
  - tools/list : katalog tool (list_dir, read_file, write_file);
  - tools/call : eksekusi tool dengan params {"name", "arguments"}.

``handle_request()`` murni (tanpa I/O stdio) supaya bisa diuji unit langsung;
``serve()`` hanya loop baca-baris/tulis-baris di atasnya.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

# Server bisa di-spawn dari cwd mana pun oleh klien MCP: pastikan repo root
# ada di sys.path sebelum impor core/*.
_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import core.paths as paths  # noqa: E402
from core.config_loader import Settings, load_config  # noqa: E402

# Konstanta teknis murni protokol/batas baca (bukan tuning operasional).
PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "mais-filesystem-mcp"
SERVER_VERSION = "0.1.0"
MAX_READ_BYTES = 64 * 1024  # batas baca read_file: 64 KB

# Kode error JSON-RPC 2.0 (bagian spesifikasi) + kode aplikasi -32xxx.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
PATH_VIOLATION = -32002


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


def _req_str_arg(args: dict[str, Any], key: str) -> str:
    """Ambil argumen string wajib; raise INVALID_PARAMS bila kosong/bukan string."""
    val = args.get(key)
    if not isinstance(val, str) or not val:
        raise _McpError(INVALID_PARAMS, f"argumen '{key}' wajib berupa string terisi")
    return val


# --------------------------------------------------------------------------
# Katalog tool
# --------------------------------------------------------------------------

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_dir",
        "description": "Daftar isi direktori (nama terurut) di dalam jail MAIS.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_rel": {
                    "type": "string",
                    "description": "Path direktori relatif terhadap root proyek MAIS.",
                }
            },
            "required": ["path_rel"],
        },
    },
    {
        "name": "read_file",
        "description": "Baca file teks di dalam jail (maksimum 64 KB, sisanya "
        "dipotong dan diberi catatan).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_rel": {
                    "type": "string",
                    "description": "Path file relatif terhadap root proyek MAIS.",
                }
            },
            "required": ["path_rel"],
        },
    },
    {
        "name": "write_file",
        "description": "Tulis file teks secara atomik ke area writable jail "
        "(workspace/memory/session/logs/report/skills/_auto/contracts).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_rel": {
                    "type": "string",
                    "description": "Path file tujuan relatif terhadap root proyek MAIS.",
                },
                "content": {
                    "type": "string",
                    "description": "Isi file (teks UTF-8) yang akan ditulis.",
                },
            },
            "required": ["path_rel", "content"],
        },
    },
]


# --------------------------------------------------------------------------
# Eksekusi tool (seluruh akses file via core.paths — PathJail)
# --------------------------------------------------------------------------


def _tool_list_dir(args: dict[str, Any]) -> dict[str, Any]:
    """list_dir: resolve_read + daftar nama entri terurut."""
    rel = _req_str_arg(args, "path_rel")
    target = paths.resolve_read(rel)  # PathViolation -> -32002
    if not target.is_dir():
        raise FileNotFoundError(f"direktori tidak ditemukan: {rel}")
    entries = sorted(p.name for p in target.iterdir())
    return {"path_rel": rel, "entries": entries, "count": len(entries)}


def _tool_read_file(args: dict[str, Any]) -> dict[str, Any]:
    """read_file: resolve_read + baca teks, potong pada MAX_READ_BYTES."""
    rel = _req_str_arg(args, "path_rel")
    target = paths.resolve_read(rel)  # PathViolation -> -32002
    if not target.is_file():
        raise FileNotFoundError(f"file tidak ditemukan: {rel}")
    data = target.read_bytes()
    truncated = len(data) > MAX_READ_BYTES
    if truncated:
        data = data[:MAX_READ_BYTES]
    text = data.decode("utf-8", errors="replace")
    if truncated:
        text += f"\n[MAIS] konten dipotong pada {MAX_READ_BYTES} bytes"
    return {
        "path_rel": rel,
        "bytes": len(data),
        "truncated": truncated,
        "content": text,
    }


def _tool_write_file(args: dict[str, Any]) -> dict[str, Any]:
    """write_file: resolve_write + atomic_write_text."""
    rel = _req_str_arg(args, "path_rel")
    content = args.get("content")
    if not isinstance(content, str):
        raise _McpError(INVALID_PARAMS, "argumen 'content' wajib berupa string")
    target = paths.resolve_write(rel)  # PathViolation -> -32002
    paths.atomic_write_text(target, content)
    return {"path_rel": rel, "bytes": len(content.encode("utf-8"))}


_TOOL_FUNCS = {
    "list_dir": _tool_list_dir,
    "read_file": _tool_read_file,
    "write_file": _tool_write_file,
}


# --------------------------------------------------------------------------
# Dispatch JSON-RPC
# --------------------------------------------------------------------------


def _dispatch(req: dict[str, Any], settings: Settings | None) -> dict[str, Any]:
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
        if not isinstance(name, str) or name not in _TOOL_FUNCS:
            raise _McpError(INVALID_PARAMS, f"tool tidak dikenal: {name!r}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise _McpError(INVALID_PARAMS, "arguments harus objek")
        return _text_result(_TOOL_FUNCS[name](arguments))
    raise _McpError(METHOD_NOT_FOUND, f"method tidak dikenal: {method!r}")


def handle_request(
    req: dict[str, Any], *, settings: Settings | None = None
) -> dict[str, Any] | None:
    """Proses SATU request JSON-RPC; return respons atau None (notification).

    Pemetaan error: PathViolation -> -32002 path_violation; kesalahan protokol
    (params/tool) -> -32602; method tak dikenal -> -32601; error lain ->
    -32603. Request dengan id null (notification) tidak pernah dibalas.
    """
    if not isinstance(req, dict):
        return _error(None, INVALID_REQUEST, "request harus objek JSON-RPC")
    req_id = req.get("id")
    try:
        result = _dispatch(req, settings)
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
    """Loop stdio: baca satu JSON per baris, tulis respons (flush per baris).

    Baris bukan JSON -> error -32700 parse error (id null). EOF menutup loop
    dengan rapi.
    """
    settings = load_config()  # di-load sekali; PathJail memakai project_root global
    for line in stdin:
        line = line.strip()
        if not line:
            continue  # baris kosong di antara request diabaikan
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
