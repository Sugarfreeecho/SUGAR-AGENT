from __future__ import annotations
import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import List

from path_kernel import (
    dedupe_paths,
    is_within as _is_within,
    is_within_any,
    normalize_dir_str as _normalize_dir,
    prune_covered_paths,
)

_tool_directories: ContextVar[tuple[str, list[Path]] | None] = ContextVar("tool_authorized_directories", default=None)


@contextmanager
def tool_directory_authorization_scope(session_id: str):
    """One tool invocation, including its directory and operation approvals."""
    scoped = (session_id, [])
    token = _tool_directories.set(scoped)
    try:
        yield
    finally:
        scoped[1].clear()  # Also expire contexts copied into child tasks/threads.
        _tool_directories.reset(token)


def authorize_dir_for_current_tool(session_id: str, directory: str) -> None:
    active = _tool_directories.get()
    if active is None or active[0] != session_id:
        raise RuntimeError("One-time directory authorization requires an active tool scope")
    path = Path(directory).resolve()
    if path not in active[1]:
        active[1].append(path)

def _get_work_dir(session_id: str = "", metadata: dict | None = None) -> Path:
    try:
        from agent_harness import session_work_dir
        return session_work_dir(session_id, metadata).resolve()
    except Exception:
        return Path.cwd().resolve()

def _is_path_authorized(canonical: Path, authorized: List[Path]) -> bool:
    try:
        cp = canonical.resolve()
    except Exception:
        cp = canonical
    resolved_roots: List[Path] = []
    for auth in authorized:
        try:
            resolved_roots.append(Path(auth).resolve())
        except Exception:
            continue
    return is_within_any(cp, resolved_roots)

def _get_persisted_authorized_dirs(session_id: str, workspace: Path | None = None) -> List[Path]:
    ws = workspace or _get_work_dir(session_id)
    sid = str(session_id or "").strip()
    if not sid:
        return [ws.resolve()]
    meta = None
    try:
        from agent_harness import session_manager
        meta = session_manager._load_metadata(sid)
        if isinstance(meta, dict):
            raw_list = meta.get("authorized_dirs")
            if isinstance(raw_list, list) and raw_list:
                out = dedupe_paths([ws, *(str(item or "").strip() for item in raw_list if str(item or "").strip())])
                if out:
                    return out
    except Exception:
        pass
    # 会话自带工作目录时用它兜底（老会话没有该字段，行为完全不变）。
    try:
        from agent_harness import session_work_dir

        if isinstance(meta, dict) and str(meta.get("work_dir") or "").strip():
            return [session_work_dir(sid, meta).resolve()]
    except Exception:
        pass
    return [ws.resolve()]


def get_authorized_dirs_for_session(session_id: str, workspace: Path | None = None) -> List[Path]:
    directories = _get_persisted_authorized_dirs(session_id, workspace)
    active = _tool_directories.get()
    if active is not None and active[0] == session_id:
        directories = list(dict.fromkeys([*directories, *active[1]]))
    return directories

def is_path_authorized_for_session(canonical: Path, session_id: str, workspace: Path | None = None) -> bool:
    auth = get_authorized_dirs_for_session(session_id, workspace)
    return _is_path_authorized(canonical, auth)

def compute_required_authorization_dirs(paths: List[Path], session_id: str, workspace: Path | None = None) -> List[Path]:
    ws = workspace or _get_work_dir(session_id)
    auth = get_authorized_dirs_for_session(session_id, ws)
    required: List[Path] = []
    seen = set()
    for p in paths or []:
        try:
            cp = Path(p).resolve() if isinstance(p, Path) else Path(str(p)).resolve()
        except Exception:
            cp = Path(str(p))
        if _is_path_authorized(cp, auth):
            continue
        req: Path
        try:
            if cp.is_file():
                req = cp.parent.resolve()
            elif cp.is_dir():
                req = cp.resolve()
            else:
                if cp.suffix:
                    req = cp.parent.resolve()
                else:
                    req = cp.resolve()
        except Exception:
            req = cp.parent if cp.suffix else cp
        try:
            req = req.resolve()
        except Exception:
            pass
        norm = str(req).lower() if os.name=="nt" else str(req)
        if norm in seen:
            continue
        seen.add(norm)
        required.append(req)
    return prune_covered_paths(required)

def add_authorized_dir(session_id: str, dir_path: str | Path) -> List[Path]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    try:
        raw = Path(str(dir_path)).resolve()
    except Exception:
        raw = Path(str(dir_path))
    norm_str = _normalize_dir(str(raw))
    try:
        from agent_harness import session_manager
        with session_manager._session_metadata_lock(sid):
            meta = session_manager._load_metadata_unlocked(sid)
            if not isinstance(meta, dict):
                meta = {}
            existing = meta.get("authorized_dirs")
            if not isinstance(existing, list):
                ws = _get_work_dir(sid, meta)
                existing = [str(ws.resolve())]
            pruned = [
                _normalize_dir(p)
                for p in prune_covered_paths([*(_normalize_dir(item) for item in existing), norm_str])
            ]
            meta["authorized_dirs"] = pruned
            meta["updated_at"] = __import__("datetime").datetime.now().isoformat()
            session_manager._save_metadata_unlocked(sid, meta)
            return [Path(p) for p in pruned]
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning("add_authorized_dir failed %s: %s", sid, e)
        return get_authorized_dirs_for_session(sid)
    return get_authorized_dirs_for_session(sid)

def ensure_session_authorized_dirs(session_id: str) -> List[Path]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    try:
        from agent_harness import session_manager
        with session_manager._session_metadata_lock(sid):
            meta = session_manager._load_metadata_unlocked(sid)
            if not isinstance(meta, dict):
                meta = {}
            if not isinstance(meta.get("authorized_dirs"), list) or not meta.get("authorized_dirs"):
                ws = _get_work_dir(sid, meta)
                meta["authorized_dirs"] = [str(ws.resolve())]
                meta["updated_at"] = __import__("datetime").datetime.now().isoformat()
                session_manager._save_metadata_unlocked(sid, meta)
                return [ws.resolve()]
            return [Path(p) for p in meta["authorized_dirs"]]
    except Exception:
        return get_authorized_dirs_for_session(sid)
