#!/usr/bin/env python3
"""Synchronize or verify (--check) version alignment across opl-session-vault surfaces."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

SEMVER_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def sync_or_check(root: Path, check_only: bool = False) -> list[str]:
    drifts: list[str] = []
    pkg_json_path = root / "opl-package.json"
    pkg_json = json.loads(pkg_json_path.read_text(encoding="utf-8"))
    version = str(pkg_json.get("identity", {}).get("version", "")).strip()
    if not SEMVER_RE.fullmatch(version):
        drifts.append(f"opl-package.json: invalid identity.version={version!r}")
        return drifts

    pyproject_path = root / "pyproject.toml"
    py_orig = pyproject_path.read_text(encoding="utf-8")
    py_updated, py_count = re.subn(
        r'(?m)^(version\s*=\s*")([^"]+)(")\s*$',
        rf"\g<1>{version}\3",
        py_orig,
        count=1,
    )
    if py_count != 1:
        drifts.append('pyproject.toml: missing version = "..." line')
    elif py_updated != py_orig:
        if check_only:
            drifts.append(f"pyproject.toml: version drifted from {version}")
        else:
            pyproject_path.write_text(py_updated, encoding="utf-8")

    uv_lock_path = root / "uv.lock"
    if uv_lock_path.is_file():
        uv_orig = uv_lock_path.read_text(encoding="utf-8")
        uv_updated, uv_count = re.subn(
            r'(name\s*=\s*"agent-session-vault"\r?\nversion\s*=\s*")([^"]+)(")',
            rf"\g<1>{version}\3",
            uv_orig,
            count=1,
        )
        if uv_count == 1 and uv_updated != uv_orig:
            if check_only:
                drifts.append(f"uv.lock: agent-session-vault version drifted from {version}")
            else:
                uv_lock_path.write_text(uv_updated, encoding="utf-8")

    src_dir = root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    import importlib

    import agent_session_vault

    importlib.reload(agent_session_vault)
    runtime_version = getattr(agent_session_vault, "__version__", "")
    if runtime_version != version:
        drifts.append(
            f"agent_session_vault.__version__: expected {version!r}, got {runtime_version!r}"
        )

    return drifts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="Verify version parity without writing"
    )
    parser.add_argument(
        "--root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    args = parser.parse_args(argv)
    drifts = sync_or_check(args.root.resolve(), check_only=args.check)
    if drifts:
        for item in drifts:
            print(f"[version-drift] {item}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
