from __future__ import annotations

import gzip
import json
from pathlib import Path

from agent_session_vault.cli import main
from agent_session_vault.config import load_config
from agent_session_vault.mcp_server import handle_rpc_request
from agent_session_vault.search import refresh_search_index, search_sessions


def _write_test_config(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    import_root = workspace / "imports"
    projection = workspace / "projection"
    archive_root = tmp_path / "archive"
    for d in (home, workspace, import_root, projection, archive_root):
        d.mkdir(parents=True, exist_ok=True)
    pw_file = tmp_path / "restic.pw"
    pw_file.write_text("test-secret\n", encoding="utf-8")

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f"""
[paths]
home = "{home}"
workspace_root = "{workspace}"
import_root = "{import_root}"
projection_home = "{projection}"

[archive]
root = "{archive_root}"
password_file = "{pw_file}"
""",
        encoding="utf-8",
    )
    return cfg_file


def test_sqlite_fts5_incremental_search_across_fleet_and_gzip_sessions(tmp_path: Path, capsys) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = load_config(cfg_path)

    # 1. Fleet imported Codex session (.jsonl)
    fleet_codex = cfg.paths.import_root / "mac-studio-m2" / ".codex" / "sessions" / "sess-alpha.jsonl"
    fleet_codex.parent.mkdir(parents=True, exist_ok=True)
    fleet_codex.write_text(
        json.dumps({"session_id": "sess-alpha", "timestamp": "2026-12-09T10:00:00Z", "role": "user", "content": "Fix CUDA out of memory on RTX 4090 ComfyUI node"})
        + "\n"
        + json.dumps({"session_id": "sess-alpha", "timestamp": "2026-12-09T10:01:00Z", "role": "assistant", "content": "Added vram_busy preflight guard before launching rp-llm."})
        + "\n",
        encoding="utf-8",
    )

    # 2. Projected compressed session (.jsonl.gz)
    proj_claude = cfg.paths.projection_home / ".claude" / "projects" / "sess-beta.jsonl.gz"
    proj_claude.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(proj_claude, "wt", encoding="utf-8") as fh:
        fh.write(json.dumps({"session_id": "sess-beta", "role": "assistant", "text": "Migrated SpringBoard setIconState to Apple Configurator cfgutil AirTraffic."}) + "\n")

    first_idx = refresh_search_index(cfg)
    assert first_idx["indexed_files"] == 2
    assert first_idx["skipped_files"] == 0

    # Incremental second run skips unchanged files in O(1)
    second_idx = refresh_search_index(cfg)
    assert second_idx["indexed_files"] == 0
    assert second_idx["skipped_files"] == 2

    res = search_sessions(cfg, "cfgutil AirTraffic", reindex=False)
    assert res["count"] == 1
    assert res["hits"][0]["session_id"] == "sess-beta"
    assert res["hits"][0]["client"] == "claude"

    # CLI search --json
    rc = main(["--config", str(cfg_path), "search", "RTX 4090", "--machine-id", "mac-studio-m2", "--json"])
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["count"] == 1
    assert cli_payload["hits"][0]["session_id"] == "sess-alpha"


def test_mcp_server_exposes_readonly_search_and_status_tools(tmp_path: Path) -> None:
    cfg_path = _write_test_config(tmp_path)
    cfg = load_config(cfg_path)
    sample = cfg.paths.projection_home / ".codex" / "sess-mcp.jsonl"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_text(json.dumps({"session_id": "sess-mcp", "content": "SQLite FTS5 unicode61 tokenizer verified"}) + "\n", encoding="utf-8")

    init_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, config_path=cfg_path)
    assert init_resp is not None
    assert init_resp["result"]["serverInfo"]["name"] == "agent-session-vault"

    tools_resp = handle_rpc_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, config_path=cfg_path)
    assert tools_resp is not None
    names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert {"session_search", "session_vault_status"} <= names

    call_resp = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "session_search", "arguments": {"query": "unicode61 tokenizer"}},
        },
        config_path=cfg_path,
    )
    assert call_resp is not None
    assert call_resp["result"]["isError"] is False
    assert call_resp["result"]["structuredContent"]["count"] == 1
    assert call_resp["result"]["structuredContent"]["hits"][0]["session_id"] == "sess-mcp"


def test_corrupt_zstd_never_poisons_fts_watermark_and_indexes_once_repaired(tmp_path: Path) -> None:
    import subprocess

    cfg_path = _write_test_config(tmp_path)
    cfg = load_config(cfg_path)
    corrupt_zst = cfg.paths.projection_home / ".codex" / "sess-zst.jsonl.zst"
    corrupt_zst.parent.mkdir(parents=True, exist_ok=True)
    corrupt_zst.write_bytes(b"not-valid-zstd-frame")

    first = refresh_search_index(cfg)
    assert first["indexed_files"] == 0
    assert first["failed_files"] == 1
    assert first["total_files"] == 0

    # Replace with valid zstd frame -> indexed immediately because corrupt attempt was never watermarked
    raw_jsonl = (json.dumps({"session_id": "sess-zst", "content": "atomic TLA+ model checking verified"}) + "\n").encode("utf-8")
    compressed = subprocess.run(["zstd", "-cq"], input=raw_jsonl, capture_output=True, check=True).stdout
    corrupt_zst.write_bytes(compressed)

    second = refresh_search_index(cfg)
    assert second["indexed_files"] == 1
    assert second["failed_files"] == 0
    hits = search_sessions(cfg, "TLA+ model checking", reindex=False)
    assert hits["count"] == 1
    assert hits["hits"][0]["session_id"] == "sess-zst"
