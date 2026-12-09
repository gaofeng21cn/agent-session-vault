"""OPL family 4-way directory contract for OPL Session Vault."""
from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import subprocess
import sys

SLUG = "opl-session-vault"
LEGACY_CONFIG_DIR_NAME = "agent-session-vault"


def _resolve_home_and_env(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Mapping[str, str]]:
    process_home = Path.home().expanduser()
    resolved_home = process_home if home is None else home.expanduser()
    if env is not None:
        return resolved_home, env
    if home is not None and resolved_home != process_home:
        return resolved_home, {}
    return resolved_home, os.environ


def opl_family_root(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    if resolved_platform == "darwin":
        return resolved_home / "Library" / "Application Support" / "OPL"
    xdg_data = resolved_env.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else (resolved_home / ".local" / "share")
    return base / "opl"


def opl_config_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_CONFIG_HOME", "").strip()
    if override:
        return Path(override).expanduser() / SLUG
    if resolved_platform == "darwin":
        return opl_family_root(resolved_home, resolved_env, resolved_platform) / "config" / SLUG
    xdg_cfg = resolved_env.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_cfg).expanduser() if xdg_cfg else (resolved_home / ".config")
    return base / "opl" / SLUG


def opl_data_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_DATA_HOME", "").strip()
    if override:
        return Path(override).expanduser() / SLUG
    if resolved_platform == "darwin":
        return opl_family_root(resolved_home, resolved_env, resolved_platform) / "data" / SLUG
    xdg_data = resolved_env.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg_data).expanduser() if xdg_data else (resolved_home / ".local" / "share")
    return base / "opl" / SLUG


def opl_state_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_STATE_HOME", "").strip()
    if override:
        return Path(override).expanduser() / SLUG
    if resolved_platform == "darwin":
        return opl_family_root(resolved_home, resolved_env, resolved_platform) / "state" / SLUG
    xdg_state = resolved_env.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state).expanduser() if xdg_state else (resolved_home / ".local" / "state")
    return base / "opl" / SLUG


def opl_cache_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_CACHE_HOME", "").strip()
    if override:
        return Path(override).expanduser() / SLUG
    if resolved_platform == "darwin":
        return resolved_home / "Library" / "Caches" / f"com.onepersonlab.{SLUG}"
    xdg_cache = resolved_env.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg_cache).expanduser() if xdg_cache else (resolved_home / ".cache")
    return base / "opl" / SLUG


def opl_logs_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    resolved_platform = sys.platform if platform is None else platform
    override = resolved_env.get("OPL_LOG_HOME", "").strip()
    if override:
        return Path(override).expanduser() / SLUG
    if resolved_platform == "darwin":
        return resolved_home / "Library" / "Logs" / "OPL" / SLUG
    return opl_state_dir(resolved_home, resolved_env, resolved_platform) / "logs"


def ensure_cache_dir_excluded_from_backup(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin" and Path("/usr/bin/xattr").is_file():
        subprocess.run(
            [
                "/usr/bin/xattr",
                "-w",
                "com.apple.metadata:com_apple_backup_excludeItem",
                "com.apple.backupd",
                str(cache_dir),
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return cache_dir


def legacy_config_dir(home: Path | None = None) -> Path:
    return (home or Path.home()).expanduser() / ".config" / LEGACY_CONFIG_DIR_NAME


def resolve_active_config_dir(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    """Returns canonical OPL config dir when populated, else falls back cleanly to legacy ~/.config/agent-session-vault without symlinks."""
    resolved_home, resolved_env = _resolve_home_and_env(home, env)
    canonical = opl_config_dir(resolved_home, resolved_env, platform)
    legacy = legacy_config_dir(resolved_home)
    if canonical.is_dir() and any(canonical.iterdir()):
        return canonical
    if legacy.is_dir():
        return legacy
    return canonical


def resolve_default_config_path(
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    return resolve_active_config_dir(home, env, platform) / "config.toml"
