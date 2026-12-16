"""Path and content-integrity helpers for declarative plugins."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import uuid
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator


class PluginError(ValueError):
    """Base error for plugin discovery, validation, and state operations."""


class PluginValidationError(PluginError):
    pass


class PluginSecurityError(PluginValidationError):
    pass


class PluginStateError(PluginError):
    pass


_SAFE_NAMESPACE = re.compile(r"[^a-z0-9._-]+")
_SIGNATURE_IGNORED_DIRS = frozenset(
    {".git", ".myagent-runtime", "__pycache__", "node_modules"}
)
# Match log output and common numeric/time-based rotations, never a whole
# directory. A plugin may ship code or configuration under bin/log too.
_RUNTIME_LOG = re.compile(
    r"\.log(?:\.(?:\d+|\d{4}-\d{2}-\d{2}(?:_\d{2}(?:-\d{2}){0,2})?))?(?:\.gz|\.bz2|\.xz)?\Z",
    re.IGNORECASE,
)

# Hot-reload checks ask for a plugin signature on every discovery pass. Reading
# every byte each time costs seconds for asset-heavy plugins (the Remotion tree
# alone is ~126 MB), so reuse a signature while a stat-only fingerprint of the
# tree is unchanged. Bounded LRU persisted to per-user cache so cold starts
# avoid re-reading unchanged plugins.
_SIGNATURE_CACHE_LOCK = threading.Lock()
_SIGNATURE_CACHE: "OrderedDict[str, tuple[str, str]]" = OrderedDict()
_SIGNATURE_CACHE_LIMIT = 64
# Reading every byte of an asset-heavy tree costs tens of seconds (the Remotion
# tree alone is ~126 MB). Above this size the stat-only fingerprint is used as
# the signature instead: it still detects changed names, sizes and mtimes, but
# never blocks a catalog scan on megabytes of I/O.
_SIGNATURE_MAX_DIGEST_BYTES = 32 * 1024 * 1024
_SIGNATURE_CACHE_FILE = "plugin-signatures.json"
_signature_cache_loaded = False

# On Windows (Python < 3.12), NTFS directory junctions are reparse points with
# IO_REPARSE_TAG_MOUNT_POINT; Path.is_symlink() returns False for them even
# though they redirect traversal outside the plugin root. Check reparse tags
# explicitly so junctions cannot bypass plugin root containment while avoiding
# false positives on non-link reparse points (e.g., OneDrive/WOF cloud files).
_LINK_REPARSE_TAGS = frozenset(
    tag
    for tag in (
        getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0),
        getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0),
    )
    if tag
)
_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _to_int64_bytes(value: int) -> bytes:
    clamped = max(_INT64_MIN, min(_INT64_MAX, int(value)))
    return clamped.to_bytes(8, "big", signed=True)


def _is_link_stat(stat_result: os.stat_result) -> bool:
    if stat.S_ISLNK(stat_result.st_mode):
        return True
    if _LINK_REPARSE_TAGS:
        return getattr(stat_result, "st_reparse_tag", 0) in _LINK_REPARSE_TAGS
    return False


def _is_link_entry(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    if not _LINK_REPARSE_TAGS:
        return False
    try:
        return _is_link_stat(entry.stat(follow_symlinks=False))
    except OSError:
        return False


def _is_link_path(path: Path) -> bool:
    if path.is_symlink():
        return True
    if not _LINK_REPARSE_TAGS:
        return False
    try:
        return _is_link_stat(os.lstat(path))
    except OSError:
        return False


def _is_ignored_dir_entry(entry: os.DirEntry[str], *, is_link: bool) -> bool:
    if entry.name not in _SIGNATURE_IGNORED_DIRS:
        return False
    try:
        if entry.is_dir(follow_symlinks=False):
            return True
        if is_link and entry.is_dir(follow_symlinks=True):
            return True
    except OSError:
        return False
    return False


def normalize_namespace(value: object) -> str:
    """Return a stable, filesystem-independent plugin namespace."""

    normalized = _SAFE_NAMESPACE.sub("-", str(value or "").strip().lower())
    normalized = re.sub(r"[-_.]{2,}", "-", normalized).strip("-._")
    if not normalized:
        raise PluginValidationError("Plugin name must contain a letter or number")
    if len(normalized) > 80:
        normalized = normalized[:80].rstrip("-._")
    return normalized


def _lexical_parts(raw_path: object) -> tuple[str, ...]:
    text = str(raw_path or "").strip()
    if not text:
        raise PluginValidationError("Plugin component path cannot be empty")
    if "\x00" in text:
        raise PluginSecurityError("Plugin component path contains a NUL byte")
    # Treat both slash styles as separators, even when tests run off Windows.
    return PurePosixPath(text.replace("\\", "/")).parts


def is_path_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def safe_plugin_path(
    root: Path,
    raw_path: object,
    *,
    must_exist: bool = True,
    expected: str = "any",
) -> Path:
    """Resolve a manifest path and forbid traversal or symlink escape."""

    try:
        root_resolved = root.expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginValidationError(f"Plugin root does not exist: {root}") from exc
    parts = _lexical_parts(raw_path)
    if ".." in parts:
        raise PluginSecurityError(f"Plugin path traversal is forbidden: {raw_path}")
    candidate = Path(str(raw_path)).expanduser()
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    try:
        resolved = candidate.resolve(strict=must_exist)
    except (OSError, RuntimeError) as exc:
        raise PluginValidationError(f"Plugin component does not exist: {raw_path}") from exc
    if not is_path_within(resolved, root_resolved):
        raise PluginSecurityError(
            f"Plugin path escapes its root (including through a symlink): {raw_path}"
        )
    if must_exist and expected == "file" and not resolved.is_file():
        raise PluginValidationError(f"Plugin component must be a file: {raw_path}")
    if must_exist and expected == "dir" and not resolved.is_dir():
        raise PluginValidationError(f"Plugin component must be a directory: {raw_path}")
    return resolved


def iter_safe_plugin_files(
    root: Path, *, boundary_root: Path | None = None
) -> Iterator[Path]:
    """Yield every regular plugin file without following escaping symlinks/junctions.

    Only links and Windows mount points/junctions are resolved. Resolving every
    entry cost ~2 ms per file on Windows (GetFinalPathName), which made a
    1,900-file skill tree take seconds on every scan.

    When ``boundary_root`` is supplied, link targets may reside anywhere within
    ``boundary_root`` (e.g. a plugin root while enumerating its ``skills/``
    subdirectory).
    """

    resolved_root = root.resolve(strict=True)
    resolved_boundary = (
        resolved_root if boundary_root is None else boundary_root.resolve(strict=True)
    )
    if not is_path_within(resolved_root, resolved_boundary):
        raise PluginSecurityError(f"Plugin path escapes its root: {root}")

    pending: list[Path] = [resolved_root]
    while pending:
        current_path = pending.pop()
        try:
            with os.scandir(current_path) as handle:
                entries = sorted(handle, key=lambda item: item.name)
        except OSError:
            continue
        sub_dirs: list[Path] = []
        for entry in entries:
            path = Path(entry.path)
            is_link = _is_link_entry(entry)
            if _is_ignored_dir_entry(entry, is_link=is_link):
                continue
            if is_link:
                try:
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    kind = "directory" if entry.is_dir(follow_symlinks=False) else "file"
                    raise PluginSecurityError(
                        f"Broken plugin {kind} link: {path}"
                    ) from exc
                if not is_path_within(resolved, resolved_boundary):
                    kind = "directory" if resolved.is_dir() else "file"
                    raise PluginSecurityError(
                        f"Plugin {kind} symlink escapes its root: {path}"
                    )
                # Validated directory links/junctions are never descended into,
                # matching followlinks=False semantics.
                if resolved.is_file():
                    yield path
                continue
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                sub_dirs.append(path)
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    yield path
            except OSError:
                continue
        for sub_dir in reversed(sub_dirs):
            pending.append(sub_dir)


def _plugin_tree_fingerprint(
    resolved_root: Path, declared_logs: frozenset[Path] = frozenset()
) -> "tuple[str, int]":
    """Summarise file names, sizes, mtimes and link targets without reading bytes.

    Returns the fingerprint plus the total regular-file bytes it covers, so
    callers can decide whether a full content digest is affordable.
    """

    rows: list[tuple[str, str, str, int, int]] = []
    total_bytes = 0
    pending = [resolved_root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    path = Path(entry.path)
                    relative = path.relative_to(resolved_root).as_posix()
                    # Check links/junctions BEFORE is_dir(follow_symlinks=False):
                    # on Windows Python 3.10 an NTFS junction reports is_dir=True
                    # and is_symlink=False.
                    is_link = _is_link_entry(entry)
                    if _is_ignored_dir_entry(entry, is_link=is_link):
                        continue
                    if is_link:
                        try:
                            resolved = path.resolve(strict=True)
                        except (OSError, RuntimeError) as exc:
                            raise PluginSecurityError(
                                f"Broken plugin symlink: {path}"
                            ) from exc
                        if not is_path_within(resolved, resolved_root):
                            raise PluginSecurityError(
                                f"Plugin symlink escapes its root: {path}"
                            )
                        try:
                            target = os.readlink(path)
                        except OSError:
                            target = resolved.relative_to(resolved_root).as_posix()
                        rows.append((relative, "L", target, 0, 0))
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                        continue
                    if _RUNTIME_LOG.search(entry.name) and path not in declared_logs:
                        continue
                    try:
                        stat_result = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        raise PluginValidationError(
                            f"Cannot read plugin content: {path}"
                        ) from exc
                    size = int(stat_result.st_size)
                    total_bytes += max(0, size)
                    rows.append(
                        (relative, "F", "", size, int(stat_result.st_mtime_ns))
                    )
        except OSError as exc:
            raise PluginValidationError(
                f"Cannot scan plugin content: {current}"
            ) from exc

    digest = hashlib.sha256()
    for relative, kind, target, size, mtime_ns in sorted(rows):
        rel_bytes = relative.encode("utf-8")
        digest.update(kind.encode("ascii"))
        digest.update(len(rel_bytes).to_bytes(8, "big", signed=False))
        digest.update(rel_bytes)
        if kind == "L":
            target_bytes = target.encode("utf-8", errors="surrogateescape")
            digest.update(len(target_bytes).to_bytes(8, "big", signed=False))
            digest.update(target_bytes)
        else:
            digest.update(_to_int64_bytes(size))
            digest.update(_to_int64_bytes(mtime_ns))
    return digest.hexdigest(), total_bytes


def _read_plugin_content_digest(resolved_root: Path, declared_logs: frozenset[Path] = frozenset()) -> str:
    """Hash relative names and bytes; only runs when the tree fingerprint moved."""

    digest = hashlib.sha256()
    links: list[Path] = []
    pending: list[Path] = [resolved_root]
    while pending:
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    child = Path(entry.path)
                    is_link = _is_link_entry(entry)
                    if _is_ignored_dir_entry(entry, is_link=is_link):
                        continue
                    if is_link:
                        try:
                            target = child.resolve(strict=True)
                        except (OSError, RuntimeError) as exc:
                            raise PluginSecurityError(f"Broken plugin symlink: {child}") from exc
                        if not is_path_within(target, resolved_root):
                            raise PluginSecurityError(f"Plugin symlink escapes its root: {child}")
                        links.append(child)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(child)
        except OSError as exc:
            raise PluginValidationError(f"Cannot scan plugin content: {current}") from exc
    for path in sorted(links, key=lambda item: item.as_posix()):
        relative = path.relative_to(resolved_root).as_posix().encode("utf-8")
        try:
            target_bytes = os.readlink(path).encode("utf-8", errors="surrogateescape")
        except OSError as exc:
            raise PluginSecurityError(f"Cannot read plugin symlink: {path}") from exc
        digest.update(b"L")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        digest.update(len(target_bytes).to_bytes(8, "big"))
        digest.update(target_bytes)
    for path in sorted(iter_safe_plugin_files(resolved_root), key=lambda p: p.as_posix()):
        if _RUNTIME_LOG.search(path.name) and path not in declared_logs and not _is_link_path(path):
            continue
        relative = path.relative_to(resolved_root).as_posix().encode("utf-8")
        digest.update(b"F")
        digest.update(len(relative).to_bytes(8, "big"))
        digest.update(relative)
        try:
            with path.open("rb") as handle:
                while True:
                    chunk = handle.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
        except OSError as exc:
            raise PluginValidationError(f"Cannot read plugin content: {path}") from exc
    return digest.hexdigest()


def _signature_cache_path() -> Path | None:
    """Keep the cache in per-user state so a cold start avoids full re-reads."""

    try:
        from plugins.manager import _user_data_root

        return _user_data_root() / "cache" / _SIGNATURE_CACHE_FILE
    except Exception:
        return None


def _evict_signature_cache_locked() -> None:
    """Keep cache bounded; drop vanished directories first to self-heal stale paths."""
    if len(_SIGNATURE_CACHE) <= _SIGNATURE_CACHE_LIMIT:
        return
    stale_keys = [key for key in list(_SIGNATURE_CACHE) if not Path(key).exists()]
    for key in stale_keys:
        _SIGNATURE_CACHE.pop(key, None)
    while len(_SIGNATURE_CACHE) > _SIGNATURE_CACHE_LIMIT:
        _SIGNATURE_CACHE.popitem(last=False)


def _load_signature_cache() -> None:
    global _signature_cache_loaded
    if _signature_cache_loaded:
        return
    _signature_cache_loaded = True
    path = _signature_cache_path()
    if path is None:
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    rows = raw.get("plugins") if isinstance(raw, dict) else None
    if not isinstance(rows, dict):
        return
    for key, row in rows.items():
        if not isinstance(row, dict):
            continue
        fingerprint = row.get("fingerprint")
        signature = row.get("signature")
        if isinstance(fingerprint, str) and isinstance(signature, str):
            _SIGNATURE_CACHE[str(key)] = (fingerprint, signature)
    _evict_signature_cache_locked()


def _save_signature_cache() -> None:
    path = _signature_cache_path()
    if path is None:
        return
    payload = {
        "version": 1,
        "plugins": {
            key: {"fingerprint": value[0], "signature": value[1]}
            for key, value in _SIGNATURE_CACHE.items()
        },
    }
    temporary = path.with_name(
        f"{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        # The cache only saves work; never fail a load because of it.


def clear_signature_cache(root: Path | None = None) -> None:
    """Drop signature cache entries so reloads inspect live files.

    When ``root`` is supplied, only that plugin directory's entry is evicted so
    unrelated asset-heavy plugins keep their cached signatures.
    """

    global _signature_cache_loaded
    with _SIGNATURE_CACHE_LOCK:
        if root is not None:
            _load_signature_cache()
            try:
                resolved = Path(root).expanduser().resolve()
            except OSError:
                resolved = Path(os.path.abspath(Path(root).expanduser()))
            cache_key = os.path.normcase(str(resolved))
            if _SIGNATURE_CACHE.pop(cache_key, None) is not None:
                _save_signature_cache()
            return
        _SIGNATURE_CACHE.clear()
        _signature_cache_loaded = False
        path = _signature_cache_path()
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def error_matches_plugin(
    message: object,
    plugin_id: str,
    plugin_root: Path | None = None,
) -> bool:
    """Return whether a loader/manager error string refers to ``plugin_id``.

    Uses namespace-character boundaries so ``foo`` never matches ``foo-bar`` or
    ``demo.foo``, while still matching manifest errors prefixed by the plugin's
    directory path.
    """

    text = str(message or "")
    if not text:
        return False
    if plugin_root is not None:
        root_str = str(plugin_root).casefold()
        if root_str and root_str in text.casefold():
            return True
    namespace = str(plugin_id or "").strip().lower()
    if not namespace:
        return False
    pattern = rf"(?<![a-z0-9._-]){re.escape(namespace)}(?![a-z0-9._-])"
    return re.search(pattern, text.lower()) is not None


def plugin_content_signature(root: Path, *, declared_files: Iterable[Path] = ()) -> str:
    """Hash relative names and bytes for deterministic hot-reload detection."""

    try:
        resolved_root = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginValidationError(f"Plugin root does not exist: {root}") from exc
    cache_key = os.path.normcase(str(resolved_root))
    # An explicitly declared entrypoint/configuration remains signed even if
    # it has an unusual extension. Link validation also precedes log filtering.
    declared_logs = frozenset(path for path in declared_files if _RUNTIME_LOG.search(path.name))
    fingerprint, content_bytes = _plugin_tree_fingerprint(resolved_root, declared_logs)
    with _SIGNATURE_CACHE_LOCK:
        _load_signature_cache()
        cached = _SIGNATURE_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint:
            _SIGNATURE_CACHE.move_to_end(cache_key)
            return cached[1]
    if content_bytes > _SIGNATURE_MAX_DIGEST_BYTES:
        signature = "stat:" + fingerprint
    else:
        signature = _read_plugin_content_digest(resolved_root, declared_logs)
    with _SIGNATURE_CACHE_LOCK:
        _SIGNATURE_CACHE[cache_key] = (fingerprint, signature)
        _SIGNATURE_CACHE.move_to_end(cache_key)
        _evict_signature_cache_locked()
        _save_signature_cache()
    return signature
