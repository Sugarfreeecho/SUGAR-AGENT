#!/usr/bin/env python3
"""Refresh the sidebar runtime version stamp to today's date.

The version token looks like ``v5.20260920`` (``v<major>.<YYYYMMDD>``) and is
embedded in the frontend shell and the built dist. On every commit this script
rewrites the date part to the current local date, keeping the major prefix.

The pre-commit hook stages only the files whose stamp changed.
"""

from __future__ import annotations

import re
import subprocess
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = [
    ROOT / "frontend" / "index.html",
    ROOT / "app" / "templates" / "dist" / "index.html",
]
TOKEN_RE = re.compile(r"v\d+\.\d{8}")


def main(*, stage: bool = False) -> int:
    stamp = f"v5.{date.today():%Y%m%d}"
    changes = {}
    to_stage = []
    for path in TARGETS:
        if not path.exists():
            if stage:
                print(f"Missing version target: {path.relative_to(ROOT)}", file=sys.stderr)
                return 1
            continue
        # Read and write with newline="" so the stamp edit never rewrites line
        # endings. Default text mode translates LF <-> CRLF on Windows, which
        # makes frontend/index.html and the built dist differ byte-wise and
        # fails check_frontend_dist_sync on the next date bump.
        with path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
        new_text, n = TOKEN_RE.subn(stamp, text)
        if stage and n:
            # A previous hook may have updated both files and then failed to
            # stage them. Recover just that edit, leaving other work untouched.
            name = path.relative_to(ROOT).as_posix()
            indexed = subprocess.check_output(["git", "show", f":{name}"], cwd=ROOT, text=True, encoding="utf-8")
            expected = TOKEN_RE.sub(stamp, indexed)
            if expected != indexed or new_text != text:
                if new_text.replace("\r\n", "\n") != expected:
                    print("Stage or set aside unstaged HTML edits before updating the version:", name, file=sys.stderr)
                    return 1
                to_stage.append(name)
        if n and new_text != text:
            changes[path] = new_text
        elif n:
            print(f"[version] {path.relative_to(ROOT)} already {stamp}")
    if not changes and not to_stage:
        print(f"[version] no change (stamp {stamp})")
        return 0
    for path, new_text in changes.items():
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write(new_text)
        print(f"[version] {path.relative_to(ROOT)} -> {stamp}")
    if to_stage:
        return subprocess.run(["git", "add", "--", *to_stage], cwd=ROOT, check=False).returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
