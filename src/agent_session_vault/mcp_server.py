"""Zero-dependency stdio MCP server exposing read-only SQLite FTS5 session search and vault status."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

from . import __file__ as _pkg_file
from .config import load_config
from .search import refresh_search_index, search_sessions
from .storage import summarize_storage


SERVER_NAME = "agent-session-vault"
PROTOCOL_VERSION = "2024-11-05"


def _package_version() -> str:
    pkg_json = Path(_pkg_file).resolve().parents[2] / "opl-package.json"
    if pkg_json.is_file():
        try:
            return str(json.loads(pkg_json.read_text(encoding="utf-8"))["identity"]["version"])
        except Exception:
            pass
    return "0.4.0"


TOOLS: list[dict[str, Any]] = [
    {
        "name": "session_search",
        "title": "Search Cross-Agent Sessions (FTS5)",
        "description": "Full-text BM25 search across local and OPL Fleet synced AI coding sessions (Codex, Claude Code, Antigravity, OpenClaw) using SQLite FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or error phrase to search across sessions"},
                "client": {
                    "type": "string",
                    "enum": ["all", "codex", "claude", "antigravity", "openclaw", "other"],
                    "default": "all",
                },
                "machine_id": {"type": "string", "description": "Optional Fleet node / machine ID filter"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 15},
                "reindex": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "session_vault_status",
        "title": "Session Vault Storage & Search Index Status",
        "description": "Inspect OPL Session Vault configured storage summary and SQLite FTS5 search index coverage.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh_index": {"type": "boolean", "default": False},
            },
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


def handle_rpc_request(msg: dict[str, Any], config_path: Path | None = None) -> dict[str, Any] | None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if req_id is None:
        return None

    if method == "initialize":
        client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": _package_version()},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            cfg = load_config(config_path)
            if name == "session_search":
                res = search_sessions(
                    cfg,
                    str(arguments.get("query") or ""),
                    client=arguments.get("client"),
                    machine_id=arguments.get("machine_id"),
                    limit=int(arguments.get("limit", 15)),
                    reindex=bool(arguments.get("reindex", True)),
                )
            elif name == "session_vault_status":
                storage = summarize_storage(cfg)
                idx = refresh_search_index(cfg) if arguments.get("refresh_index") else None
                res = {
                    "config_path": str(cfg.config_path),
                    "total_bytes": storage.total_bytes,
                    "storage_items": [
                        {"label": it.label, "path": str(it.path), "size_bytes": it.size_bytes}
                        for it in storage.items
                    ],
                    "search_index": idx,
                }
            else:
                raise ValueError(f"Unknown tool: {name}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "structuredContent": res,
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "structuredContent": {"error": str(exc)},
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(config_path: Path | None = None) -> int:
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    while True:
        first_line = stdin.readline()
        if not first_line:
            break
        stripped = first_line.strip()
        if not stripped:
            continue
        use_headers = False
        if stripped.lower().startswith(b"content-length:"):
            use_headers = True
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = stdin.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdin.read(length)
        else:
            body = stripped

        try:
            msg = json.loads(body.decode("utf-8"))
        except Exception:
            continue
        response = handle_rpc_request(msg, config_path=config_path)
        if response is None:
            continue
        encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
        if use_headers:
            stdout.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
        else:
            stdout.write(encoded + b"\n")
        stdout.flush()
    return 0
