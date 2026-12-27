#!/usr/bin/env python3
"""Guard frontend source/dist consistency before committing or pushing.

The pre-commit hook updates the version stamp before checking staged inputs
and generated files. Running without flags only checks the current index.

Frontend-related files trigger the check; pure backend commits skip it so the
reproducible Vite build is not run on every commit.

Use --pushed when running from a pre-push hook: the check then inspects the
files touched by HEAD instead of the index, because nothing is staged at push
time. Set SKIP_FRONTEND_CHECK=1 to bypass the whole check (CI/emergency).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DIST = "app/templates/dist/"
SOURCE_DIR = "frontend/src/"
# Both the chat bundle and the standalone settings pages use these scripts.
SHARED_SOURCES = (
    "app/templates/static/myagent_path_picker.js",
    "app/templates/static/settings/resource_cache.js",
)
SOURCE_FILES = ("frontend/index.html", *SHARED_SOURCES)


def _is_source(path: str) -> bool:
    return path.startswith(SOURCE_DIR) or path in SOURCE_FILES


def _git_paths(*args: str) -> list[str]:
    output = subprocess.check_output(["git", *args], cwd=ROOT)
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def _changed_paths(pushed: bool) -> list[str]:
    if pushed:
        # Nothing is staged at push time; inspect the commit being pushed.
        return _git_paths("diff-tree", "--root", "--no-commit-id", "--name-only", "-z", "-r", "HEAD")
    return _git_paths("diff", "--cached", "--name-only", "-z")


def _is_frontend_related(paths: list[str]) -> bool:
    return any(_is_source(p) or p.startswith(("frontend/", DIST)) for p in paths)


def _warn_staged_shape(paths: list[str]) -> int:
    if not paths:
        return 0
    src_changed = any(map(_is_source, paths))
    dist_changed = any(p.startswith(DIST) for p in paths)
    if src_changed and not dist_changed:
        print("Frontend source changed but app/templates/dist is not staged.", file=sys.stderr)
        print("Run `npm run build` from frontend/ and stage the generated dist.", file=sys.stderr)
        return 1
    if dist_changed and not src_changed:
        print("Frontend dist changed without matching frontend source changes.", file=sys.stderr)
        print("Stage the matching frontend or shared source and rebuild.", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--pre-commit", action="store_true", help="update and stage the version stamp first")
    mode.add_argument("--pushed", action="store_true", help="inspect HEAD instead of the index (pre-push)")
    args = parser.parse_args()

    if args.pre_commit:
        from update_frontend_version import main as update_version

        if update_version(stage=True):
            return 1

    if os.environ.get("SKIP_FRONTEND_CHECK") == "1":
        return 0

    if not args.pre_commit and not args.pushed:
        # Old generated hooks invoke this script without flags after ignoring
        # a failed git add containing the removed shell template.
        from install_git_hooks import has_legacy_pre_commit

        if has_legacy_pre_commit():
            print("Outdated pre-commit hook. Run python scripts/install_git_hooks.py and retry.", file=sys.stderr)
            return 1

    paths = _changed_paths(args.pushed)
    if not _is_frontend_related(paths):
        return 0

    if not args.pushed and _warn_staged_shape(paths):
        return 1

    # Vite reads the working tree. Partial staging can pair a new bundle
    # with an old source file, or leave a referenced bundle out of Git.
    build_paths = (DIST, SOURCE_DIR, *SOURCE_FILES)
    revision = ["HEAD"] if args.pushed else []
    outside = _git_paths("diff", "--name-only", "-z", *revision, "--", *build_paths)
    outside += _git_paths("ls-files", "--others", "--exclude-standard", "-z", "--", *build_paths)
    if outside:
        print("Frontend sources or dist differ from the commit:", *outside, sep="\n  ", file=sys.stderr)
        print("Check the source changes and stage the complete build with git add -A -- app/templates/dist.",
              file=sys.stderr)
        return 1

    return subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_frontend_dist_sync.py")],
        cwd=ROOT,
        check=False,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
