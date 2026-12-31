"""Small searchable projections of direct task ownership. Never an authorization source."""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

from agent_subagent_progress import brief
from session_permissions import get_turn_actor, turn_identity

_MAX_RESOURCES = 12
_PRIVATE = re.compile(
    r"(?i)(?:^|[/_.-])(?:config(?:uration)?|settings|logs?|cache|temp|tmp|secrets?|credentials?|"
    r"passwords?|passwd|cookies?|session[-_]?tokens?|tokens?|auth|api[-_]?keys?|private[-_]?keys?|"
    r"id_rsa|id_ed25519|node_modules|__pycache__|venv|dist|build|coverage|target|env)(?:$|[/_.-])"
    r"|\.(?:pem|key|pfx|p12|der|keystore|log|ini|cfg|lock|pyc|sqlite3?|db|bak|swp|tmp|temp|part|crdownload)$"
)
_SECRET = re.compile(
    r"(?i)(?:bearer\s+|(?:password|passwd|token|secret|credential|api[-_]?key|cookie|密码|密钥|令牌)"
    r"\s*[:=：]|\bsk-[a-z0-9_-]{10,}|-----BEGIN .*KEY|https?://[^/\s]+@)"
)


def summary(text, size=140):
    if not isinstance(text, str):
        return ""
    text = text[:2048]
    if _SECRET.search(text):
        return ""
    return brief(text, size)


def _resource(root, raw, kind):
    """Only keep relative labels. Never open a file or authorize a new path."""
    if not isinstance(raw, str) or not 0 < len(raw) <= 512 or any(c in raw for c in "\r\n\0?#:"):
        return None
    try:
        base = Path(root).resolve()
        path = Path(raw.strip())
        if path.is_absolute():
            path = path.relative_to(base)
        label = path.as_posix()
        if (not path.name or not path.suffix or len(label) > 160 or _PRIVATE.search(label)
                or _SECRET.search(label) or any(p.startswith((".", "~")) for p in path.parts)):
            return None
        # Reject escapes, including symlinks. A label does not grant access.
        target = base / path
        if target.resolve() != target or not target.is_file():
            return None
        return {"kind": kind, "path": label}
    except (OSError, ValueError, RuntimeError):
        return None


def resources(root, paths, kind):
    if not root or not isinstance(paths, (list, tuple)):
        return []
    return [item for raw in paths[:64] if (item := _resource(root, raw, kind))]


def merge_resources(old, new):
    priority = {"file": 0, "reference": 1, "deliverable": 2}
    items = {}
    for row in [*(old if isinstance(old, list) else []), *new]:
        if not isinstance(row, dict) or row.get("kind") not in priority or not isinstance(row.get("path"), str):
            continue
        path = row["path"]
        prev = items.pop(path, None)
        items[path] = prev if prev and priority[prev["kind"]] > priority[row["kind"]] else row
    return sorted(items.values(), key=lambda r: priority[r["kind"]])[-_MAX_RESOURCES:]


def deliverables(root, response):
    # Links in the final answer and named outputs, not every inline source citation.
    text = str(response or "")[:16000]
    paths = re.findall(r"\]\(<?([^<>\n)]+)>?\)", text)
    for line in text.splitlines():
        if re.search(r"交付|生成|保存|写入|导出|产物|附件|可下载|deliverable|generated|saved|exported|output", line, re.I):
            paths.extend(re.findall(r"[\x60\"“]([^\x60\"”]+)[\x60\"”]", line))
            paths.extend(re.findall(r"(?:^|[\s:：])([^\s\x60\"<>()[\]，。:：]+[.]\w{1,10})(?=$|[\s，。])", line))
    return resources(root, paths, "deliverable")


def record_changes(manager, state, root, result, written=()):
    """Use confirmed effects already captured by the tool pipeline, never tool arguments."""
    if not isinstance(result, dict) or result.get("tool_failed") or result.get("background_execution"):
        return
    if (result.get("tool_status") or {}).get("ok") is False:
        return
    changes = result.get("file_changes") or (result.get("ui") or {}).get("changes") or []
    paths = list(written) or [c["path"] for c in changes if isinstance(c, dict) and c.get("path")
                              and (c.get("operation") or c.get("kind")) in {
                                  "created", "modified", "create", "modify", "add", "update"}]
    if paths:
        rows = resources(root, paths, "file")
        if rows:
            manager.patch_subagent_metadata(state["session_id"], {"subagent_resources": rows},
                                            expected_run=state["_runtime_v2_run_id"])


@lru_cache(maxsize=2048)
def _read_entry(path, signature):
    # One snapshot per atomic file revision. Do not retain configs, messages or grants.
    from agent_harness import _parse_metadata_json_raw

    row = _parse_metadata_json_raw(path.read_text(encoding="utf-8"))
    if not isinstance(row, dict):
        return {}
    return {k: row[k] for k in (
        "parent_session_id", "is_subagent", "archived", "deleted", "best_of_run_id", "name",
        "subagent_description", "subagent_goal", "subagent_work", "subagent_progress",
        "subagent_result_summary", "subagent_resources", "subagent_project", "updated_at",
        "subagent_type", "readonly_strict", "subagent_actor", "subagent_run_actor",
        "subagent_run_manual", "subagent_run_status", "interrupt_requested", "model_profile_id",
        "work_dir", "subagent_binding",
    ) if k in row}


def read_entry(path):
    st = path.stat()
    return _read_entry(path, (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size))


def reusable(meta, running):
    if any(meta.get(k) for k in ("archived", "deleted", "best_of_run_id", "subagent_run_manual", "interrupt_requested")):
        return False
    return running or meta.get("subagent_run_status") in (None, "", "completed", "failed", "idle")


def directory(children, parent_id, running_check, *, query="", page=1, page_size=10, candidates=False):
    terms = query.casefold().split()
    rows = []
    for child in children:
        cid, meta = child["id"], child["meta"]
        if meta.get("deleted"):
            continue
        running = running_check(cid)
        direct = meta["parent_session_id"] == parent_id
        available = direct and reusable(meta, running)
        if candidates and not available:
            continue
        status = "running" if running else meta.get("subagent_run_status") or "idle"
        title = summary(meta.get("subagent_description") or meta.get("name"), 80)
        goal = summary(meta.get("subagent_goal"), 100) or title
        work = summary(meta.get("subagent_work"))
        recent = summary(meta.get("subagent_progress") if running else meta.get("subagent_result_summary"))
        project = summary(meta.get("subagent_project") or Path(meta.get("work_dir") or "").name, 64)
        labels = [summary(r.get("path"), 160) for r in meta.get("subagent_resources") or [] if isinstance(r, dict)]
        kind = "readonly" if meta.get("readonly_strict") else meta.get("subagent_type") or "generalPurpose"
        search = " ".join([cid, title, goal, work, recent, project, kind, status, *labels]).casefold()
        if not all(t in search for t in terms):
            continue
        if terms:
            labels.sort(key=lambda name: any(t in name.casefold() for t in terms))
        label = ("运行中 · resume" if running else "空闲 · resume") if available else (
            "仅展示嵌套任务" if not direct else "仅查看")
        heading = f"{title} / {goal}" if title and title != goal else goal
        line = f"- {cid} · {kind} · {label} · {status} · {heading}"
        for title, value in (("当前", work if work != goal else ""), ("进展" if running else "结果", recent),
                             ("项目", project), ("资源", brief("、".join(reversed(labels[-3:])), 220))):
            if value:
                line += f" · {title} {value}"
        updated = str(meta.get("updated_at") or "")
        if updated:
            line += f" · {updated[:19]}"
        rows.append((available, running, updated, cid, line))
    if not rows:
        return ""
    rows.sort(reverse=True)
    offset = (page - 1) * page_size
    title = "当前可复用的子代理" if candidates else "Subagent 状态"
    lines = [f"{title}（共 {len(rows)} 个，第 {page} 页，每页 {page_size} 个）"]
    lines.extend(r[-1] for r in rows[offset:offset + page_size])
    if offset + page_size < len(rows):
        lines.append(f"下一页用 status，沿用 query 和 page_size，page={page + 1}。")
    return "\n".join(lines)


# One marker per actual parent run. No prompts, results, or directory contents in this cache.
_seen = OrderedDict()
_seen_lock = threading.Lock()


def consulted(parent, actor, run_id, *, mark=False):
    if not run_id:
        return False
    key = parent, turn_identity(actor), run_id
    with _seen_lock:
        previous = key in _seen
        if mark:
            _seen[key] = True
            _seen.move_to_end(key)
            if len(_seen) > 4096:
                _seen.popitem(last=False)
        return previous


def actor_scope(session_id, actor=None):
    identity = turn_identity(get_turn_actor(session_id) if actor is None else actor)
    if not identity:
        return ""
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def has_task_call(calls):
    for call in calls or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function")
        args = call.get("args")
        if call.get("name") == "task" or isinstance(fn, dict) and fn.get("name") == "task":
            return True
        if call.get("name") == "tool_call" and isinstance(args, dict) and args.get("name") == "task":
            return True
    return False


def local_owner(actor):
    return turn_identity(actor) == ("owner", "", "", "", "")


def visible_history(rows, session_id, actor=None, *, state=None):
    """Only the run's visibility settings, never hidden messages, travel with the run."""
    actor = get_turn_actor(session_id) if actor is None else actor
    scope = actor_scope(session_id, actor)
    for _, row in _visible_rows(rows, scope, local_owner(actor), state):
        yield row


def history_options(state):
    view = state.get("_subagent_history_view")
    if view is None:
        return {}
    return {"history_view": lambda rows: _visible_rows(rows, *view)}


def _visible_rows(rows, scope, local, state=None):
    """Yield source positions too, so reconciliation can keep omitted rows intact."""
    hidden = False
    allowed_calls = set()
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind in {"user", "human"}:
            hidden = False
            allowed_calls.clear()
        metadata = row.get("metadata")
        tag = metadata.get("subagent_scope") if isinstance(metadata, dict) else None
        content = row.get("content")
        if tag and tag == scope and row.get("tool_calls"):
            allowed_calls.update(c.get("id") for c in row["tool_calls"] if isinstance(c, dict) and c.get("id"))
        if kind == "tool" and row.get("tool_call_id") in allowed_calls:
            tag = scope
        if kind in {"assistant", "system"} and tag and tag == scope:
            hidden = False
        if tag is not None or has_task_call(row.get("tool_calls")) or (
                kind in {"tool", "system"} and isinstance(content, str) and (
                    content.startswith(("[后台子代理更新]", "[子代理目录]", "Subagent 状态（"))
                    or "当前可复用的子代理（" in content)):
            if (not scope or tag != scope) and not (tag is None and local):
                if state is not None:
                    state["_subagent_history_view"] = (scope, local)
                if kind == "tool" and not hidden:
                    yield index, {"type": "tool", "tool_call_id": row.get("tool_call_id", ""),
                                  "content": "使用 status 查询当前身份的任务。"}
                hidden = True
                continue
            if state is not None:
                state["_subagent_summary_scope"] = scope
        if not hidden:
            yield index, row
