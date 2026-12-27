#!/usr/bin/env python3
"""Install local Git hooks for SugarAgent development."""

from __future__ import annotations

import stat
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / ".git" / "hooks"

# Keep repository paths and staging logic in version-controlled Python code.
_LAUNCHER = """#!/bin/sh
if [ -x python/python.exe ]; then
    py=python/python.exe
elif command -v python3 >/dev/null 2>&1; then
    py=python3
else
    py=python
fi
exec "$py" scripts/check_frontend_commit_policy.py """
PRE_COMMIT_BODY = _LAUNCHER + "--pre-commit\n"
PRE_PUSH_BODY = _LAUNCHER + "--pushed\n"

_OLD_PRE_COMMIT = """#!/bin/sh
python scripts/update_frontend_version.py
git add frontend/index.html frontend/src/shell-body.html app/templates/dist/index.html 2>/dev/null || true
python scripts/check_frontend_commit_policy.py
"""
_OLD_PRE_PUSH = "#!/bin/sh\npython scripts/check_frontend_commit_policy.py\n"


def has_legacy_pre_commit() -> bool:
    hook = HOOKS / "pre-commit"
    return hook.is_file() and hook.read_text(encoding="utf-8", errors="replace").strip() == _OLD_PRE_COMMIT.strip()


def main() -> int:
    if not (ROOT / ".git").exists():
        print("Not inside the SugarAgent Git worktree.")
        return 2
    HOOKS.mkdir(parents=True, exist_ok=True)
    hooks = {
        HOOKS / "pre-commit": (PRE_COMMIT_BODY, _OLD_PRE_COMMIT,
                               _OLD_PRE_COMMIT.replace(" frontend/src/shell-body.html", "")),
        HOOKS / "pre-push": (PRE_PUSH_BODY, _OLD_PRE_PUSH),
    }
    # Check both hooks before writing either so upgrades preserve local customizations.
    for path, versions in hooks.items():
        if path.is_symlink() or (path.exists() and path.read_bytes().replace(b"\r\n", b"\n") not in
                                 {body.encode("utf-8") for body in versions}):
            print(f"Custom hook preserved: {path}. Merge the new launcher manually.", file=sys.stderr)
            return 1
    for path, versions in hooks.items():
        path.write_bytes(versions[0].encode("utf-8"))
        mode = path.stat().st_mode
        path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"Installed {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
