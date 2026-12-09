"""Scheduled session maintenance: one launch per stage, read-only reconciliation."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from .archive import sha256_file
from .archive_backend import ArchiveBackendError
from .archive_prune import load_prune_plan
from .config import VaultConfig
from .opl_paths import resolve_active_config_dir


def read_json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def write_json(path: Path, value: object, *, exclusive: bool = True) -> None:
    if exclusive:
        with path.open("x", encoding="utf-8") as output:
            json.dump(value, output, indent=2, ensure_ascii=False)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    else:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.pending")
        write_json(temporary, value)
        temporary.replace(path)


def local_root(config: VaultConfig) -> Path:
    return resolve_active_config_dir(config.paths.home)


def tools_for(config: VaultConfig) -> tuple[str, str, str]:
    return (str(config.paths.home / ".local/bin/python3"),
            str(config.paths.home / ".local/bin/agent-session-vault"),
            str(local_root(config) / "run-detached.py"))


def no_links(path: Path) -> None:
    if not path.is_absolute() or path != path.absolute() or ".." in path.parts:
        raise ValueError(f"path must be absolute and normalized: {path}")
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise ValueError(f"symlink path is excluded: {path}")


def run_directory(config: VaultConfig, run_dir: Path) -> Path:
    expected = local_root(config) / "ops/archive-automation"
    no_links(run_dir)
    if run_dir.parent != expected or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]*", run_dir.name):
        raise ValueError("run directory must be an immediate child of ops/archive-automation")
    return run_dir


def preflight(config: VaultConfig) -> dict:
    python, _, _ = tools_for(config)
    result = subprocess.run([python, str(local_root(config) / "nas-preflight.py")],
                            capture_output=True, text=True, timeout=55)
    try:
        payload = json.loads(result.stdout)
    except ValueError as exc:
        raise ValueError("NAS preflight did not return terminal JSON") from exc
    if not isinstance(payload, dict) or result.returncode != 0 or payload.get("status") != "ready":
        raise ValueError(f"NAS preflight blocked ({result.returncode}): {payload}")
    if Path(str(payload.get("root", ""))) != config.archive.root.parent:
        raise ValueError("NAS preflight root differs from configured archive parent")
    return payload


def stage_status(run_dir: Path, name: str) -> dict:
    base = run_dir / name
    result = {"name": name, "status": "not_started", "exit_code": None, "runner_pid": None}
    launch = Path(str(base) + ".launch.json")
    if not launch.exists():
        return result
    record = read_json(launch)
    result["command"] = record.get("command")
    result["status"] = "unknown"
    pid_path = Path(str(base) + ".pid")
    if pid_path.exists():
        pid = int(pid_path.read_text().strip())
        result["runner_pid"] = pid
        try:
            process = subprocess.run(["/bin/ps", "-ww", "-p", str(pid), "-o", "stat=", "-o", "command="],
                                     capture_output=True, text=True, timeout=5)
            line = process.stdout.strip()
            command = record.get("command", [])
            if (process.returncode == 0 and line and not line.split()[0].startswith("Z")
                    and command and Path(str(command[0])).name in line
                    and all(str(arg) in line for arg in command[1:])):
                result["status"] = "running"
        except PermissionError:
            try:
                os.kill(pid, 0)
                if not Path(str(base) + ".exit_code").exists():
                    result["status"] = "running"
            except ProcessLookupError:
                pass
            except PermissionError:
                if not Path(str(base) + ".exit_code").exists():
                    result["status"] = "running"
    exit_path = Path(str(base) + ".exit_code")
    if exit_path.exists():
        result["exit_code"] = int(exit_path.read_text().strip())
        result["status"] = "exited_without_json"
        try:
            payload = read_json(Path(str(base) + ".stdout.json"))
        except (OSError, ValueError):
            pass
        else:
            result["status"] = payload.get("status", "exited")
            result["result"] = {key: value for key, value in payload.items() if key not in {"entries", "units", "retained"}}
            if "entries" in payload:
                result["result"]["entries_count"] = len(payload["entries"])
    return result


def require_stage(run_dir: Path, name: str, expected_status: str | None) -> dict:
    stage = stage_status(run_dir, name)
    if stage["exit_code"] != 0 or stage["status"] in {"unknown", "exited_without_json", "running", "not_started"}:
        raise ValueError(f"stage lacks successful real exit code and terminal JSON: {name}: {stage['status']}")
    payload = read_json(run_dir / f"{name}.stdout.json")
    if expected_status is not None and payload.get("status") != expected_status:
        raise ValueError(f"stage {name} is {payload.get('status')}, expected {expected_status}")
    return payload


def require_dedup_report(payload: dict) -> dict:
    counters = payload.get("dedup")
    keys = ("files_seen", "file_logical_bytes", "new_content_files", "new_content_bytes", "new_objects",
            "new_archive_bytes", "reused_files", "reused_logical_bytes", "historical_reused_files", "same_cycle_reused_files")
    if not isinstance(counters, dict) or any(type(counters.get(key)) is not int or counters[key] < 0 for key in keys):
        raise ValueError("archive cycle lacks valid content-reuse counters; stop before pruning")
    if (counters["files_seen"] != counters["new_content_files"] + counters["reused_files"]
            or counters["file_logical_bytes"] != counters["new_content_bytes"] + counters["reused_logical_bytes"]
            or counters["reused_files"] != counters["historical_reused_files"] + counters["same_cycle_reused_files"]
            or (counters["new_objects"] == 0) != (counters["new_archive_bytes"] == 0)
            or (counters["new_objects"] == 0) != (counters["new_content_files"] == 0)):
        raise ValueError("archive content-reuse counters are inconsistent; stop before pruning")
    return counters


def _parse_iso_utc(raw: object, label: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} is missing")
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} is not a valid ISO timestamp: {raw!r}") from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _standalone_cycle_gate(config: VaultConfig, *, now: datetime | None = None) -> dict:
    from .archive_ops import archive_backend

    state_path = local_root(config) / "archive-cycle-state.json"
    no_links(state_path)
    if not state_path.is_file():
        raise ValueError("no verified session maintenance or standalone archive-cycle state found")
    state = read_json(state_path)
    if state.get("schema_version") != "archive-cycle-state.v1":
        raise ValueError("standalone archive-cycle state has unsupported schema_version")
    machine_id = state.get("machine_id")
    if not isinstance(machine_id, str) or not machine_id.strip():
        raise ValueError("standalone archive-cycle state lacks valid machine_id")
    machine_id_file = config.archive.machine_id_path.expanduser()
    if machine_id_file.exists():
        no_links(machine_id_file)
        if not machine_id_file.is_file():
            raise ValueError(f"configured machine_id_path is not a regular file: {machine_id_file}")
        configured_machine_id = machine_id_file.read_text(encoding="utf-8").strip()
        if configured_machine_id and machine_id != configured_machine_id:
            raise ValueError("standalone archive-cycle machine_id does not match configured machine_id")
    snapshot_ids = state.get("snapshot_ids")
    if (
        not isinstance(snapshot_ids, list)
        or not snapshot_ids
        or any(
            not isinstance(sid, str) or not sid.strip() or "/" in sid or "\\" in sid or ".." in sid
            for sid in snapshot_ids
        )
        or len(set(snapshot_ids)) != len(snapshot_ids)
    ):
        raise ValueError("standalone archive-cycle state lacks valid unique snapshot_ids")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    verified_at = _parse_iso_utc(state.get("last_verified_at"), "standalone archive-cycle last_verified_at")
    if verified_at > current + timedelta(minutes=5):
        raise ValueError("standalone archive-cycle last_verified_at is in the future")
    max_age = timedelta(days=max(config.archive.cadence_days, 1) + 7)
    if current - verified_at > max_age:
        raise ValueError(f"standalone archive-cycle state is stale (older than {max_age.days} days)")

    backend = archive_backend(config)
    backend.ensure_ready()
    snapshot_dirs = {path.name: path for path in backend.iter_snapshot_dirs(machine_id=machine_id)}
    for sid in snapshot_ids:
        snapshot_dir = snapshot_dirs.get(sid)
        if snapshot_dir is None:
            raise ValueError(f"standalone archive-cycle snapshot is missing on archive root: {sid}")
        try:
            published = backend.load_verified_metadata(snapshot_dir)
        except (ArchiveBackendError, OSError, ValueError) as exc:
            raise ValueError(f"standalone archive-cycle snapshot metadata failed: {sid}: {exc}") from exc
        if published.snapshot.machine_id != machine_id or published.snapshot.snapshot_id != sid:
            raise ValueError(f"standalone archive-cycle snapshot identity mismatch: {sid}")

    receipts_dir = backend.root / "receipts" / machine_id
    no_links(receipts_dir)
    if not receipts_dir.is_dir():
        raise ValueError("standalone archive-cycle receipts directory is missing on archive root")
    receipt_candidates = sorted(
        (path for path in receipts_dir.glob("*.json") if not path.is_symlink() and path.is_file()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for receipt_path in receipt_candidates:
        no_links(receipt_path)
        try:
            payload = read_json(receipt_path)
        except (OSError, ValueError):
            continue
        if (
            payload.get("operation") != "archive-cycle"
            or payload.get("status") != "verified"
            or payload.get("machine_id") != machine_id
        ):
            continue
        details = payload.get("details")
        if not isinstance(details, dict) or details.get("snapshot_ids") != snapshot_ids:
            continue
        dedup = require_dedup_report(details)
        return {
            "status": "standalone_cycle_verified",
            "source": "archive-cycle-state.v1",
            "machine_id": machine_id,
            "last_verified_at": state["last_verified_at"],
            "snapshot_ids": snapshot_ids,
            "receipt_path": str(receipt_path),
            "dedup": dedup,
        }
    raise ValueError("standalone archive-cycle lacks a matching verified NAS receipt with valid dedup counters")


def session_gate(config: VaultConfig, run_dir: Path, *, now: datetime | None = None) -> dict:
    run_directory(config, run_dir)
    if (run_dir / "archive-maintenance.launch.json").exists() or (run_dir / "archive-cycle.launch.json").exists():
        session = require_stage(run_dir, "archive-maintenance", "session_verified")
        if session.get("run_id") != run_dir.name:
            raise ValueError("session maintenance record belongs to another run")
        cycle = require_stage(run_dir, "archive-cycle", "verified")
        if not isinstance(cycle.get("snapshot_ids"), list) or not cycle["snapshot_ids"]:
            raise ValueError("archive cycle lacks verified snapshot ids; stop before deletion")
        require_dedup_report(cycle)
        return session
    return _standalone_cycle_gate(config, now=now)


def _stage(config: VaultConfig, run_dir: Path, name: str, arguments: list[str]) -> dict:
    python, cli, launcher = tools_for(config)
    nas = preflight(config)
    write_json(run_dir / f"{name}.preflight.json", nas)
    command = [python, launcher, "--log-dir", str(run_dir), "--name", name,
               "--", cli, "--config", str(config.config_path), *arguments, "--json"]
    # The launch reservation is the authority; a timeout is never retried.
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    launch = json.loads(result.stdout)
    if not isinstance(launch, dict):
        raise ValueError("launcher returned an invalid result; inspect existing evidence")
    write_json(run_dir / f"{name}.launcher-result.json", {**launch, "launcher_exit_code": result.returncode})
    if result.returncode != 0 or launch.get("status") != "started":
        raise ValueError(f"stage launch failed or unknown: {name}")
    while True:
        status = stage_status(run_dir, name)
        if status["exit_code"] is not None:
            return status
        if status["status"] != "running":
            # The child may exit just before its supervisor publishes wait().
            for _ in range(5):
                time.sleep(1)
                status = stage_status(run_dir, name)
                if status["exit_code"] is not None:
                    return status
            raise ValueError(f"stage has unknown terminal state; inspect without relaunch: {name}")
        time.sleep(2)


def run_sessions(config: VaultConfig, run_dir: Path) -> dict:
    run_directory(config, run_dir)
    preflight(config)
    write_json(run_dir / "session.intent.json", {"run_id": run_dir.name, "started_at": datetime.now(UTC).isoformat()})
    from .cold_archive import metrics
    before = metrics(config.paths.home / ".codex")
    write_json(run_dir / "space-before.json", before)
    cycle = _stage(config, run_dir, "archive-cycle", ["ops", "archive-cycle", "--no-due-only", "--deep"])
    dedup = require_dedup_report(require_stage(run_dir, "archive-cycle", "verified"))
    current_plan = local_root(config) / "prune-plans/current.json"
    current_plan.parent.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC)
    _stage(config, run_dir, "prune-plan", ["archive", "prune-plan", "--plan-path", str(current_plan)])
    planned = require_stage(run_dir, "prune-plan", None)
    plan = load_prune_plan(current_plan)
    if (datetime.fromisoformat(plan.created_at) < started
            or plan.plan_digest != planned.get("plan_digest") or plan.plan_id != planned.get("plan_id")):
        raise ValueError("prune plan is stale or changed; do not reuse current.json")
    immutable_plan = run_dir / "prune-plan.json"
    with immutable_plan.open("xb") as output:
        output.write(current_plan.read_bytes())
    if plan.plan_digest != load_prune_plan(immutable_plan).plan_digest:
        raise ValueError("prune plan changed while capturing this run")
    applied = None
    if plan.entries:
        _stage(config, run_dir, "prune-apply", ["archive", "prune-apply", "--plan", str(immutable_plan)])
        applied = require_stage(run_dir, "prune-apply", "verified")
        if applied.get("plan_digest") != plan.plan_digest:
            raise ValueError("prune apply returned a different plan")
    payload = {"status": "session_verified", "run_id": run_dir.name, "run_dir": str(run_dir),
               "finished_at": datetime.now(UTC).isoformat(), "cycle": cycle,
               "plan_path": str(immutable_plan), "plan_sha256": sha256_file(immutable_plan),
               "plan_id": plan.plan_id, "plan_digest": plan.plan_digest,
               "eligible_file_count": len(plan.entries), "prune": applied,
               "tokscale_before": plan.tokscale_preview,
               "tokscale_after": applied.get("tokscale_preview") if applied else None,
               "space_before": before,
               "dedup": dedup,
               "next": "cold-inventory; review whole batches, then cold-plan/cold-pack/cold-cleanup"}
    write_json(run_dir / "session-result.json", payload)
    return payload


def maintenance_status(config: VaultConfig, run_dir: Path | None = None) -> dict:
    latest = local_root(config) / "ops/archive-automation/latest-launch.json"
    launch = {}
    if run_dir is None:
        if not latest.exists():
            return {"status": "no_launch_record"}
        launch = read_json(latest)
        run_dir = Path(launch["run_dir"])
    run_directory(config, run_dir)
    names = ["archive-maintenance", "archive-cycle", "prune-plan", "prune-apply",
             "cold-inventory", "cold-plan", "cold-pack", "cold-cleanup"]
    stages = [stage_status(run_dir, name) for name in names]
    status = stages[0]["status"]
    if status == "not_started" and launch.get("status") in {"starting", "started", "launch_unknown"}:
        status = "unknown"
    if status == "session_verified" and stages[0]["exit_code"] == 0:
        status = ("completed" if stages[-1]["status"] in {"purged", "no_candidates"}
                  and stages[-1]["exit_code"] == 0 else "awaiting_cold_stages")
    return {"status": status, "run_id": run_dir.name, "run_dir": str(run_dir), "stages": stages}


def start_maintenance(config: VaultConfig) -> dict:
    preflight(config)
    root = local_root(config) / "ops/archive-automation"
    no_links(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / "launch.lock").open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("maintenance launch lock is held") from exc
        previous = maintenance_status(config)
        if previous["status"] in {"unknown", "awaiting_cold_stages"}:
            raise ValueError(f"original run is incomplete; use --status: {previous['run_dir']}")
        for stage in previous.get("stages", []):
            if stage["status"] in {"unknown", "running", "exited_without_json"}:
                raise ValueError(f"original run unresolved; use --status: {previous['run_dir']}")
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid.uuid4().hex[:8]
        run_dir = root / stamp
        run_dir.mkdir()
        python, cli, launcher = tools_for(config)
        command = [python, launcher, "--log-dir", str(run_dir), "--name", "archive-maintenance", "--",
                   cli, "--config", str(config.config_path), "ops", "archive-maintenance",
                   "--run-dir", str(run_dir), "--execute", "--json"]
        launch = {"status": "starting", "run_id": stamp, "run_dir": str(run_dir),
                  "created_at": datetime.now(UTC).isoformat(), "command": command}
        write_json(root / "latest-launch.json", launch, exclusive=False)
        # Reserve latest before calling the launcher. Unknown startup is reconciled
        # through the same directory; it never creates a second business attempt.
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            launched = json.loads(result.stdout)
            if not isinstance(launched, dict):
                raise ValueError("launcher returned an invalid result")
        except (subprocess.SubprocessError, ValueError, OSError):
            launch["status"] = "launch_unknown"
            write_json(root / "latest-launch.json", launch, exclusive=False)
            raise
        launch.update(launched, launcher_exit_code=result.returncode)
        write_json(root / "latest-launch.json", launch, exclusive=False)
        return launch
