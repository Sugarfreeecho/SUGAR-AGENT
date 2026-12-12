"""Resolve the Node.js binary for sidecars and QR login helpers.

Resolution order:
1. ``SUGAR_NODE`` explicit override (executable path or directory)
2. ``NODE_HOME`` host setting (directory or executable path)
3. Bundled ``<runtime>/node/node(.exe)`` discovered from ``sys.executable`` or plugin path
4. System ``PATH`` via ``shutil.which("node")`` (fallback ``"node"``)
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Mapping


def _candidate_names() -> tuple[str, ...]:
    return ("node.exe", "node") if os.name == "nt" else ("node", "node.exe")


def _resolve_from_dir_or_file(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    try:
        target = Path(value).expanduser()
        if target.is_file():
            return str(target)
        if target.is_dir():
            for name in _candidate_names():
                direct = target / name
                if direct.is_file():
                    return str(direct)
            bin_node = target / "bin" / "node"
            if bin_node.is_file():
                return str(bin_node)
    except (OSError, RuntimeError, ValueError):
        pass
    return ""


def _bundled_node() -> str:
    names = _candidate_names()
    anchors = (Path(sys.executable), Path(__file__))
    seen: set[Path] = set()
    for anchor in anchors:
        try:
            resolved = anchor.resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        for parent in resolved.parents:
            if parent in seen:
                continue
            seen.add(parent)
            for name in names:
                candidate = parent / "node" / name
                try:
                    if candidate.is_file():
                        return str(candidate)
                except OSError:
                    continue
            bin_candidate = parent / "node" / "bin" / "node"
            try:
                if bin_candidate.is_file():
                    return str(bin_candidate)
            except OSError:
                continue
    return ""


def node_bin(env: Mapping[str, str] | None = None) -> str:
    """Return the Node.js executable path to invoke."""
    source = os.environ if env is None else env
    override = str(source.get("SUGAR_NODE") or "").strip()
    if override:
        resolved = _resolve_from_dir_or_file(override)
        return resolved or override

    from_home = _resolve_from_dir_or_file(str(source.get("NODE_HOME") or ""))
    if from_home:
        return from_home

    bundled = _bundled_node()
    if bundled:
        return bundled

    return shutil.which("node", path=source.get("PATH")) or "node"
