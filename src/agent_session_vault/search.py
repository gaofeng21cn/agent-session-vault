"""Incremental SQLite FTS5 cross-machine session search index for OPL Session Vault."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any, Iterator

from .config import VaultConfig


SESSION_EXTENSIONS = (".jsonl", ".jsonl.gz", ".jsonl.zst", ".json")


def default_search_db_path(config: VaultConfig) -> Path:
    return config.paths.workspace_root / "search" / "sessions_fts5.sqlite3"


def _infer_client_and_machine(file_path: Path, root_label: str, root_path: Path) -> tuple[str, str]:
    rel = file_path.relative_to(root_path).as_posix() if file_path.is_relative_to(root_path) else file_path.as_posix()
    lower = f"{root_label}/{rel}".lower()
    if "codex" in lower:
        client = "codex"
    elif "claude" in lower:
        client = "claude"
    elif "antigravity" in lower or "gemini" in lower:
        client = "antigravity"
    elif "openclaw" in lower:
        client = "openclaw"
    else:
        client = "other"

    parts = rel.split("/")
    machine_id = "local"
    if root_label == "import" and len(parts) > 1:
        machine_id = parts[0]
    elif root_label.startswith("source:"):
        machine_id = root_label.split(":", 1)[1] or "local"
    return client, machine_id


def _iter_lines(file_path: Path) -> Iterator[str]:
    name = file_path.name.lower()
    if name.endswith(".jsonl.gz"):
        with gzip.open(file_path, "rt", encoding="utf-8", errors="replace") as fh:
            yield from fh
        return
    if name.endswith(".jsonl.zst"):
        try:
            from compression import zstd as std_zstd  # type: ignore[import-not-found]
            raw = std_zstd.decompress(file_path.read_bytes())
            yield from raw.decode("utf-8", errors="replace").splitlines()
            return
        except Exception:
            proc = subprocess.run(
                ["zstd", "-dc", str(file_path)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0:
                yield from proc.stdout.splitlines()
            return
    with file_path.open("r", encoding="utf-8", errors="replace") as fh:
        yield from fh


def _extract_text_from_value(val: Any) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                txt = item.get("text") or item.get("content") or item.get("input_text") or item.get("output_text")
                if txt:
                    parts.append(_extract_text_from_value(txt))
        return "\n".join(p for p in parts if p)
    if isinstance(val, dict):
        for key in ("text", "content", "message", "summary", "prompt", "output"):
            if key in val:
                got = _extract_text_from_value(val[key])
                if got:
                    return got
    return ""


def _extract_chunks_from_file(file_path: Path) -> tuple[str, str, list[tuple[str, str]]]:
    """Return (session_id, last_timestamp, [(role, content), ...])."""
    session_id = file_path.name.split(".jsonl")[0].split(".json")[0]
    last_ts = ""
    chunks: list[tuple[str, str]] = []

    if file_path.name.lower().endswith(".json") and not file_path.name.lower().endswith(".jsonl"):
        try:
            obj = json.loads(file_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            return session_id, last_ts, chunks
        if isinstance(obj, dict):
            session_id = str(obj.get("session_id") or obj.get("id") or session_id)
            last_ts = str(obj.get("updated_at") or obj.get("timestamp") or obj.get("created_at") or "")
            msgs = obj.get("messages") or obj.get("turns") or obj.get("items")
            if isinstance(msgs, list):
                for m in msgs:
                    if isinstance(m, dict):
                        role = str(m.get("role") or m.get("type") or "message")
                        txt = _extract_text_from_value(m).strip()
                        if txt:
                            chunks.append((role, txt[:8000]))
            else:
                txt = _extract_text_from_value(obj).strip()
                if txt:
                    chunks.append(("document", txt[:8000]))
        return session_id, last_ts, chunks

    for raw_line in _iter_lines(file_path):
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("session_id") or rec.get("conversation_id") or rec.get("sessionId"):
            session_id = str(rec.get("session_id") or rec.get("conversation_id") or rec.get("sessionId"))
        ts = rec.get("timestamp") or rec.get("created_at") or rec.get("time")
        if isinstance(ts, str) and ts:
            last_ts = ts
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
        role = str(payload.get("role") or rec.get("role") or rec.get("type") or "entry")
        txt = _extract_text_from_value(payload).strip()
        if txt:
            chunks.append((role, txt[:8000]))
    return session_id, last_ts, chunks


def _candidate_roots(config: VaultConfig, extra_roots: list[Path] | None = None) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    if extra_roots:
        for idx, r in enumerate(extra_roots):
            rp = r.expanduser().resolve(strict=False)
            if rp.exists():
                roots.append((f"explicit:{idx}", rp))
        return roots

    for label, candidate in (
        ("projection", config.paths.projection_home),
        ("import", config.paths.import_root),
    ):
        if candidate.is_dir():
            roots.append((label, candidate))
    for src in config.archive.source_paths:
        sp = Path(src.path).expanduser()
        if sp.exists():
            roots.append((f"source:{src.label}", sp))
    return roots


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS indexed_files (
            file_path TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size_bytes INTEGER NOT NULL,
            client TEXT NOT NULL,
            machine_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            chunk_count INTEGER NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS session_chunks_fts USING fts5(
            file_path UNINDEXED,
            session_id,
            client,
            machine_id,
            timestamp UNINDEXED,
            role UNINDEXED,
            content,
            tokenize='unicode61'
        );
        """
    )


def refresh_search_index(
    config: VaultConfig,
    *,
    db_path: Path | None = None,
    roots: list[Path] | None = None,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    target_db = (db_path or default_search_db_path(config)).expanduser()
    target_db.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(target_db)
    try:
        _init_schema(conn)
        if force_rebuild:
            conn.execute("DELETE FROM indexed_files")
            conn.execute("DELETE FROM session_chunks_fts")
            conn.commit()

        existing = {
            row[0]: (int(row[1]), int(row[2]))
            for row in conn.execute("SELECT file_path, mtime_ns, size_bytes FROM indexed_files").fetchall()
        }
        seen_paths: set[str] = set()
        indexed_files = 0
        skipped_files = 0
        indexed_chunks = 0

        for label, root in _candidate_roots(config, extra_roots=roots):
            files = [root] if root.is_file() else sorted(root.rglob("*"))
            for fp in files:
                if not fp.is_file() or fp.name.startswith("."):
                    continue
                lower_name = fp.name.lower()
                if not any(lower_name.endswith(ext) for ext in SESSION_EXTENSIONS):
                    continue
                if lower_name in ("state.json", "manifest.json", "config.json", "package.json"):
                    continue
                key = str(fp.resolve(strict=False))
                if key in seen_paths:
                    continue
                seen_paths.add(key)
                try:
                    st = fp.stat()
                except OSError:
                    continue
                if existing.get(key) == (st.st_mtime_ns, st.st_size):
                    skipped_files += 1
                    continue

                client, machine_id = _infer_client_and_machine(fp, label, root if root.is_dir() else root.parent)
                session_id, last_ts, chunks = _extract_chunks_from_file(fp)
                conn.execute("DELETE FROM session_chunks_fts WHERE file_path = ?", (key,))
                conn.execute("DELETE FROM indexed_files WHERE file_path = ?", (key,))
                if chunks:
                    conn.executemany(
                        """
                        INSERT INTO session_chunks_fts (file_path, session_id, client, machine_id, timestamp, role, content)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        [(key, session_id, client, machine_id, last_ts, role, content) for role, content in chunks],
                    )
                conn.execute(
                    """
                    INSERT INTO indexed_files (file_path, mtime_ns, size_bytes, client, machine_id, session_id, chunk_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (key, st.st_mtime_ns, st.st_size, client, machine_id, session_id, len(chunks)),
                )
                indexed_files += 1
                indexed_chunks += len(chunks)

        # Prune deleted files when running against default config roots
        removed_files = 0
        if roots is None:
            stale = set(existing) - seen_paths
            for key in stale:
                conn.execute("DELETE FROM session_chunks_fts WHERE file_path = ?", (key,))
                conn.execute("DELETE FROM indexed_files WHERE file_path = ?", (key,))
                removed_files += 1

        conn.commit()
        total_row = conn.execute("SELECT COUNT(*), COALESCE(SUM(chunk_count), 0) FROM indexed_files").fetchone()
    finally:
        conn.close()

    return {
        "db_path": str(target_db),
        "indexed_files": indexed_files,
        "skipped_files": skipped_files,
        "removed_files": removed_files,
        "indexed_chunks": indexed_chunks,
        "total_files": int(total_row[0] or 0) if total_row else 0,
        "total_chunks": int(total_row[1] or 0) if total_row else 0,
    }


def _sanitize_fts_query(raw_query: str) -> str:
    tokens = [tok for tok in re.split(r"\s+", raw_query.strip()) if tok]
    if not tokens:
        raise ValueError("Search query must not be empty.")
    quoted = ['"' + tok.replace('"', '""') + '"' for tok in tokens]
    return " AND ".join(quoted)


def search_sessions(
    config: VaultConfig,
    query: str,
    *,
    client: str | None = None,
    machine_id: str | None = None,
    limit: int = 20,
    reindex: bool = True,
    db_path: Path | None = None,
    roots: list[Path] | None = None,
) -> dict[str, Any]:
    target_db = (db_path or default_search_db_path(config)).expanduser()
    index_stats = None
    if reindex or not target_db.is_file():
        index_stats = refresh_search_index(config, db_path=target_db, roots=roots)

    fts_expr = _sanitize_fts_query(query)
    capped_limit = max(1, min(100, int(limit)))

    clauses = ["session_chunks_fts MATCH ?"]
    params: list[Any] = [fts_expr]
    if client and client != "all":
        clauses.append("client = ?")
        params.append(client.lower())
    if machine_id:
        clauses.append("machine_id = ?")
        params.append(machine_id)
    params.append(capped_limit)

    where_sql = " AND ".join(clauses)
    conn = sqlite3.connect(f"file:{target_db.as_posix()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            f"""
            SELECT
                session_id,
                client,
                machine_id,
                timestamp,
                role,
                file_path,
                snippet(session_chunks_fts, 6, '[', ']', ' … ', 28) AS snippet_text,
                bm25(session_chunks_fts) AS score
            FROM session_chunks_fts
            WHERE {where_sql}
            ORDER BY score ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
    finally:
        conn.close()

    hits = [
        {
            "session_id": r[0],
            "client": r[1],
            "machine_id": r[2],
            "timestamp": r[3],
            "role": r[4],
            "file_path": r[5],
            "snippet": r[6],
            "bm25_score": round(float(r[7]), 4),
        }
        for r in rows
    ]
    return {
        "query": query,
        "fts_expression": fts_expr,
        "db_path": str(target_db),
        "count": len(hits),
        "hits": hits,
        **({"index": index_stats} if index_stats is not None else {}),
    }
