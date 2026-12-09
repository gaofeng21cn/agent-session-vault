from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version as _dist_version
from pathlib import Path
import tomllib

__all__ = ["__version__"]


def _resolve_version() -> str:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            raw = str(data.get("project", {}).get("version", "")).strip()
            if raw:
                return raw
        except (OSError, tomllib.TOMLDecodeError):
            pass
    try:
        return _dist_version("agent-session-vault")
    except PackageNotFoundError:
        return "0.0.0"


__version__ = _resolve_version()
