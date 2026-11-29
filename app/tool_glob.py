"""Scandir traversal for a leading recursive glob, with pathlib fallbacks."""
from __future__ import annotations

import errno
import fnmatch
import math
import os
import stat
import time
from pathlib import Path
from typing import Iterable, Optional, Set

from tool_cancel import current_cancel_event

# Dependency, VCS and cache trees are pruned by default.  A code search must
# never walk node_modules: pnpm links packages with directory junctions, and
# some peer-dependency pairs form real cycles (browserslist <->
# update-browserslist-db), so following those links never terminates.
PRUNED_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn",
    "node_modules", "bower_components", "jspm_packages",
    ".venv", "venv", "virtualenv",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
})

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_LINK_REPARSE_TAGS = frozenset({
    getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C),
    getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003),
})


class GlobScanStopped(Exception):
    """Raised when a glob hits its entry budget, deadline or cancellation."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _env_flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _scan_budget() -> int:
    try:
        return max(1, int(os.getenv("GLOB_MAX_SCAN_ENTRIES", "200000")))
    except ValueError:
        return 200000


def _scan_timeout() -> float:
    try:
        value = float(os.getenv("GLOB_TIMEOUT_SEC", "60"))
    except ValueError:
        return 60.0
    return value if math.isfinite(value) and value > 0 else 60.0


def _is_link_like(entry: os.DirEntry) -> bool:
    """True for symlinks and Windows junctions/mount points.

    ``DirEntry.is_dir(follow_symlinks=False)`` reports ``True`` for NTFS
    junctions on CPython 3.10, so it cannot be used to stop recursive descent.
    When ``st_reparse_tag`` is present, only link tags (symlinks and
    junctions/mount points) are skipped so OneDrive/Cloud Files, ProjFS and
    WOF directories remain searchable.
    """
    try:
        if entry.is_symlink():
            return True
        st = entry.stat(follow_symlinks=False)
        attributes = getattr(st, "st_file_attributes", 0)
        if not (attributes & _REPARSE_POINT):
            return False
        reparse_tag = getattr(st, "st_reparse_tag", 0)
        if reparse_tag:
            return reparse_tag in _LINK_REPARSE_TAGS
        return True
    except OSError:
        return True


def _has_wildcard(part: str) -> bool:
    return any(ch in part for ch in "*?[")


def recursive_glob(
    root: Path,
    pattern: str,
    *,
    max_entries: Optional[int] = None,
    timeout_sec: Optional[float] = None,
    cancel_event=None,
    prune_dirs: Optional[Iterable[str]] = None,
):
    """Return a bounded scandir iterator for patterns containing ``**``.

    Returns ``None`` for non-recursive patterns (without ``**``) or patterns
    containing ``..`` / absolute roots so callers can fall back to pathlib.
    TempOutput is always pruned, dependency/VCS/cache trees are pruned unless
    ``GLOB_INCLUDE_IGNORED=1`` or explicitly named in the pattern, and
    directory links/junctions are never followed during recursive ``**`` walks.
    """
    path_pattern = Path(pattern)
    parts = path_pattern.parts
    if (not parts or "**" not in parts or ".." in parts
            or path_pattern.is_absolute()):
        return None
    directory_only = pattern.endswith(("/", os.sep))

    pruned = {name.lower() for name in (PRUNED_DIR_NAMES if prune_dirs is None else prune_dirs)}
    if _env_flag("GLOB_INCLUDE_IGNORED"):
        pruned = set()
    else:
        explicit_literals = {
            part.lower() for part in parts
            if part != "**" and not _has_wildcard(part)
        }
        pruned.difference_update(explicit_literals)

    budget = max_entries if max_entries and max_entries > 0 else _scan_budget()
    timeout = (
        timeout_sec
        if timeout_sec is not None and math.isfinite(timeout_sec) and timeout_sec > 0
        else _scan_timeout()
    )
    cancel = cancel_event if cancel_event is not None else current_cancel_event()
    deadline = time.monotonic() + timeout
    scanned = 0

    def check_stop() -> None:
        if cancel is not None and cancel.is_set():
            raise GlobScanStopped("cancelled")
        if time.monotonic() >= deadline:
            raise GlobScanStopped("timeout")
        if scanned >= budget:
            raise GlobScanStopped("entries")

    def _is_pruned_entry(entry: os.DirEntry, lower_name: str) -> bool:
        if lower_name == "tempoutput":
            return True
        if lower_name not in pruned:
            return False
        try:
            return entry.is_dir(follow_symlinks=False) or entry.is_symlink()
        except OSError:
            return True

    def entries_at(directory: Path):
        nonlocal scanned
        check_stop()
        entries = []
        try:
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    lower_name = entry.name.lower()
                    if _is_pruned_entry(entry, lower_name):
                        continue
                    entries.append(entry)
                    scanned += 1
                    if scanned > budget:
                        raise GlobScanStopped("entries")
                    if (scanned & 0x3FF) == 0:
                        if cancel is not None and cancel.is_set():
                            raise GlobScanStopped("cancelled")
                        if time.monotonic() >= deadline:
                            raise GlobScanStopped("timeout")
        except OSError as exc:
            if _ignorable(exc):
                return []
            raise
        return entries

    star_idx = parts.index("**")
    prefix = parts[:star_idx]
    literal_prefix = all(not _has_wildcard(part) for part in prefix)
    if literal_prefix:
        if any(part.lower() == "tempoutput" for part in prefix):
            def empty():
                check_stop()
                return
                yield  # pragma: no cover

            return empty()
        start_root = root.joinpath(*prefix) if prefix else root
        active_parts = parts[star_idx:]
    else:
        start_root = root
        active_parts = parts

    def _start_root_ready() -> bool:
        check_stop()
        if not literal_prefix or not prefix:
            return True
        try:
            return start_root.is_dir()
        except OSError as exc:
            if _ignorable(exc):
                return False
            raise

    # Fast single-pass path for ``**/suffix`` (and ``literal/prefix/**/suffix``).
    if (active_parts[0] == "**" and len(active_parts) >= 2
            and "**" not in active_parts[1:]):
        suffix = active_parts[1:]
        matchers = [re_match(part) for part in suffix]

        def select(directory: Path, entries, position: int):
            final = position == len(suffix) - 1
            for entry in entries:
                if not matchers[position](os.path.normcase(entry.name)):
                    continue
                try:
                    if final:
                        literal = not _has_wildcard(suffix[position])
                        if (not directory_only or entry.is_dir()) and (
                            not literal or not _is_link_like(entry) or (directory / entry.name).exists()
                        ):
                            yield directory / entry.name
                    elif entry.is_dir():
                        child = directory / entry.name
                        yield from select(child, entries_at(child), position + 1)
                except OSError as exc:
                    if not _ignorable(exc):
                        raise

        def walk():
            if not _start_root_ready():
                return
            stack = [start_root]
            while stack:
                directory = stack.pop()
                entries = entries_at(directory)
                yield from select(directory, entries, 0)
                children = []
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False) and not _is_link_like(entry):
                            children.append(directory / entry.name)
                    except OSError as exc:
                        if not _ignorable(exc):
                            raise
                stack.extend(reversed(children))

        return walk()

    # General bounded path for bare ``**``, wildcard prefixes (``a/*/**/*.ts``),
    # and multi-``**`` patterns (``**/src/**/*.ts``).
    collapsed = []
    for part in active_parts:
        if part == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(part)
    general_parts = tuple(collapsed)
    general_matchers = [None if part == "**" else re_match(part) for part in general_parts]
    dedupe: Optional[Set[Path]] = set() if general_parts.count("**") > 1 else None

    def emit_match(path: Path):
        if dedupe is not None:
            if path in dedupe:
                return
            dedupe.add(path)
        yield path

    def walk_dirs(base: Path):
        stack = [base]
        while stack:
            directory = stack.pop()
            entries = entries_at(directory)
            yield directory, entries
            children = []
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False) and not _is_link_like(entry):
                        children.append(directory / entry.name)
                except OSError as exc:
                    if not _ignorable(exc):
                        raise
            stack.extend(reversed(children))

    def match_entries(directory: Path, entries, position: int):
        part = general_parts[position]
        matcher = general_matchers[position]
        final = position == len(general_parts) - 1
        literal = not _has_wildcard(part)
        for entry in entries:
            if not matcher(os.path.normcase(entry.name)):
                continue
            try:
                child = directory / entry.name
                if final:
                    if (not directory_only or entry.is_dir()) and (
                        not literal or not _is_link_like(entry) or child.exists()
                    ):
                        yield from emit_match(child)
                elif general_parts[position + 1] == "**":
                    if entry.is_dir(follow_symlinks=False) and not _is_link_like(entry):
                        yield from match_from(child, position + 1)
                elif entry.is_dir():
                    yield from match_entries(child, entries_at(child), position + 1)
            except OSError as exc:
                if not _ignorable(exc):
                    raise

    def match_from(directory: Path, position: int):
        if position >= len(general_parts):
            yield from emit_match(directory)
            return
        if general_parts[position] == "**":
            if position == len(general_parts) - 1:
                for sub_dir, _entries in walk_dirs(directory):
                    yield from emit_match(sub_dir)
                return
            for sub_dir, entries in walk_dirs(directory):
                yield from match_entries(sub_dir, entries, position + 1)
            return
        yield from match_entries(directory, entries_at(directory), position)

    def walk_general():
        if not _start_root_ready():
            return
        yield from match_from(start_root, 0)

    return walk_general()


def re_match(pattern):
    import re

    return re.compile(fnmatch.translate(os.path.normcase(pattern))).match


def _ignorable(exc):
    # Do not turn unexpected disk failures into an apparently empty result.
    return (isinstance(exc, PermissionError)
            or exc.errno in {errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP}
            or getattr(exc, 'winerror', None) in {21, 123, 1921})
