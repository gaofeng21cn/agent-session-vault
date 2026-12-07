from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from agent_session_vault import archive_maintenance as maintenance
from agent_session_vault import cold_archive
from agent_session_vault.archive_ops import archive_cycle, init_backend
from agent_session_vault.archive_prune import PrunePlan, _plan_digest, prune_plan_payload, write_prune_plan


def zero_dedup():
    return {key: 0 for key in ("files_seen", "file_logical_bytes", "new_content_files", "new_content_bytes", "new_objects",
                               "new_archive_bytes", "reused_files", "reused_logical_bytes", "historical_reused_files", "same_cycle_reused_files")}


def stage(run_dir, name, payload, code=0):
    maintenance.write_json(run_dir / f"{name}.launch.json", {"command": [sys.executable, "-c", "pass"]})
    maintenance.write_json(run_dir / f"{name}.stdout.json", payload)
    (run_dir / f"{name}.exit_code").write_text(f"{code}\n")


def empty_plan(now=None):
    draft = PrunePlan(plan_id="test-plan", created_at=(now or datetime.now(UTC)).isoformat(),
                      machine_id="test-machine", cold_age_days=30, stable_root="/stable",
                      imports_fingerprint="fingerprint", tokscale_preview={"tokens": 42},
                      entries=(), skipped={}, plan_digest="")
    return replace(draft, plan_digest=_plan_digest(draft))


def test_sessions_create_new_immutable_plan_and_skip_only_empty_apply(environment, monkeypatch):
    config, run_dir = environment
    monkeypatch.setattr(maintenance, "preflight", lambda _: {"status": "ready"})
    calls = []
    def execute(_, directory, name, arguments):
        calls.append((name, arguments))
        if name == "archive-cycle":
            payload = {"status": "verified", "snapshot_ids": ["fresh-snapshot"], "dedup": zero_dedup()}
        elif name == "prune-plan":
            plan = empty_plan()
            write_prune_plan(plan, Path(arguments[-1]))
            payload = prune_plan_payload(plan)
        else:
            pytest.fail("empty plan must not launch prune-apply")
        stage(directory, name, payload)
        return maintenance.stage_status(directory, name)
    monkeypatch.setattr(maintenance, "_stage", execute)
    result = maintenance.run_sessions(config, run_dir)
    assert [name for name, _ in calls] == ["archive-cycle", "prune-plan"]
    assert "--no-due-only" in calls[0][1] and "--deep" in calls[0][1]
    assert result["status"] == "session_verified"
    assert result["eligible_file_count"] == 0 and result["prune"] is None
    assert result["tokscale_after"] is None
    assert (run_dir / "prune-plan.json").is_file()
    # A second execution of this run cannot launch another archive command.
    with pytest.raises(FileExistsError):
        maintenance.run_sessions(config, run_dir)
    assert len(calls) == 2


@pytest.mark.parametrize("status,code", [("failed", 1), ("partial", 0), ("pending", 0), ("busy", 0), ("not_due", 0)])
def test_sessions_stop_before_plan_for_any_unverified_cycle(environment, monkeypatch, status, code):
    config, run_dir = environment
    monkeypatch.setattr(maintenance, "preflight", lambda _: {})
    calls = []
    def execute(_, directory, name, arguments):
        calls.append(name)
        stage(directory, name, {"status": status}, code)
        return maintenance.stage_status(directory, name)
    monkeypatch.setattr(maintenance, "_stage", execute)
    with pytest.raises(ValueError):
        maintenance.run_sessions(config, run_dir)
    assert calls == ["archive-cycle"]


def test_stale_prune_plan_is_never_applied(environment, monkeypatch):
    config, run_dir = environment
    monkeypatch.setattr(maintenance, "preflight", lambda _: {})
    def execute(_, directory, name, arguments):
        if name == "archive-cycle":
            payload = {"status": "verified", "dedup": zero_dedup()}
        else:
            assert name == "prune-plan"
            plan = empty_plan(datetime.now(UTC) - timedelta(days=1))
            write_prune_plan(plan, Path(arguments[-1]))
            payload = prune_plan_payload(plan)
        stage(directory, name, payload)
        return maintenance.stage_status(directory, name)
    monkeypatch.setattr(maintenance, "_stage", execute)
    with pytest.raises(ValueError, match="stale"):
        maintenance.run_sessions(config, run_dir)
    assert not (run_dir / "prune-plan.json").exists()


def test_missing_exit_code_cannot_be_inferred_from_receipt(environment):
    config, run_dir = environment
    maintenance.write_json(run_dir / "archive-cycle.launch.json", {"command": ["/nonexistent"]})
    maintenance.write_json(run_dir / "archive-cycle.stdout.json", {"status": "verified"})
    maintenance.write_json(run_dir / "session-result.json", {"status": "session_verified"})
    with pytest.raises(ValueError, match="real exit code"):
        maintenance.require_stage(run_dir, "archive-cycle", "verified")
    assert maintenance.maintenance_status(config, run_dir)["stages"][1]["exit_code"] is None


def test_unknown_launch_reservation_blocks_second_maintenance(environment, monkeypatch):
    config, run_dir = environment
    monkeypatch.setattr(maintenance, "preflight", lambda _: {})
    maintenance.write_json(run_dir.parent / "latest-launch.json", {"status": "starting", "run_dir": str(run_dir)})
    assert maintenance.maintenance_status(config)["status"] == "unknown"
    with pytest.raises(ValueError, match="incomplete"):
        maintenance.start_maintenance(config)
    assert not (run_dir / "archive-maintenance.launch.json").exists()


def test_preflight_failure_precedes_launch_state_writes(environment, monkeypatch):
    config, run_dir = environment
    def blocked(_):
        raise ValueError("NAS unavailable")
    monkeypatch.setattr(maintenance, "preflight", blocked)
    with pytest.raises(ValueError, match="NAS unavailable"):
        maintenance.start_maintenance(config)
    assert not (run_dir.parent / "latest-launch.json").exists()
    assert not (run_dir.parent / "launch.lock").exists()


def test_status_does_not_write_or_launch(environment, monkeypatch):
    config, run_dir = environment
    def forbidden(*args, **kwargs):
        pytest.fail("status must not write or run NAS preflight")
    monkeypatch.setattr(maintenance, "preflight", forbidden)
    monkeypatch.setattr(maintenance, "write_json", forbidden)
    assert maintenance.maintenance_status(config)["status"] == "no_launch_record"
    assert maintenance.maintenance_status(config, run_dir)["status"] == "not_started"


def test_detached_launcher_returns_early_runs_once_and_records_actual_exit(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "scripts/run_detached.py"
    run_dir = tmp_path / "detached"
    marker = tmp_path / "calls"
    program = f"import time,json; from pathlib import Path; Path({str(marker)!r}).open('a').write('once\\n'); time.sleep(0.12); print(json.dumps({{'status':'test'}})); raise SystemExit(7)"
    command = [sys.executable, str(launcher), "--log-dir", str(run_dir), "--name", "child", "--", sys.executable, "-c", program]
    launch = subprocess.run(command, capture_output=True, text=True, timeout=5)
    assert launch.returncode == 0 and json.loads(launch.stdout)["status"] == "started"
    assert not (run_dir / "child.exit_code").exists()
    deadline = time.monotonic() + 5
    while not (run_dir / "child.exit_code").exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert (run_dir / "child.exit_code").read_text().strip() == "7"
    duplicate = subprocess.run(command, capture_output=True, text=True, timeout=5)
    assert duplicate.returncode == 75
    assert marker.read_text() == "once\n"


def test_supervisor_start_failure_does_not_fabricate_business_exit(tmp_path):
    launcher = Path(__file__).resolve().parents[1] / "scripts/run_detached.py"
    result = subprocess.run([sys.executable, str(launcher), "--log-dir", str(tmp_path), "--name", "child", "--", "/nonexistent-business-command"],
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 1
    assert not (tmp_path / "child.exit_code").exists()
    assert json.loads((tmp_path / "child.supervisor.json").read_text())["status"] == "unknown"


def test_detached_maintenance_reconciles_original_real_stage_exit_codes(environment):
    """Exercise the actual CLI/launcher/worker boundary with tiny fake business stages."""
    config, unused = environment
    repository = Path(__file__).resolve().parents[1]
    local = maintenance.local_root(config)
    binaries = config.paths.home / ".local/bin"
    binaries.mkdir(parents=True)
    (binaries / "python3").symlink_to(sys.executable)
    (local / "run-detached.py").write_bytes((repository / "scripts/run_detached.py").read_bytes())
    (local / "nas-preflight.py").write_text("import json; print(json.dumps(" + repr(
        {"status": "ready", "root": str(config.archive.root.parent)}) + "))\n")
    cli = binaries / "agent-session-vault"
    cli.write_text(f'''#!{sys.executable}
import sys, json
from pathlib import Path
sys.path.insert(0, {str(repository / 'src')!r})
from datetime import UTC, datetime
from dataclasses import replace
from agent_session_vault.archive_prune import PrunePlan, _plan_digest, write_prune_plan, prune_plan_payload
if "archive-cycle" in sys.argv:
    print(json.dumps({{"status":"verified","snapshot_ids":["sandbox-snapshot"],"dedup":{zero_dedup()!r}}}))
elif "prune-plan" in sys.argv:
    plan=PrunePlan("sandbox-plan",datetime.now(UTC).isoformat(),"sandbox-machine",30,"/stable","fingerprint",{{"tokens":42}},(),{{}},"")
    plan=replace(plan,plan_digest=_plan_digest(plan))
    write_prune_plan(plan,Path(sys.argv[sys.argv.index("--plan-path")+1]))
    print(json.dumps(prune_plan_payload(plan)))
else:
    from agent_session_vault.cli import main
    raise SystemExit(main())
''')
    cli.chmod(0o700)
    launched = maintenance.start_maintenance(config)
    assert launched["status"] == "started"
    run_dir = Path(launched["run_dir"])
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = maintenance.maintenance_status(config)
        if status["stages"][0]["exit_code"] is not None:
            break
        time.sleep(0.1)
    assert status["status"] == "awaiting_cold_stages", status
    assert [item["exit_code"] for item in status["stages"][:3]] == [0, 0, 0]
    assert status["stages"][3]["status"] == "not_started"
    assert maintenance.session_gate(config, run_dir)["plan_id"] == "sandbox-plan"
    with pytest.raises(ValueError, match="incomplete"):
        maintenance.start_maintenance(config)
    assert len(list(run_dir.glob("archive-cycle.launch.json"))) == 1


@pytest.mark.parametrize("dedup", [None, {"files_seen": 0}, {**zero_dedup(), "reused_files": 1}])
def test_bad_dedup_counters_stop_before_any_plan(environment, monkeypatch, dedup):
    config, run_dir = environment
    monkeypatch.setattr(maintenance, "preflight", lambda _: {})
    calls = []
    def execute(_, directory, name, arguments):
        calls.append(name)
        stage(directory, name, {"status": "verified", "dedup": dedup})
        return maintenance.stage_status(directory, name)
    monkeypatch.setattr(maintenance, "_stage", execute)
    with pytest.raises(ValueError, match="counters"):
        maintenance.run_sessions(config, run_dir)
    assert calls == ["archive-cycle"]


def test_session_gate_requires_verified_archive_and_run_consistency(environment):
    config, run_dir = environment
    stage(run_dir, "archive-maintenance", {"status": "session_verified", "run_id": run_dir.name, "plan_id": "p1"})
    stage(run_dir, "archive-cycle", {"status": "verified", "snapshot_ids": ["snap-1"], "dedup": zero_dedup()})

    # Valid verified archive + matching run_id passes without chained prune-plan/prune-apply receipts.
    assert maintenance.session_gate(config, run_dir)["plan_id"] == "p1"

    other_dir = run_dir.parent / "other-run"
    other_dir.mkdir()
    stage(other_dir, "archive-maintenance", {"status": "session_verified", "run_id": run_dir.name})
    stage(other_dir, "archive-cycle", {"status": "verified", "snapshot_ids": ["snap-1"], "dedup": zero_dedup()})
    with pytest.raises(ValueError, match="another run"):
        maintenance.session_gate(config, other_dir)

    no_snapshots = run_dir.parent / "empty-archive"
    no_snapshots.mkdir()
    stage(no_snapshots, "archive-maintenance", {"status": "session_verified", "run_id": no_snapshots.name})
    stage(no_snapshots, "archive-cycle", {"status": "verified", "snapshot_ids": [], "dedup": zero_dedup()})
    with pytest.raises(ValueError, match="snapshot"):
        maintenance.session_gate(config, no_snapshots)


def test_session_gate_rejects_missing_or_inconsistent_dedup_counters(environment):
    config, run_dir = environment
    stage(run_dir, "archive-maintenance", {"status": "session_verified", "run_id": run_dir.name})
    stage(run_dir, "archive-cycle", {"status": "verified", "snapshot_ids": ["snap-1"]})
    with pytest.raises(ValueError, match="content-reuse counters"):
        maintenance.session_gate(config, run_dir)

    invalid = zero_dedup()
    invalid["files_seen"] = 1
    stage_path = run_dir / "archive-cycle.stdout.json"
    stage_path.write_text(
        json.dumps({"status": "verified", "snapshot_ids": ["snap-1"], "dedup": invalid}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="inconsistent"):
        maintenance.session_gate(config, run_dir)


def test_standalone_session_gate_verifies_cycle_state_nas_snapshot_and_receipt(environment, monkeypatch):
    config, run_dir = environment
    archived = config.paths.home / ".codex/archived_sessions/codex-one.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text('{"type":"session_meta","payload":{"id":"codex-one"}}\n', encoding="utf-8")
    init_backend(config)
    cycle = archive_cycle(config, due_only=False, deep=True)
    assert cycle.status == "verified"

    gate = maintenance.session_gate(config, run_dir)
    assert gate["status"] == "standalone_cycle_verified"
    assert gate["snapshot_ids"] == list(cycle.snapshot_ids)
    assert gate["receipt_path"] == cycle.receipt_path

    monkeypatch.setattr(cold_archive, "preflight", lambda _: {"status": "ready"})
    measured = cold_archive.inventory(config, run_dir)
    assert measured["status"] == "measured"


def test_standalone_session_gate_rejects_missing_stale_mismatch_or_tampered_evidence(environment):
    config, run_dir = environment
    archived = config.paths.home / ".codex/archived_sessions/codex-one.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text('{"type":"session_meta","payload":{"id":"codex-one"}}\n', encoding="utf-8")

    with pytest.raises(ValueError, match="no verified session maintenance"):
        maintenance.session_gate(config, run_dir)

    init_backend(config)
    cycle = archive_cycle(config, due_only=False, deep=True)
    assert cycle.status == "verified"

    state_path = maintenance.local_root(config) / "archive-cycle-state.json"
    original_state = maintenance.read_json(state_path)
    verified_at = datetime.fromisoformat(original_state["last_verified_at"])

    with pytest.raises(ValueError, match="stale"):
        maintenance.session_gate(config, run_dir, now=verified_at + timedelta(days=config.archive.cadence_days + 8))
    with pytest.raises(ValueError, match="future"):
        maintenance.session_gate(config, run_dir, now=verified_at - timedelta(hours=1))

    machine_id_file = config.archive.machine_id_path.expanduser()
    original_mid = machine_id_file.read_text(encoding="utf-8")
    machine_id_file.write_text("other-machine-id\n", encoding="utf-8")
    with pytest.raises(ValueError, match="machine_id"):
        maintenance.session_gate(config, run_dir)
    machine_id_file.write_text(original_mid, encoding="utf-8")

    manifest_path = config.archive.root / "snapshots" / cycle.machine_id / cycle.snapshot_ids[0] / "manifest.json"
    original_manifest = manifest_path.read_text(encoding="utf-8")
    manifest_path.write_text(original_manifest.replace("codex-one.jsonl", "tampered.jsonl"), encoding="utf-8")
    with pytest.raises(ValueError, match="metadata failed"):
        maintenance.session_gate(config, run_dir)
    manifest_path.write_text(original_manifest, encoding="utf-8")

    receipt_path = Path(cycle.receipt_path)
    original_receipt = maintenance.read_json(receipt_path)
    bad_receipt = {**original_receipt, "details": {**original_receipt["details"], "dedup": {**zero_dedup(), "reused_files": 99}}}
    receipt_path.write_text(json.dumps(bad_receipt) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="inconsistent"):
        maintenance.session_gate(config, run_dir)

    receipt_path.unlink()
    with pytest.raises(ValueError, match="matching verified NAS receipt"):
        maintenance.session_gate(config, run_dir)

    committed = config.archive.root / "snapshots" / cycle.machine_id / cycle.snapshot_ids[0] / "COMMITTED"
    committed.unlink()
    with pytest.raises(ValueError, match="snapshot is missing"):
        maintenance.session_gate(config, run_dir)
