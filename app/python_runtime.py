"""Agent-wide Python/Node runtime selection and child-process environment setup."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path
from typing import Mapping, MutableMapping


ROOT = Path(__file__).resolve().parents[1]


def _is_windows() -> bool:
    """Keep platform detection patchable without mutating the global os module."""

    return platform.system() == "Windows"


def bundled_python(root: Path = ROOT, *, windowed: bool = False) -> Path | None:
    """Return the repository-bundled interpreter when it exists."""
    windows = _is_windows()
    name = "pythonw.exe" if windowed and windows else ("python.exe" if windows else "python3")
    candidates = [root / "python" / name]
    if not windows:
        candidates.extend([root / "python" / "bin" / "python3", root / "python" / "python"])
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def bundled_node(root: Path = ROOT) -> Path | None:
    """Return the application-bundled Node executable when it exists."""
    windows = _is_windows()
    candidates = (
        [root / "node" / "node.exe", root / "node" / "node"]
        if windows
        else [root / "node" / "node", root / "node" / "bin" / "node"]
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _node_dir_from_home(raw: str) -> Path | None:
    value = str(raw or "").strip()
    if not value:
        return None
    try:
        path = Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.is_file():
        return path.parent
    if not path.is_dir():
        return None
    if not _is_windows() and (path / "bin" / "node").is_file() and not (path / "node").is_file():
        return path / "bin"
    return path


def preferred_node(
    root: Path = ROOT,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Prefer explicit NODE_HOME, then the application-bundled Node binary."""
    source = os.environ if env is None else env
    windows = _is_windows()
    names = ("node.exe", "node") if windows else ("node", "node.exe")
    node_home_dir = _node_dir_from_home(source.get("NODE_HOME", ""))
    if node_home_dir is not None:
        for name in names:
            candidate = node_home_dir / name
            if candidate.is_file():
                return candidate.resolve()
    return bundled_node(root)


def preferred_python(root: Path = ROOT, *, windowed: bool = False) -> Path:
    """Prefer the bundled interpreter; otherwise use the interpreter running the agent."""
    selected = bundled_python(root, windowed=windowed)
    if selected is not None:
        return selected
    current = Path(sys.executable).resolve()
    if windowed and _is_windows():
        sibling = current.with_name("pythonw.exe")
        if sibling.is_file():
            return sibling
    return current


def configure_agent_python_environment(
    env: MutableMapping[str, str] | None = None,
    root: Path = ROOT,
) -> MutableMapping[str, str]:
    """Make every child process spawned by the agent inherit bundled Python and Node first."""
    target = os.environ if env is None else env
    selected = preferred_python(root)
    dirs = [selected.parent]
    scripts = selected.parent / ("Scripts" if _is_windows() else "bin")
    if scripts.is_dir():
        dirs.append(scripts)
    node_home_dir = _node_dir_from_home(target.get("NODE_HOME", ""))
    if node_home_dir is not None:
        dirs.append(node_home_dir)
    node_exe = bundled_node(root)
    if node_exe is not None:
        dirs.append(node_exe.parent)
    deduped_dirs: list[Path] = []
    normalized: set[str] = set()
    for part in dirs:
        key = os.path.normcase(os.path.abspath(str(part)))
        if key in normalized:
            continue
        normalized.add(key)
        deduped_dirs.append(part)
    existing = target.get("PATH", "")
    existing_parts = [part for part in existing.split(os.pathsep) if part]
    tail = [part for part in existing_parts if os.path.normcase(os.path.abspath(part)) not in normalized]
    target["PATH"] = os.pathsep.join([*(str(part) for part in deduped_dirs), *tail])
    target["AGENT_PYTHON_EXE"] = str(selected)
    return target
