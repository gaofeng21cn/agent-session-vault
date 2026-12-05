from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
import shutil
import subprocess

import pytest

import agent_session_vault.archive_ops as archive_ops
import agent_session_vault.archive_sources as archive_sources
from agent_session_vault.archive_ops import archive_cycle, build_snapshot, init_backend, publish_snapshot, verify_snapshot
from agent_session_vault.archive_prune import apply_prune_plan, build_prune_plan, load_prune_plan, write_prune_plan
from agent_session_vault.archive_restore import build_restore_plan, restore_plan
from agent_session_vault.archive_sources import scan_codex_sources
from agent_session_vault.archive_catalog import query_catalog
from agent_session_vault.config import load_config
from agent_session_vault.stable import mirror_stable_layer


def _config(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    source = home / ".codex"
    backend = tmp_path / "nas"
    staging = tmp_path / "staging"
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
[paths]
home = "{home}"
workspace_root = "{tmp_path / 'workspace'}"
import_root = "{tmp_path / 'imports'}"
projection_home = "{tmp_path / 'projection-home'}"
local_workspace_extras = "{tmp_path / 'extras'}"
stable_root = "{tmp_path / 'stable'}"

[archive]
root = "{backend}"
staging_root = "{staging}"
machine_id_path = "{tmp_path / 'machine-id'}"
source_paths = ["{source}"]
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (source / "sessions" / "2026" / "08" / "19").mkdir(parents=True)
    (source / "archived_sessions").mkdir(parents=True)
    return config_path, source, backend


def _write_session(path: Path, session_id: str, message: str) -> None:
    path.write_text(
        "\n".join(
            [
                json.dumps({"type": "session_meta", "payload": {"id": session_id}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-08-19T01:02:03Z", "payload": {"type": "user_message", "message": message}}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def _write_zstd_session(path: Path, session_id: str, message: str) -> None:
    zstd = shutil.which("zstd")
    if zstd is None:
        pytest.skip("zstd executable is unavailable")
    plain = path.with_suffix("")
    _write_session(plain, session_id, message)
    completed = subprocess.run(
        [zstd, "--quiet", "--stdout", "--", str(plain)],
        check=True,
        stdout=subprocess.PIPE,
    )
    path.write_bytes(completed.stdout)
    plain.unlink()


def _prepare_projection_and_stable(config, source_path: Path) -> Path:
    destination = (
        config.paths.import_root
        / "local-home"
        / ".raw"
        / "codex"
        / "archived_sessions"
        / "home-test"
        / source_path.name
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text('{"type":"event_msg","payload":{"type":"token_count","total":42}}\n', encoding="utf-8")
    state_path = config.paths.import_root / "local-home" / ".local-home-projection-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "status": "valid",
                "files": {
                    str(source_path.resolve()): {
                        "destination": str(destination),
                    }
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert mirror_stable_layer(config).status == "verified"
    return destination


def _preview(_config) -> dict[str, object]:
    return {
        "package": "tokscale@4.13.0",
        "clients": ["codex", "gemini", "openclaw"],
        "client_args": ["-c", "codex,gemini,openclaw"],
        "statistics": {"total_tokens": 42},
    }


def _current_machine_id(config) -> str:
    return scan_codex_sources(config).machine_id


def test_explicit_file_tree_round_trip_is_separate_from_codex(tmp_path: Path, monkeypatch) -> None:
    config_path, source, _ = _config(tmp_path)
    config_path.write_text(config_path.read_text().replace(
        f'source_paths = ["{source}"]',
        f'source_paths = [{{path = "{source}", kind = "file_tree", label = "supporting-files"}}]',
    ))
    content = b"\x00\xffhistorical data\n"
    (source / "history.bin").write_bytes(content)
    (source / "._history.bin").write_bytes(b"\x00\x05\x16\x07\x00\x02\x00\x00" + bytes(18))
    (source / "session_index.jsonl").write_text('{"type":"session_meta","payload":{"id":"not-a-session"}}\n')
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("excluded")
    (source / "linked-file").symlink_to(outside / "secret.txt")
    (source / "linked-directory").symlink_to(outside, target_is_directory=True)
    config = load_config(config_path)
    init_backend(config)

    def reject_codex_capture(*args):
        raise AssertionError("file_tree imports must not materialize a local Codex capture")

    monkeypatch.setattr(archive_sources, "_capture_file", reject_codex_capture)
    built = build_snapshot(config, machine_id="machine-test")
    assert not built.snapshots[0].warnings
    publish_snapshot(config, built.staging_root)
    assert verify_snapshot(config, built.snapshots[0].snapshot_id, deep=True)["status"] == "verified"
    assert query_catalog(config) == []
    records = query_catalog(config, client="files")
    assert len(records) == 3
    assert all(row.parse_status == "opaque" and row.session_id.startswith("file-") for row in records)
    dest = tmp_path / "restored"
    plan = build_restore_plan(config, destination=dest, client="files")
    assert restore_plan(config, plan)["status"] == "verified"
    assert (dest / ".codex/history.bin").read_bytes() == content
    assert (dest / ".codex/._history.bin").read_bytes() == (source / "._history.bin").read_bytes()


def test_codex_snapshot_publish_and_deep_verify_reuses_unchanged_objects(tmp_path: Path) -> None:
    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "sessions" / "2026" / "08" / "19" / "one.jsonl", "session-one", "one")
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)

    first = build_snapshot(config, machine_id="machine-test")
    published_first = publish_snapshot(config, first.staging_root)
    assert len(published_first) == 1
    assert published_first[0].snapshot.restic_snapshot_id
    first_snapshot_id = first.snapshots[0].snapshot_id
    assert verify_snapshot(config, first_snapshot_id, deep=True)["status"] == "verified"

    blobs_after_first = len(list((backend / "repo" / "data").iterdir()))
    assert blobs_after_first == 2

    # Unchanged repeat adds zero new content blobs.
    repeat = archive_cycle(config, machine_id="machine-test", due_only=False, deep=True)
    assert repeat.status == "verified"
    assert repeat.dedup is not None
    assert repeat.dedup["new_content_files"] == 0
    assert repeat.dedup["new_objects"] == 0
    assert repeat.dedup["reused_files"] == 2
    assert len(list((backend / "repo" / "data").iterdir())) == blobs_after_first

    # Changing one file adds only one new blob while reusing the unchanged file.
    _write_session(source / "sessions" / "2026" / "08" / "19" / "one.jsonl", "session-one", "changed")
    second = build_snapshot(config, machine_id="machine-test")
    publish_snapshot(config, second.staging_root)
    second_snapshot_id = second.snapshots[0].snapshot_id
    assert verify_snapshot(config, second_snapshot_id, deep=True)["status"] == "verified"
    assert len(list((backend / "repo" / "data").iterdir())) == 3


def test_snapshot_capture_uses_same_filesystem_hardlinks_and_preserves_plaintext(tmp_path: Path, monkeypatch) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    session = source / "sessions" / "2026" / "08" / "19" / "one.jsonl"
    content = b'{"private":"retain exact bytes"}\n' + bytes(range(256))
    session.write_bytes(content)
    init_backend(config)
    real_link = archive_ops.os.link
    linked: list[tuple[Path, Path]] = []

    def record_link(source_path, destination_path, *args, **kwargs):
        linked.append((Path(source_path), Path(destination_path)))
        return real_link(source_path, destination_path, *args, **kwargs)

    monkeypatch.setattr(archive_ops.os, "link", record_link)
    built = build_snapshot(config, machine_id="machine-test")

    assert linked
    assert all(source_path.is_relative_to(built.staging_root / "_capture") for source_path, _ in linked)
    assert all(destination_path.is_relative_to(built.staging_root) for _, destination_path in linked)
    linked_names = [(source_path.name, destination_path.name) for source_path, destination_path in linked]
    assert linked_names == [("one.jsonl", "one.jsonl")]
    assert not (built.staging_root / "_capture").exists()
    source_dir = built.staging_root / built.snapshots[0].source.source_id
    payload_root = Path(json.loads((source_dir / "stage.json").read_text(encoding="utf-8"))["payload_root"])
    payload = payload_root / built.manifests[0].files[0].member
    assert payload.read_bytes() == content


def test_materialize_staged_payload_unlinks_target_before_hardlink(tmp_path: Path) -> None:
    capture = tmp_path / "capture"
    payload = tmp_path / "payload"
    source = capture / "session.jsonl"
    target = payload / "session.jsonl"
    source.parent.mkdir()
    target.parent.mkdir()
    source.write_text("new\n", encoding="utf-8")
    target.write_text("old\n", encoding="utf-8")

    archive_ops._materialize_staged_payload(capture, payload, ["session.jsonl"])

    assert target.read_text(encoding="utf-8") == "new\n"
    assert os.stat(source).st_ino == os.stat(target).st_ino


def test_compact_archive_prunes_only_orphaned_catalog_segments(tmp_path: Path) -> None:
    from tests.test_archive_compact import _setup as setup_archive
    from agent_session_vault.archive_compact import compact_archive

    _, config, source = setup_archive(tmp_path)
    _write_session(source / "archived_sessions" / "a.jsonl", "s-a", "alpha")
    init_backend(config)
    assert archive_cycle(config, machine_id="machine-1", due_only=False).status == "verified"
    _write_session(source / "archived_sessions" / "b.jsonl", "s-b", "beta")
    assert archive_cycle(config, machine_id="machine-1", due_only=False).status == "verified"

    backend = archive_ops.archive_backend(config)
    backend_dir = backend.root / "catalog" / "segments" / "machine-1"
    orphan = backend_dir / f"snap-orphan-{os.getpid()}.json"
    orphan.write_text("{}\n", encoding="utf-8")
    active = {path.name for path in backend.iter_snapshot_dirs()}
    dry = compact_archive(config, keep_last=1, dry_run=True, machine_id="machine-1")
    assert dry["catalog_segments_pruned"] == 0
    assert orphan.is_file()

    applied = compact_archive(config, keep_last=1, dry_run=False, verify=False, machine_id="machine-1")
    current = {path.name for path in backend.iter_snapshot_dirs()}
    assert applied["catalog_segments_pruned"] == 1
    assert not orphan.exists()
    assert all(not (backend_dir / f"{snapshot_id}.json").exists() for snapshot_id in active - current)
    assert len(list(backend_dir.glob("*.json"))) == len(current)


def test_codex_snapshot_includes_and_parses_zstd_session(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    zstd_path = source / "archived_sessions" / "old.jsonl.zst"
    _write_zstd_session(zstd_path, "session-zstd", "old")

    scanned = scan_codex_sources(config)
    records = [item.record for item in scanned.files if item.source_path == zstd_path]
    assert len(records) == 1
    assert records[0].session_id == "session-zstd"
    assert records[0].parse_status == "parsed"
    assert records[0].end_at == "2026-08-19T01:02:03+00:00"


def test_zstd_prune_does_not_require_tokscale_projection(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    old = source / "archived_sessions" / "old.jsonl.zst"
    _write_zstd_session(old, "session-zstd", "old")
    init_backend(config)
    built = build_snapshot(config, machine_id=_current_machine_id(config))
    publish_snapshot(config, built.staging_root)

    unrelated_projection = config.paths.import_root / "unrelated.jsonl"
    unrelated_projection.parent.mkdir(parents=True, exist_ok=True)
    unrelated_projection.write_text("projection\n", encoding="utf-8")
    state_path = config.paths.import_root / "local-home" / ".local-home-projection-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "status": "valid",
                "files": {"/unrelated/source.jsonl": {"destination": str(unrelated_projection)}},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert mirror_stable_layer(config).status == "verified"

    plan = build_prune_plan(config, now=datetime(2026, 9, 20, tzinfo=UTC), preview_runner=_preview)
    assert len(plan.entries) == 1
    assert plan.entries[0].source_path == str(old)
    assert plan.entries[0].projection_path == ""

    result = apply_prune_plan(config, plan, preview_runner=_preview)
    assert result["status"] == "verified"
    assert result["deleted_file_count"] == 1
    assert not old.exists()


def test_catalog_and_staging_restore_round_trip_selected_session(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "sessions" / "2026" / "08" / "19" / "one.jsonl", "session-one", "one")
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    result = build_snapshot(config, machine_id="machine-test")
    publish_snapshot(config, result.staging_root)

    destination = tmp_path / "restore"
    plan = build_restore_plan(config, destination=destination, session_id="session-one")
    restored = restore_plan(config, plan)
    assert restored["status"] == "verified"
    restored_files = list(destination.rglob("*.jsonl"))
    assert len(restored_files) == 1
    assert "session-one" in restored_files[0].read_text(encoding="utf-8")


def test_snapshot_preserves_session_moved_and_appended_after_scan(tmp_path: Path, monkeypatch) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    live = source / "sessions/2026/08/19/one.jsonl"
    archived = source / "archived_sessions/one.jsonl"
    _write_session(live, "session-one", "original conversation")
    content = live.read_bytes()
    init_backend(config)
    real_materialize = archive_ops._materialize_staged_payload

    appended = b'{"type":"event","timestamp":"2026-08-19T01:00:00Z"}\n'

    def move_before_materialize(capture_root, payload_root, members):
        live.rename(archived)
        with archived.open("ab") as output:
            output.write(appended)
        return real_materialize(capture_root, payload_root, members)

    monkeypatch.setattr(archive_ops, "_materialize_staged_payload", move_before_materialize)
    result = archive_cycle(config, machine_id="machine-test", due_only=False)

    assert result.status == "verified"
    assert result.staging_cleanup == "removed"
    assert not live.exists()
    assert archived.read_bytes() == content + appended
    destination = tmp_path / "restore"
    plan = build_restore_plan(config, destination=destination, session_id="session-one")
    assert restore_plan(config, plan)["status"] == "verified"
    assert next(destination.rglob("*.jsonl")).read_bytes() == content


def test_snapshot_captures_session_archived_during_discovery(tmp_path: Path, monkeypatch) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    live = source / "sessions/2026/08/19/one.jsonl"
    archived = source / "archived_sessions/one.jsonl"
    _write_session(live, "session-one", "original conversation")
    init_backend(config)
    real_capture = archive_sources._capture_file
    moved = False

    def move_before_capture(path, destination):
        nonlocal moved
        if path == live and not moved:
            live.rename(archived)
            moved = True
        return real_capture(path, destination)

    monkeypatch.setattr(archive_sources, "_capture_file", move_before_capture)
    built = build_snapshot(config, machine_id="machine-test")

    assert any(warning.startswith("relocated-during-capture:") for warning in built.snapshots[0].warnings)
    assert {record.session_id for record in built.manifests[0].files} == {"session-one"}
    publish_snapshot(config, built.staging_root)
    assert verify_snapshot(config, built.snapshots[0].snapshot_id, deep=True)["status"] == "verified"


def test_snapshot_capture_rejects_symlink_replacement(tmp_path: Path, monkeypatch) -> None:
    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    live = source / "sessions/2026/08/19/one.jsonl"
    _write_session(live, "session-one", "conversation")
    outside = tmp_path / "outside.jsonl"
    _write_session(outside, "secret", "must not be followed")
    init_backend(config)
    real_capture = archive_sources._capture_file

    def replace_before_capture(path, destination):
        live.unlink()
        live.symlink_to(outside)
        return real_capture(path, destination)

    monkeypatch.setattr(archive_sources, "_capture_file", replace_before_capture)
    result = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert result.status == "failed"
    assert "not a link" in result.error
    assert not list((backend / "snapshots").rglob("COMMITTED"))


def test_archive_cycle_returns_terminal_failure_without_publishing_incomplete_snapshot(tmp_path: Path, monkeypatch, capsys) -> None:
    from agent_session_vault.cli import main

    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions/old.jsonl", "session-old", "old")
    init_backend(config)
    state = config.paths.home / ".config/agent-session-vault/archive-cycle-state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text('{"last_verified_at":"2026-01-01T00:00:00Z"}\n')
    before = state.read_bytes()

    # Simulate a staging materialization failure before publish.
    def fail_materialize(*args, **kwargs):
        raise ValueError("missing staged archive member")

    monkeypatch.setattr(archive_ops, "_materialize_staged_payload", fail_materialize)
    exit_code = main([
        "--config", str(config_path), "ops", "archive-cycle", "--machine-id", "machine-test",
        "--no-due-only", "--deep", "--json",
    ])
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 2
    assert result["status"] == "failed"
    assert result["reason"] == "snapshot_build_failed"
    assert result["staging_cleanup"] == "retained"
    assert "missing staged archive member" in result["error"]
    assert result["staging_root"] == str(config.archive.staging_root / result["cycle_id"])
    assert state.read_bytes() == before
    assert not list((backend / "snapshots").rglob("COMMITTED"))


@pytest.mark.parametrize("backup_error", [
    OSError("archive write failed"),
    subprocess.CalledProcessError(1, ["restic"]),
    RuntimeError("restic backup failed"),
])
def test_archive_cycle_reports_backup_errors_as_terminal_json(tmp_path: Path, monkeypatch, capsys, backup_error) -> None:
    from agent_session_vault.cli import main
    from agent_session_vault.archive_backend import ResticArchiveBackend

    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions/old.jsonl", "session-old", "old")
    init_backend(config)

    def fail_backup(*args, **kwargs):
        raise backup_error

    monkeypatch.setattr(ResticArchiveBackend, "backup_source", fail_backup)
    exit_code = main(["--config", str(config_path), "ops", "archive-cycle", "--no-due-only", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert exit_code == 2
    assert result["status"] == "failed"
    assert result["reason"] == "snapshot_publish_failed"
    assert type(backup_error).__name__ in result["error"]
    assert result["staging_cleanup"] == "retained"
    assert Path(result["staging_root"]).is_dir()
    assert not list((backend / "snapshots").rglob("COMMITTED"))


def test_staging_restore_reuses_hardlinked_codex_session_content(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    session = source / "sessions" / "2026" / "08" / "19" / "one.jsonl"
    _write_session(session, "session-one", "one")
    os.link(session, source / "archived_sessions" / "one.jsonl")
    init_backend(config)
    result = build_snapshot(config, machine_id="machine-test")
    publish_snapshot(config, result.staging_root)
    assert verify_snapshot(config, result.snapshots[0].snapshot_id, deep=True)["status"] == "verified"

    destination = tmp_path / "restore"
    plan = build_restore_plan(config, destination=destination, session_id="session-one")
    restored = restore_plan(config, plan)
    assert restored["restored_files"] == 2
    restored_files = sorted(destination.rglob("*.jsonl"))
    assert len(restored_files) == 2
    assert restored_files[0].read_bytes() == restored_files[1].read_bytes()


@pytest.mark.parametrize("phase", ["snapshot_publish", "snapshot_verify", "cycle_receipt_write"])
def test_archive_cycle_reports_late_phase_failures_without_repeating_work(tmp_path, monkeypatch, phase):
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions/old.jsonl", "session-old", "old")
    init_backend(config)
    def fail(*args, **kwargs):
        raise OSError("simulated NAS failure")
    target = {"snapshot_publish": "publish_snapshot", "snapshot_verify": "verify_snapshot", "cycle_receipt_write": "receipt"}[phase]
    monkeypatch.setattr(archive_ops, target, fail)
    result = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert result.status == "failed" and result.reason == phase + "_failed"
    assert "simulated NAS failure" in result.error
    if phase == "cycle_receipt_write":
        assert result.staging_cleanup == "removed" and not Path(result.staging_root).exists()
    else:
        assert Path(result.staging_root).exists()
    if phase != "snapshot_publish":
        assert result.snapshot_ids


def test_missing_codex_source_is_reported_without_creating_a_snapshot(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    init_backend(config)
    shutil.rmtree(source)
    result = build_snapshot(config, machine_id="machine-test")
    assert result.snapshots == ()
    assert str(source) in result.scan.missing_sources


def test_archive_cycle_skips_when_cadence_is_not_reached_and_history_is_covered(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    sibling = config.archive.staging_root / "previous-cycle" / "diagnostic.txt"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("retained", encoding="utf-8")
    first = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert first.status == "verified"
    assert first.staging_cleanup == "removed"
    assert not (config.archive.staging_root / first.cycle_id).exists()
    assert sibling.read_text(encoding="utf-8") == "retained"
    assert (source / "archived_sessions" / "old.jsonl").is_file()
    assert all(verify_snapshot(config, snapshot_id, deep=True)["status"] == "verified" for snapshot_id in first.snapshot_ids)
    second = archive_cycle(config, machine_id="machine-test", due_only=True)
    assert second.status == "not_due"
    assert second.reason == "cadence_not_reached_and_archived_sessions_covered"


def test_archive_cycle_runs_before_cadence_for_uncovered_archived_session(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    first = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert first.status == "verified"

    _write_session(source / "archived_sessions" / "new.jsonl", "session-new", "new")
    second = archive_cycle(config, machine_id="machine-test", due_only=True)

    assert second.status == "verified"
    assert second.snapshot_ids != first.snapshot_ids
    assert all(verify_snapshot(config, snapshot_id, deep=True)["status"] == "verified" for snapshot_id in second.snapshot_ids)


def test_archive_cycle_runs_before_cadence_for_changed_archived_session(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    archived = source / "archived_sessions" / "old.jsonl"
    _write_session(archived, "session-old", "old")
    init_backend(config)
    first = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert first.status == "verified"

    _write_session(archived, "session-old", "changed")
    second = archive_cycle(config, machine_id="machine-test", due_only=True)

    assert second.status == "verified"
    assert second.snapshot_ids != first.snapshot_ids


def test_archive_cycle_does_not_bypass_cadence_for_live_session_change(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    live = source / "sessions" / "2026" / "08" / "19" / "one.jsonl"
    _write_session(live, "session-one", "one")
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    first = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert first.status == "verified"

    _write_session(live, "session-one", "changed")
    second = archive_cycle(config, machine_id="machine-test", due_only=True)

    assert second.status == "not_due"
    assert second.reason == "cadence_not_reached_and_archived_sessions_covered"


def test_archive_cycle_refuses_not_due_for_snapshot_that_fails_deep_verification(tmp_path: Path) -> None:
    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    first = archive_cycle(config, machine_id="machine-test", due_only=False)
    assert first.status == "verified"
    manifest_path = next((backend / "snapshots").rglob("manifest.json"))
    manifest_path.write_text(
        manifest_path.read_text(encoding="utf-8").replace("session-old", "session-corrupt"),
        encoding="utf-8",
    )

    result = archive_cycle(config, machine_id="machine-test", due_only=True)
    assert result.status == "failed" and result.reason == "archive_admission_failed"
    assert "latest archive snapshot is not deeply verified" in result.error


def test_archive_cycle_retains_staging_when_cycle_is_partial(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    missing = tmp_path / "missing-codex"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            f'source_paths = ["{source}"]',
            f'source_paths = ["{source}", "{missing}"]',
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)

    result = archive_cycle(config, machine_id="machine-test", due_only=False)

    assert result.status == "partial"
    assert result.staging_cleanup == "retained"
    assert (config.archive.staging_root / result.cycle_id).is_dir()


@pytest.mark.parametrize("cleanup_error", [OSError("cleanup failed"), ValueError("unsafe staging path")])
def test_archive_cycle_reports_partial_when_staging_cleanup_fails(tmp_path: Path, monkeypatch, cleanup_error) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)

    def _fail_cycle_cleanup(*args, **kwargs):
        raise cleanup_error

    monkeypatch.setattr(archive_ops, "_cleanup_cycle_staging", _fail_cycle_cleanup)

    result = archive_cycle(config, machine_id="machine-test", due_only=False)

    assert result.status == "partial"
    assert result.reason == "staging_cleanup_failed"
    assert result.staging_cleanup == "failed"
    assert (config.archive.staging_root / result.cycle_id).is_dir()
    assert not (config.paths.home / ".config" / "agent-session-vault" / "archive-cycle-state.json").exists()
    receipts = [json.loads(path.read_text(encoding="utf-8")) for path in (config.archive.root / "receipts").rglob("*.json")]
    cycle_receipt = next(item for item in receipts if item["operation"] == "archive-cycle")
    assert cycle_receipt["status"] == "partial"
    assert cycle_receipt["details"]["staging_cleanup"] == "failed"


def test_cleanup_cycle_staging_rejects_paths_outside_configured_root(tmp_path: Path) -> None:
    config_path, _, _ = _config(tmp_path)
    config = load_config(config_path)
    outside = tmp_path / "cycle-outside"
    outside.mkdir()

    with pytest.raises(ValueError, match="outside the configured root"):
        archive_ops._cleanup_cycle_staging(config, outside, outside.name)

    assert outside.is_dir()


def test_cleanup_cycle_staging_rejects_symlink_without_touching_target(tmp_path: Path) -> None:
    config_path, _, _ = _config(tmp_path)
    config = load_config(config_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    marker = outside / "keep.txt"
    marker.write_text("retained", encoding="utf-8")
    config.archive.staging_root.mkdir()
    candidate = config.archive.staging_root / "cycle-test"
    candidate.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="must not be symlinks"):
        archive_ops._cleanup_cycle_staging(config, candidate, candidate.name)

    assert marker.read_text(encoding="utf-8") == "retained"
    assert candidate.is_symlink()


def test_deep_verify_detects_manifest_checksum_corruption(tmp_path: Path) -> None:
    config_path, source, backend = _config(tmp_path)
    config = load_config(config_path)
    _write_session(source / "archived_sessions" / "old.jsonl", "session-old", "old")
    init_backend(config)
    result = build_snapshot(config, machine_id="machine-test")
    published = publish_snapshot(config, result.staging_root)
    manifest_path = published[0].snapshot_dir / "manifest.json"
    manifest_path.write_text(manifest_path.read_text(encoding="utf-8").replace("session-old", "session-corrupt"), encoding="utf-8")
    verification = verify_snapshot(config, result.snapshots[0].snapshot_id, deep=True)
    assert verification["status"] == "failed"
    assert "manifest_checksum_mismatch" in verification["failures"]


def test_prune_plan_requires_snapshot_projection_and_stable_coverage_then_preserves_tokscale(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    old = source / "archived_sessions" / "old.jsonl"
    _write_session(old, "session-old", "old")
    init_backend(config)
    built = build_snapshot(config, machine_id=_current_machine_id(config))
    publish_snapshot(config, built.staging_root)
    projected = _prepare_projection_and_stable(config, old)

    plan = build_prune_plan(config, now=datetime(2026, 9, 20, tzinfo=UTC), preview_runner=_preview)
    assert len(plan.entries) == 1
    assert plan.entries[0].source_path == str(old)
    assert plan.entries[0].projection_path == str(projected)
    plan_path = write_prune_plan(plan, tmp_path / "prune-plan.json")
    loaded = load_prune_plan(plan_path)
    assert loaded.plan_digest == plan.plan_digest

    result = apply_prune_plan(config, loaded, preview_runner=_preview)
    assert result["status"] == "verified"
    assert result["deleted_file_count"] == 1
    assert not old.exists()
    assert projected.is_file()


def test_prune_plan_skips_session_hardlinks(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    active = source / "sessions" / "2026" / "08" / "19" / "one.jsonl"
    _write_session(active, "session-one", "old")
    archived = source / "archived_sessions" / "one.jsonl"
    os.link(active, archived)
    init_backend(config)
    built = build_snapshot(config, machine_id=_current_machine_id(config))
    publish_snapshot(config, built.staging_root)
    _prepare_projection_and_stable(config, archived)

    plan = build_prune_plan(config, now=datetime(2026, 9, 20, tzinfo=UTC), preview_runner=_preview)
    assert not plan.entries
    assert plan.skipped["shared_with_sessions"] == 1
    assert archived.exists()


def test_prune_apply_refuses_source_changed_after_plan(tmp_path: Path) -> None:
    config_path, source, _ = _config(tmp_path)
    config = load_config(config_path)
    old = source / "archived_sessions" / "old.jsonl"
    _write_session(old, "session-old", "old")
    init_backend(config)
    built = build_snapshot(config, machine_id=_current_machine_id(config))
    publish_snapshot(config, built.staging_root)
    _prepare_projection_and_stable(config, old)
    plan = build_prune_plan(config, now=datetime(2026, 9, 20, tzinfo=UTC), preview_runner=_preview)

    _write_session(old, "session-old", "changed")
    with pytest.raises(ValueError, match="metadata changed|checksum changed"):
        apply_prune_plan(config, plan, preview_runner=_preview)
    assert old.exists()
