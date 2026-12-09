from pathlib import Path

import pytest

from agent_session_vault.config import load_config
from agent_session_vault.views import build_tokscale_view


def test_load_config_reads_current_paths_and_archive(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[paths]
home = "/tmp/home"
workspace_root = "/tmp/workspace"
import_root = "/tmp/imports"
projection_home = "/tmp/projection-home"
local_workspace_extras = "/tmp/local-workspace-extras"
stable_root = "/tmp/stable"

[archive]
root = "/tmp/archive"
cadence_days = 14
cold_age_days = 30
staging_root = "/tmp/archive-staging"
machine_id_path = "/tmp/machine-id"
source_paths = ["~/.codex"]
require_quiescent_for_prune = true
""".strip()
        + "\n",
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.paths.home == Path("/tmp/home")
    assert config.paths.projection_home == Path("/tmp/projection-home")
    assert config.paths.stable_root == Path("/tmp/stable")
    assert config.archive.root == Path("/tmp/archive")
    assert config.archive.cadence_days == 14
    assert config.archive.cold_age_days == 30
    assert config.archive.source_paths[0].path == "~/.codex"
    assert config.archive.source_paths[0].kind == "codex_home"
    assert config.archive.source_paths[0].cold_age_days is None


def test_load_multiclient_archive_sources(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        """
[archive]
source_paths = [
  { path = ".gemini/antigravity", kind = "antigravity_root", cold_age_days = 0 },
  { path = ".claude/projects", kind = "claude_code", label = "projects" },
  { path = ".openclaw", kind = "openclaw_root", label = "openclaw" },
]
""",
        encoding="utf-8",
    )
    antigravity, claude, openclaw = load_config(config_path).archive.source_paths
    assert (antigravity.kind, antigravity.cold_age_days) == ("antigravity_root", 0)
    assert (claude.kind, claude.label, claude.cold_age_days) == ("claude_code", "projects", None)
    assert (openclaw.kind, openclaw.label, openclaw.cold_age_days) == ("openclaw_root", "openclaw", None)


@pytest.mark.parametrize("field", ['kind = "unknown"', 'kind = ""', 'kind = 5'])
def test_reject_unsupported_archive_source_kind(tmp_path: Path, field: str) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[archive]\nsource_paths = [{{path = "source", {field}}}]\n')
    with pytest.raises(ValueError, match=r"archive\.source_paths\[0\]\.kind"):
        load_config(config_path)


@pytest.mark.parametrize("value", ["true", "-1", "1.5", '"7"'])
def test_reject_invalid_archive_source_cold_age(tmp_path: Path, value: str) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(f'[archive]\nsource_paths = [{{path = "source", cold_age_days = {value}}}]\n')
    with pytest.raises(ValueError, match=r"cold_age_days must be a non-negative integer"):
        load_config(config_path)


@pytest.mark.parametrize(
    "payload, error",
    [
        ("[unsupported]\nvalue = true\n", "unsupported top-level fields"),
        ("[paths]\nunsupported = \"value\"\n", "unsupported paths fields"),
        ("[archive]\ncadence_days = \"14\"\n", "archive.cadence_days must be an integer"),
        ("[archive]\nsource_paths = [{}]\n", "archive.source_paths[0].path must be a non-empty string"),
    ],
)
def test_load_config_rejects_non_current_schema(tmp_path: Path, payload: str, error: str) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match=error.replace("[", r"\[").replace("]", r"\]")):
        load_config(config_path)


def test_tokscale_view_uses_only_managed_projection_inputs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    imports = tmp_path / "imports"
    projection_home = tmp_path / "projection-home"
    extras = tmp_path / "extras"
    workspace = tmp_path / "workspace"

    (home / ".codex" / "sessions").mkdir(parents=True)
    (workspace / "project" / ".codex").mkdir(parents=True)
    (imports / "local-home" / ".raw" / "codex").mkdir(parents=True)
    (imports / "fleet-node" / ".raw" / "gemini").mkdir(parents=True)
    (extras / "managed" / "codex").mkdir(parents=True)
    (extras / "managed" / "sync-state.json").write_text("{}\n", encoding="utf-8")
    (extras / "unmanaged" / "codex").mkdir(parents=True)
    projection_home.mkdir()

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f"""
[paths]
home = "{home}"
workspace_root = "{workspace}"
import_root = "{imports}"
projection_home = "{projection_home}"
local_workspace_extras = "{extras}"
stable_root = "{tmp_path / 'stable'}"
""".strip()
        + "\n",
        encoding="utf-8",
    )

    view = build_tokscale_view(load_config(config_path))

    assert view.home == projection_home
    assert ("codex", imports / "local-home" / ".raw" / "codex") in view.extra_dirs
    assert ("gemini", imports / "fleet-node" / ".raw" / "gemini") in view.extra_dirs
    assert ("codex", extras / "managed" / "codex") in view.extra_dirs
    assert ("codex", workspace / "project" / ".codex") not in view.extra_dirs
    assert ("codex", extras / "unmanaged" / "codex") not in view.extra_dirs
    assert all(home / ".codex" != path for _, path in view.extra_dirs)


def test_opl_paths_four_way_contract_and_legacy_fallback(tmp_path: Path) -> None:
    from agent_session_vault.opl_paths import (
        opl_cache_dir,
        opl_config_dir,
        opl_data_dir,
        opl_logs_dir,
        resolve_active_config_dir,
    )

    home = tmp_path / "home"
    assert opl_config_dir(home, {}, "darwin") == home / "Library/Application Support/OPL/config/opl-session-vault"
    assert opl_data_dir(home, {}, "darwin") == home / "Library/Application Support/OPL/data/opl-session-vault"
    assert opl_cache_dir(home, {}, "darwin") == home / "Library/Caches/com.onepersonlab.opl-session-vault"
    assert opl_logs_dir(home, {}, "darwin") == home / "Library/Logs/OPL/opl-session-vault"

    # Fresh home defaults to canonical OPL config directory
    assert resolve_active_config_dir(home, {}, "darwin") == opl_config_dir(home, {}, "darwin")

    # Legacy veteran home without canonical config falls back cleanly without symlinks
    legacy = home / ".config/agent-session-vault"
    legacy.mkdir(parents=True)
    assert resolve_active_config_dir(home, {}, "darwin") == legacy

    # Canonical config.toml takes precedence once populated
    canonical = opl_config_dir(home, {}, "darwin")
    canonical.mkdir(parents=True)
    (canonical / "config.toml").write_text("", encoding="utf-8")
    assert resolve_active_config_dir(home, {}, "darwin") == canonical


def test_opl_paths_isolates_explicit_home_from_ambient_xdg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_session_vault.opl_paths import opl_config_dir, resolve_active_config_dir

    ambient_xdg = tmp_path / "runner-xdg-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(ambient_xdg))
    isolated_home = tmp_path / "isolated-home"
    assert opl_config_dir(isolated_home, platform="linux") == isolated_home / ".config/opl/opl-session-vault"
    assert resolve_active_config_dir(isolated_home, platform="linux") == isolated_home / ".config/opl/opl-session-vault"

