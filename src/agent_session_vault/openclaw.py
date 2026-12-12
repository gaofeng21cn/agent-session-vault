"""Privacy-preserving OpenClaw inputs for Tokscale's native parser.

This module is also embedded in Fleet's standalone projection job. Keep it
standard-library-only; zstd is the same runtime used by Vault's archive jobs.
"""
from __future__ import annotations

import ctypes
import ctypes.util
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile


OPENCLAW_PROJECTION_VERSION = 2
_SQLITE_TIMEOUT_SECONDS = 10.0
_ZSTD_TIMEOUT_SECONDS = 30


def openclaw_decompress(payload: bytes, expected_size: int | None = None) -> bytes:
    limit = 64 * 1024 * 1024
    if expected_size is not None and not 0 < expected_size <= limit:
        raise ValueError("invalid OpenClaw decoded payload size")
    library = ctypes.util.find_library("zstd")
    if library:
        zstd = ctypes.CDLL(library)
        zstd.ZSTD_getFrameContentSize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        zstd.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
        size = expected_size or zstd.ZSTD_getFrameContentSize(payload, len(payload))
        if 0 < size <= limit:
            zstd.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t]
            zstd.ZSTD_decompress.restype = ctypes.c_size_t
            buffer = ctypes.create_string_buffer(size)
            actual = zstd.ZSTD_decompress(buffer, size, payload, len(payload))
            if actual > size or (expected_size is not None and actual != expected_size):
                raise ValueError("invalid OpenClaw zstd payload")
            return buffer.raw[:actual]
    # Streaming frames may not advertise a decoded length.
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
        source.write(payload)
        source.seek(0)
        subprocess.run(
            ["zstd", "-dq", "-c"],
            stdin=source,
            stdout=target,
            check=True,
            timeout=_ZSTD_TIMEOUT_SECONDS,
        )
        target.seek(0)
        decoded = target.read(limit + 1)
    if len(decoded) > limit or (expected_size is not None and len(decoded) != expected_size):
        raise ValueError("invalid OpenClaw decoded payload size")
    return decoded


def openclaw_project_record(event: dict) -> dict:
    result = {key: event[key] for key in ("type", "id", "parentId", "timestamp") if key in event}
    kind = event.get("type")
    if kind == "message":
        message = event.get("message")
        if isinstance(message, dict):
            result["message"] = {
                key: message[key] for key in (
                    "role", "api", "provider", "model", "usage", "timestamp", "idempotencyKey",
                ) if key in message
            }
    elif kind == "model_change":
        result.update({key: event[key] for key in ("modelId", "provider") if key in event})
    elif kind == "custom" and event.get("customType") == "model-snapshot":
        result["customType"] = "model-snapshot"
        data = event.get("data", {})
        if isinstance(data, dict):
            result["data"] = {key: data[key] for key in ("modelId", "provider") if key in data}
    return result


def openclaw_is_codex_rollout(path: Path) -> bool:
    parts = path.parts
    for index, part in enumerate(parts):
        if index and parts[index - 1] == "agent":
            if part == "codex-home":
                return len(parts) > index + 1 and parts[index + 1] in {"sessions", "archived_sessions"}
            if part == "cli-auth" and parts[index + 1:index + 2] == ("codex",):
                return len(parts) > index + 3 and parts[index + 3] in {"sessions", "archived_sessions"}
    return False


def openclaw_read_text(path: Path) -> str:
    if path.suffix == ".zst":
        return openclaw_decompress(path.read_bytes()).decode("utf-8")
    if path.suffix == ".gz":
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    return path.read_text(encoding="utf-8")


def _openclaw_watermark_path(destination: Path) -> Path:
    return destination.with_name(f".{destination.name}.watermark.json")


def _openclaw_source_signature(source: Path) -> dict[str, int]:
    st = source.stat()
    wal_path = source.with_name(source.name + "-wal")
    try:
        wal_st = wal_path.stat()
        wal_size, wal_mtime_ns = wal_st.st_size, wal_st.st_mtime_ns
    except OSError:
        wal_size, wal_mtime_ns = 0, 0
    return {
        "source_size": st.st_size,
        "source_mtime_ns": st.st_mtime_ns,
        "wal_size": wal_size,
        "wal_mtime_ns": wal_mtime_ns,
    }


def _openclaw_load_watermark(destination: Path) -> dict | None:
    if not destination.is_file():
        return None
    watermark_path = _openclaw_watermark_path(destination)
    if not watermark_path.is_file():
        return None
    try:
        dest_st = destination.stat()
        payload = json.loads(watermark_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("projector_version") != OPENCLAW_PROJECTION_VERSION:
        return None
    if payload.get("dest_size") != dest_st.st_size or payload.get("dest_mtime_ns") != dest_st.st_mtime_ns:
        return None
    return payload


def _openclaw_write_watermark(destination: Path, payload: dict) -> None:
    watermark_path = _openclaw_watermark_path(destination)
    temporary = watermark_path.with_name(f"{watermark_path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        temporary.replace(watermark_path)
    finally:
        temporary.unlink(missing_ok=True)


def _openclaw_files_equal(first: Path, second: Path) -> bool:
    try:
        if first.stat().st_size != second.stat().st_size:
            return False
        with first.open("rb") as left, second.open("rb") as right:
            while True:
                left_chunk = left.read(1024 * 1024)
                right_chunk = right.read(1024 * 1024)
                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return True
    except OSError:
        return False


def openclaw_prepare_sqlite(source: Path, destination: Path) -> None:
    """Snapshot WAL, retain analytics history, and expose no live client tables."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    source_sig = _openclaw_source_signature(source)
    watermark = _openclaw_load_watermark(destination)
    if watermark is not None and all(watermark.get(key) == value for key, value in source_sig.items()):
        return

    records: dict[tuple[str, str], tuple[int, str, int | float]] = {}
    sessions: dict[str, tuple[object, ...]] = {}
    records_changed = not destination.is_file()

    def add(session_id, sequence, event, created_at):
        nonlocal records_changed
        projected = openclaw_project_record(event)
        kind = projected.get("type")
        message = projected.get("message", {})
        if kind == "message":
            if message.get("role") != "assistant" or not isinstance(message.get("usage"), dict):
                return
        elif kind != "model_change" and projected.get("customType") != "model-snapshot":
            return
        text = json.dumps(projected, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        # Preserve rewound/deleted history and changed event usage. Identical
        # copies in archives/live rows collapse; Tokscale also dedups forks.
        identity = hashlib.sha256(text.encode("utf-8")).hexdigest()
        key = (session_id, identity)
        prev = records.get(key)
        if prev is None or prev[1] != text or prev[2] != created_at:
            records_changed = True
        records[key] = (sequence, text, created_at)

    if destination.is_file():
        with closing(sqlite3.connect(destination, timeout=_SQLITE_TIMEOUT_SECONDS)) as previous:
            sessions.update({row[0]: row[1:] for row in previous.execute("SELECT * FROM session_windows")})
            if watermark is not None:
                for sid, seq, text, created_at in previous.execute("SELECT * FROM transcript_events"):
                    identity = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    records[(sid, identity)] = (seq, text, created_at)
            else:
                for sid, seq, text, created_at in previous.execute("SELECT * FROM transcript_events"):
                    add(sid, seq, json.loads(text), created_at)
                records_changed = True

    before_sessions = dict(sessions)
    event_state = {"count": 0, "max_rowid": 0, "anchor": None}
    archive_states: dict[str, dict[str, object]] = {}

    with tempfile.TemporaryDirectory(prefix=".openclaw-", dir=destination.parent) as temporary:
        snapshot = Path(temporary) / "snapshot.sqlite"
        with closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=_SQLITE_TIMEOUT_SECONDS)
        ) as live:
            with closing(sqlite3.connect(snapshot, timeout=_SQLITE_TIMEOUT_SECONDS)) as copy:
                live.backup(copy)
        with closing(sqlite3.connect(snapshot, timeout=_SQLITE_TIMEOUT_SECONDS)) as database:
            tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in ("sessions", "session_windows"):
                if table in tables:
                    sessions.update({row[0]: row[1:] for row in database.execute(
                        f"SELECT session_id, model_provider, model FROM {table}"
                    )})
            if "transcript_events" in tables:
                columns = {row[1] for row in database.execute("PRAGMA table_info(transcript_events)")}
                blobs = "event_zstd, event_utf8_bytes" if "event_zstd" in columns else "NULL, NULL"
                total_count, max_rowid = database.execute(
                    "SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM transcript_events"
                ).fetchone()
                anchor_row = (
                    database.execute(
                        "SELECT session_id, seq, created_at FROM transcript_events WHERE rowid = ?",
                        (max_rowid,),
                    ).fetchone()
                    if max_rowid > 0
                    else None
                )
                event_state = {
                    "count": int(total_count),
                    "max_rowid": int(max_rowid),
                    "anchor": list(anchor_row) if anchor_row is not None else None,
                }
                incremental_from = None
                if watermark is not None and isinstance(watermark.get("transcript_events"), dict):
                    prev_ev = watermark["transcript_events"]
                    prev_max = int(prev_ev.get("max_rowid") or 0)
                    prev_cnt = int(prev_ev.get("count") or 0)
                    if total_count >= prev_cnt and max_rowid >= prev_max:
                        if prev_max == 0 and prev_cnt == 0:
                            incremental_from = 0
                        elif prev_max > 0:
                            prev_anchor = database.execute(
                                "SELECT session_id, seq, created_at FROM transcript_events WHERE rowid = ?",
                                (prev_max,),
                            ).fetchone()
                            prefix_cnt = database.execute(
                                "SELECT COUNT(*) FROM transcript_events WHERE rowid <= ?",
                                (prev_max,),
                            ).fetchone()[0]
                            if (
                                prev_anchor is not None
                                and list(prev_anchor) == prev_ev.get("anchor")
                                and int(prefix_cnt) == prev_cnt
                            ):
                                incremental_from = prev_max
                if incremental_from is not None:
                    cursor = database.execute(
                        f"SELECT session_id, seq, event_json, created_at, {blobs} "
                        "FROM transcript_events WHERE rowid > ? ORDER BY session_id,seq",
                        (incremental_from,),
                    )
                else:
                    cursor = database.execute(
                        f"SELECT session_id, seq, event_json, created_at, {blobs} "
                        "FROM transcript_events ORDER BY session_id,seq"
                    )
                for sid, seq, text, created_at, blob, size in cursor:
                    if text is None:
                        if blob is None:
                            continue
                        text = openclaw_decompress(blob, size).decode("utf-8")
                    add(sid, seq, json.loads(text), created_at)

            for table in ("session_transcript_archives", "session_transcript_cold_archives"):
                if table not in tables:
                    continue
                encoding_expr = "encoding" if table == "session_transcript_archives" else "'zstd'"
                arc_count, arc_max_rowid = database.execute(
                    f"SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM {table} WHERE archive_blob IS NOT NULL"
                ).fetchone()
                arc_anchor_row = (
                    database.execute(
                        f"SELECT session_id, length(archive_blob) FROM {table} WHERE rowid = ?",
                        (arc_max_rowid,),
                    ).fetchone()
                    if arc_max_rowid > 0
                    else None
                )
                archive_states[table] = {
                    "count": int(arc_count),
                    "max_rowid": int(arc_max_rowid),
                    "anchor": list(arc_anchor_row) if arc_anchor_row is not None else None,
                }
                arc_incremental_from = None
                if watermark is not None and isinstance(watermark.get("archives"), dict):
                    prev_arc = watermark["archives"].get(table)
                    if isinstance(prev_arc, dict):
                        prev_arc_max = int(prev_arc.get("max_rowid") or 0)
                        prev_arc_cnt = int(prev_arc.get("count") or 0)
                        if arc_count >= prev_arc_cnt and arc_max_rowid >= prev_arc_max:
                            if prev_arc_max == 0 and prev_arc_cnt == 0:
                                arc_incremental_from = 0
                            elif prev_arc_max > 0:
                                check_arc_anchor = database.execute(
                                    f"SELECT session_id, length(archive_blob) FROM {table} WHERE rowid = ?",
                                    (prev_arc_max,),
                                ).fetchone()
                                prefix_arc_cnt = database.execute(
                                    f"SELECT COUNT(*) FROM {table} WHERE archive_blob IS NOT NULL AND rowid <= ?",
                                    (prev_arc_max,),
                                ).fetchone()[0]
                                if (
                                    check_arc_anchor is not None
                                    and list(check_arc_anchor) == prev_arc.get("anchor")
                                    and int(prefix_arc_cnt) == prev_arc_cnt
                                ):
                                    arc_incremental_from = prev_arc_max
                if arc_incremental_from is not None:
                    arc_cursor = database.execute(
                        f"SELECT session_id, archive_blob, {encoding_expr} FROM {table} "
                        "WHERE archive_blob IS NOT NULL AND rowid > ?",
                        (arc_incremental_from,),
                    )
                else:
                    arc_cursor = database.execute(
                        f"SELECT session_id, archive_blob, {encoding_expr} FROM {table} "
                        "WHERE archive_blob IS NOT NULL"
                    )
                for sid, blob, encoding in arc_cursor:
                    payload = openclaw_decompress(blob) if encoding == "zstd" else blob
                    for seq, line in enumerate(payload.decode("utf-8").splitlines()):
                        if line.strip():
                            event = json.loads(line)
                            timestamp = event.get("message", {}).get("timestamp", 0)
                            add(sid, seq, event, timestamp if isinstance(timestamp, (int, float)) else 0)

        if destination.is_file() and watermark is not None and not records_changed and sessions == before_sessions:
            dest_st = destination.stat()
            _openclaw_write_watermark(
                destination,
                {
                    "projector_version": OPENCLAW_PROJECTION_VERSION,
                    "dest_size": dest_st.st_size,
                    "dest_mtime_ns": dest_st.st_mtime_ns,
                    **source_sig,
                    "transcript_events": event_state,
                    "archives": archive_states,
                },
            )
            return

        output = Path(temporary) / "projection.sqlite"
        with closing(sqlite3.connect(output, timeout=_SQLITE_TIMEOUT_SECONDS)) as target, target:
            target.executescript(
                "CREATE TABLE session_windows(session_id TEXT PRIMARY KEY,model_provider TEXT,model TEXT);"
                "CREATE TABLE transcript_events(session_id TEXT,seq INTEGER,event_json TEXT,created_at INTEGER,"
                "PRIMARY KEY(session_id,seq));"
            )
            target.executemany("INSERT INTO session_windows VALUES(?,?,?)", [
                (sid, *metadata) for sid, metadata in sorted(sessions.items())
            ])
            sequence_by_session = {}
            for (sid, identity), (_, text, created_at) in sorted(
                records.items(), key=lambda item: (item[0][0], item[1][2], item[1][0], item[0][1])
            ):
                seq = sequence_by_session.get(sid, 0)
                sequence_by_session[sid] = seq + 1
                target.execute("INSERT INTO transcript_events VALUES(?,?,?,?)", (sid, seq, text, created_at))
        if not destination.is_file() or not _openclaw_files_equal(destination, output):
            output.replace(destination)
        dest_st = destination.stat()
        _openclaw_write_watermark(
            destination,
            {
                "projector_version": OPENCLAW_PROJECTION_VERSION,
                "dest_size": dest_st.st_size,
                "dest_mtime_ns": dest_st.st_mtime_ns,
                **source_sig,
                "transcript_events": event_state,
                "archives": archive_states,
            },
        )


def openclaw_projection_files(source_root: Path, cache_root: Path, dry_run: bool = False):
    agents = source_root / "agents" if (source_root / "agents").is_dir() else source_root
    for path in sorted(agents.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(agents)
        if path.name == "openclaw-agent.sqlite" and path.parent.name == "agent":
            cached = cache_root / relative
            if not dry_run:
                openclaw_prepare_sqlite(path, cached)
            yield path if dry_run else cached, relative
        elif ".jsonl" in path.name:
            # Codex home logs/history are not OpenClaw transcripts.
            if ("codex-home" in relative.parts or "cli-auth" in relative.parts) and not openclaw_is_codex_rollout(path):
                continue
            yield path, relative
