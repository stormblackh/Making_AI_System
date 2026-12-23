"""Unit test mcp/ — server MCP filesystem + blender (JSON-RPC 2.0 stdio).

`serve()` (loop stdio) sengaja tidak diuji — `handle_request()` murni cukup
untuk memvalidasi protokol, eksekusi tool, dan pemetaan error. Semua akses
file lewat PathJail tmp (fixture tmp_root), tanpa jaringan.
"""

from __future__ import annotations

import json

import core.paths as paths
from mcp.blender_mcp_server import handle_request as blender_handle
from mcp.filesystem_mcp_server import handle_request as fs_handle


def _call(handle, name: str, arguments: dict, *, req_id: object = 7, settings=None) -> dict:
    """Helper tools/call; kembalikan payload tool (content[0].text di-parse)."""
    resp = handle(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        settings=settings,
    )
    assert resp is not None and "result" in resp, f"harus sukses, dapat: {resp}"
    return json.loads(resp["result"]["content"][0]["text"])


def _error_of(handle, req: dict, *, settings=None) -> dict:
    """Helper respons error; kembalikan objek error JSON-RPC."""
    resp = handle(req, settings=settings)
    assert resp is not None and "error" in resp, f"harus error, dapat: {resp}"
    return resp["error"]


def _settings_tanpa_blender(settings):
    """Settings dengan nama binary blender yang pasti tidak ada (deterministik)."""
    lokal = settings.nim.lokal.model_copy(
        update={"blender_mcp": "mais-blender-tidak-ada-xyz --background --python"}
    )
    nim = settings.nim.model_copy(update={"lokal": lokal})
    return settings.model_copy(update={"nim": nim})


# ------------------------------------------------------------- filesystem


def test_initialize_filesystem():
    resp = fs_handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = resp["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "mais-filesystem-mcp"


def test_tools_list_filesystem():
    resp = fs_handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = resp["result"]["tools"]
    assert [t["name"] for t in tools] == ["list_dir", "read_file", "write_file"]
    for tool in tools:
        assert tool["description"]
        assert tool["inputSchema"]["type"] == "object"
        assert "required" in tool["inputSchema"]


def test_list_dir_dalam_jail(tmp_root):
    paths.atomic_write_text(paths.resolve_write("workspace/code/b.py"), "b")
    paths.atomic_write_text(paths.resolve_write("workspace/code/a.py"), "a")
    payload = _call(fs_handle, "list_dir", {"path_rel": "workspace/code"})
    assert payload["entries"] == ["a.py", "b.py"]
    assert payload["count"] == 2


def test_read_file(tmp_root):
    paths.atomic_write_text(paths.resolve_write("workspace/code/notes.md"), "isi catatan")
    payload = _call(fs_handle, "read_file", {"path_rel": "workspace/code/notes.md"})
    assert payload["content"] == "isi catatan"
    assert payload["truncated"] is False


def test_read_file_dipotong_64kb(tmp_root):
    big = "x" * (64 * 1024 + 100)
    paths.atomic_write_text(paths.resolve_write("workspace/code/big.txt"), big)
    payload = _call(fs_handle, "read_file", {"path_rel": "workspace/code/big.txt"})
    assert payload["truncated"] is True
    assert "dipotong" in payload["content"]
    assert payload["bytes"] == 64 * 1024


def test_write_file_lalu_read_balik(tmp_root):
    payload = _call(
        fs_handle, "write_file",
        {"path_rel": "workspace/temp/out.txt", "content": "hello mcp"},
    )
    assert payload["bytes"] == len("hello mcp")
    back = _call(fs_handle, "read_file", {"path_rel": "workspace/temp/out.txt"})
    assert back["content"] == "hello mcp"


def test_path_violation_secret(tmp_root):
    err = _error_of(
        fs_handle,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "read_file", "arguments": {"path_rel": "config/keys.env"}},
        },
    )
    assert err["code"] == -32002
    assert err["message"] == "path_violation"
    assert err["data"]["path"] == "config/keys.env"


def test_path_violation_area_non_writable(tmp_root):
    err = _error_of(
        fs_handle,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "write_file",
                "arguments": {"path_rel": "config/jahat.txt", "content": "x"},
            },
        },
    )
    assert err["code"] == -32002


def test_notification_return_none():
    assert fs_handle({"jsonrpc": "2.0", "method": "tools/list"}) is None
    assert fs_handle({"jsonrpc": "2.0", "id": None, "method": "tools/list"}) is None


def test_unknown_method():
    err = _error_of(fs_handle, {"jsonrpc": "2.0", "id": 5, "method": "foo/bar"})
    assert err["code"] == -32601


def test_unknown_tool_invalid_params():
    err = _error_of(
        fs_handle,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "tidak_ada", "arguments": {}},
        },
    )
    assert err["code"] == -32602


# ------------------------------------------------------------- blender


def test_blender_initialize():
    resp = blender_handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = resp["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "mais-blender-mcp"


def test_blender_tools_list(settings):
    resp = blender_handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, settings=settings)
    names = [t["name"] for t in resp["result"]["tools"]]
    assert names == ["status", "run_script", "list_primitives"]


def test_blender_status_tanpa_blender(settings):
    st = _settings_tanpa_blender(settings)
    err = _error_of(
        blender_handle,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "status", "arguments": {}},
        },
        settings=st,
    )
    assert err["code"] == -32003
    assert err["message"] == "blender_unavailable"


def test_blender_run_script_tanpa_blender(tmp_root, settings):
    paths.atomic_write_text(paths.resolve_write("workspace/code/dummy_bpy.py"), "import bpy")
    err = _error_of(
        blender_handle,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "run_script",
                "arguments": {"script_rel": "workspace/code/dummy_bpy.py"},
            },
        },
        settings=_settings_tanpa_blender(settings),
    )
    assert err["code"] == -32003


def test_blender_run_script_path_violation(settings):
    err = _error_of(
        blender_handle,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "run_script",
                "arguments": {"script_rel": "config/keys.env"},
            },
        },
        settings=_settings_tanpa_blender(settings),
    )
    assert err["code"] == -32002


def test_blender_list_primitives(settings):
    payload = _call(blender_handle, "list_primitives", {}, settings=settings)
    assert payload["primitives"] == ["cube", "cylinder", "sphere", "icosphere"]
