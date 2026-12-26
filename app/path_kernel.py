"""Single source of truth for path canonicalization, containment, and protected trees."""
from __future__ import annotations

import ntpath
import os
import platform
import posixpath
import re
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import unquote, urlsplit


_TRAILING_WILDCARD_RE = re.compile(r"([\\/])[*?]+[\\/]*$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_DRIVE_SLASH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_SLASH_DRIVE_RE = re.compile(r"^/[A-Za-z]:")
_WINDOWS_RESERVED_NAMES = frozenset({
    "con", "prn", "aux", "nul", "clock$",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_POSIX_SPECIAL_DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/stdin", "/dev/stdout", "/dev/stderr")
_POSIX_PROTECTED_TREES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/var", "/boot", "/system", "/library", "/applications",
)
_STATIC_PROTECTED_TREES = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)", "c:\\programdata", "c:\\$recycle.bin",
    *_POSIX_PROTECTED_TREES,
)
_STATIC_APP_CONTAINER_TREES = (
    "c:\\program files", "c:\\program files (x86)", "c:\\programdata", "/applications",
)


def path_key(path: Path | str) -> str:
    """Case/separator-normalized key suitable for deduplication and containment."""
    return os.path.normpath(os.path.normcase(str(path)))


def realpath_safe(path: Path | str) -> Path:
    """Canonicalize symlinks/junctions/relative segments without failing on missing leaves."""
    return Path(os.path.realpath(str(path))).resolve(strict=False)


def normalize_dir_str(path_str: object) -> str:
    """Resolve and normalize a directory path string for persisted storage."""
    p = Path(str(path_str or "").strip()).expanduser()
    try:
        rp = realpath_safe(p)
    except Exception:
        rp = Path(os.path.abspath(str(p)))
    s = (os.path.normcase(str(rp)) if os.name == "nt" else str(rp)).rstrip("/\\")
    return s or (str(rp.anchor) if rp.anchor else "/")


def prepare_path_literal(raw_in: object) -> str:
    """Clean model-supplied path literals while keeping Windows drive and UNC forms intact."""
    s = str(raw_in or "").strip()
    if not s or (len(s) >= 2 and s[1] == ":") or s.startswith("\\\\"):
        return s
    return re.sub(r"/{2,}", "/", s.replace("\\", "/")).strip()


def file_url_to_local_path(raw: object) -> Optional[str]:
    """Convert a ``file://`` URL to a local/UNC path string, or None if invalid/empty."""
    s = str(raw or "").strip()
    if not s.lower().startswith("file://"):
        return None
    try:
        parsed = urlsplit(s)
        netloc, path = unquote(parsed.netloc or ""), unquote(parsed.path or "")
    except Exception:
        return None
    if netloc and netloc.lower() != "localhost":
        if re.match(r"^[A-Za-z]:$", netloc):
            path = netloc + path
        else:
            return "\\\\" + netloc + path.replace("/", "\\")
    elif _SLASH_DRIVE_RE.match(path):
        path = path[1:]
    return path if (path and path != "/") else None


def is_posix_special_device_path(raw: object) -> bool:
    """Return True for POSIX pseudo-device paths like ``/dev/null``."""
    s = str(raw or "").strip().replace("\\", "/").lower()
    return s.startswith("/") and any(s == p or s.startswith(p + "/") for p in _POSIX_SPECIAL_DEVICES)


def resolve_path(
    raw: object,
    workspace: Path,
    *,
    base: Optional[Path] = None,
    virtual_root: bool = True,
    clean_literal: bool = False,
    git_bash_drive: bool = False,
    platform_name: Optional[str] = None,
) -> Path:
    """Resolve ``raw`` against ``workspace`` (or ``base`` for relative paths) into a canonical Path."""
    text = prepare_path_literal(raw) if clean_literal else str(raw or "").strip()
    effective_base = base if base is not None else workspace
    if not text:
        return realpath_safe(effective_base)
    is_windows = (platform_name if platform_name is not None else platform.system()) == "Windows"
    if virtual_root and text == "/":
        return realpath_safe(workspace)
    if is_windows:
        if _DRIVE_PREFIX_RE.match(text):
            return realpath_safe(Path(text).expanduser())
        if text.startswith("\\\\"):
            return realpath_safe(Path(text))
    if text.startswith("/"):
        if not is_windows:
            return realpath_safe(Path(text).expanduser())
        if _SLASH_DRIVE_RE.match(text):
            return realpath_safe(Path(text[1:]).expanduser())
        if git_bash_drive and len(text) >= 3 and text[1].isalpha() and text[2] == "/":
            return realpath_safe(Path(text))
        if virtual_root:
            rest = text.lstrip("/\\")
            return realpath_safe(workspace / rest if rest else workspace)
        return realpath_safe(Path(text))
    p = Path(text).expanduser()
    return realpath_safe(p if p.is_absolute() else (effective_base / p))


def is_within(path: Path | str, root: Path | str, *, resolve: bool = False) -> bool:
    """Component-aware containment check (case-normalized on Windows, zero syscalls unless resolve=True)."""
    try:
        p = realpath_safe(path) if resolve else Path(path)
        r = realpath_safe(root) if resolve else Path(root)
        norm_r = path_key(r)
        return os.path.commonpath((path_key(p), norm_r)) == norm_r
    except (ValueError, OSError):
        return False


def is_within_any(path: Path | str, roots: Iterable[Path | str], *, resolve: bool = False) -> bool:
    """Return True if ``path`` falls inside any root in ``roots``."""
    p = realpath_safe(path) if resolve else Path(path)
    return any(is_within(p, root, resolve=resolve) for root in roots)


def dedupe_paths(paths: Iterable[Path | str], *, resolve: bool = True) -> list[Path]:
    """Deduplicate paths preserving order (case-insensitive on Windows)."""
    out: list[Path] = []
    seen: set[str] = set()
    for item in paths:
        if item is None:
            continue
        p = Path(item)
        if resolve:
            try:
                p = realpath_safe(p)
            except Exception:
                pass
        key = path_key(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def prune_covered_paths(paths: Iterable[Path | str], *, resolve: bool = False) -> list[Path]:
    """Keep only top-most covering directories, dropping duplicates and covered descendants."""
    unique = dedupe_paths(paths, resolve=resolve)
    if len(unique) <= 1:
        return unique
    pruned: list[Path] = []
    for cand in sorted(unique, key=lambda item: len(path_key(item))):
        if not any(is_within(cand, parent) for parent in pruned):
            pruned.append(cand)
    return pruned


def unsafe_windows_path(path: Path | str) -> bool:
    """Reject Windows device namespaces, NTFS ADS streams, and reserved device names."""
    if os.name != "nt":
        return False
    p = Path(path)
    text = str(p)
    if text.lower().startswith(("\\\\?\\", "\\\\.\\", "\\??\\", "\\globalroot\\")):
        return True
    tail = text[2:] if len(text) >= 2 and text[1] == ":" else text
    if ":" in tail:
        return True
    return any(part.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES for part in p.parts)


def strip_trailing_wildcard_segments(raw: str) -> str:
    """Strip trailing ``/*`` / ``\\*`` wildcard segments while preserving root separators."""
    cleaned = str(raw or "").strip()
    while len(cleaned) > 2:
        match = _TRAILING_WILDCARD_RE.search(cleaned)
        if not match:
            break
        prefix, sep = cleaned[: match.start()], match.group(1)
        cleaned = (prefix + sep) if (not prefix or (len(prefix) == 2 and prefix[1] == ":")) else prefix
    return cleaned


def _norm_tree_path(raw: str, *, posix_only: bool = False) -> str:
    text = strip_trailing_wildcard_segments(raw)
    if not text:
        return ""
    if text.startswith("/"):
        return posixpath.normpath(text).lower().rstrip("/") or "/"
    if not posix_only and _DRIVE_SLASH_RE.match(text):
        norm = ntpath.normpath(text.replace("/", "\\")).lower()
        return norm.rstrip("\\") or norm
    return ""


def _tree_contains(target: str, root: str, sep: str, *, strict: bool = False) -> bool:
    if not target or not root:
        return False
    if target == root:
        return not strict
    return target.startswith(root if root.endswith(sep) else root + sep)


def _collect_env_trees(base: tuple[str, ...], env_vars: tuple[str, ...], *, include_recycle: bool = False) -> tuple[str, ...]:
    trees = list(base)
    for var in env_vars:
        val = str(os.environ.get(var) or "").strip()
        if val:
            norm = ntpath.normpath(val.replace("/", "\\")).lower().rstrip("\\")
            if norm and norm not in trees:
                trees.append(norm)
    if include_recycle:
        sys_drive = str(os.environ.get("SystemDrive") or "").strip().lower().rstrip("\\/")
        if sys_drive and f"{sys_drive}\\$recycle.bin" not in trees:
            trees.append(f"{sys_drive}\\$recycle.bin")
    return tuple(trees)


def _normalize_safe_delete_roots(safe_roots: Iterable[Path | str] | None) -> tuple[list[str], list[str]]:
    posix_roots: list[str] = []
    native_roots: list[str] = []
    for root in safe_roots or ():
        if root is None:
            continue
        is_posix_on_win = os.name == "nt" and (
            (isinstance(root, Path) and not root.drive) or (not isinstance(root, Path) and str(root).strip().startswith("/"))
        )
        if is_posix_on_win:
            raw_p = root.as_posix() if isinstance(root, Path) else str(root).strip()
            norm_p = _norm_tree_path(raw_p, posix_only=True)
            if norm_p and norm_p not in posix_roots:
                posix_roots.append(norm_p)
            continue
        raw_root = str(root).strip()
        if not raw_root:
            continue
        try:
            norm_n = _norm_tree_path(str(realpath_safe(raw_root)))
        except Exception:
            continue
        if norm_n and norm_n not in native_roots:
            native_roots.append(norm_n)
        if norm_n.startswith("/") and norm_n not in posix_roots:
            posix_roots.append(norm_n)
    return posix_roots, native_roots


def _is_exempt_nested_workspace_child(
    target_norm: str, matched_tree: str, safe_roots: list[str], sep: str, app_containers: tuple[str, ...],
) -> bool:
    if matched_tree not in app_containers:
        return False
    tree_prefix = matched_tree + sep
    for root in safe_roots:
        if root.startswith(tree_prefix):
            parts = [p for p in root[len(tree_prefix):].split(sep) if p]
            if len(parts) >= 2 and _tree_contains(target_norm, root, sep, strict=True):
                return True
    return False


def targets_hit_protected_delete_tree(
    targets: Iterable[str], *, safe_roots: Iterable[Path | str] | None = None,
) -> bool:
    """Return True if any deletion target hits a filesystem root, home root, or OS tree."""
    target_list = [str(item).strip() for item in targets if str(item or "").strip()]
    if not target_list:
        return False
    protected = _collect_env_trees(
        _STATIC_PROTECTED_TREES, ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"), include_recycle=True
    )
    containers = _collect_env_trees(_STATIC_APP_CONTAINER_TREES, ("ProgramFiles", "ProgramFiles(x86)", "ProgramData"))
    posix_safe, native_safe = _normalize_safe_delete_roots(safe_roots)
    try:
        home = Path.home().resolve()
    except Exception:
        home = None

    for text in target_list:
        cleaned = strip_trailing_wildcard_segments(text)
        if text in {"/", "\\", "/*", "\\*"} or cleaned in {"/", "\\", "/*", "\\*"}:
            return True
        posix_norm = _norm_tree_path(text, posix_only=True)
        if posix_norm:
            if posix_norm == "/":
                return True
            for tree in _POSIX_PROTECTED_TREES:
                if _tree_contains(posix_norm, tree, "/") and not _is_exempt_nested_workspace_child(
                    posix_norm, tree, posix_safe, "/", containers
                ):
                    return True
        try:
            candidate = Path(cleaned).resolve()
        except Exception:
            continue
        if candidate.parent == candidate or (home is not None and candidate in (home, home.parent)):
            return True
        norm_native = _norm_tree_path(str(candidate))
        if not norm_native:
            continue
        for tree in protected:
            sep = "/" if tree.startswith("/") else "\\"
            roots = posix_safe if sep == "/" else native_safe
            if _tree_contains(norm_native, tree, sep) and not _is_exempt_nested_workspace_child(
                norm_native, tree, roots, sep, containers
            ):
                return True
    return False
