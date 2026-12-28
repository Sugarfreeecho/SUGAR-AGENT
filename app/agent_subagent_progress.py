"""Read-only, run-scoped progress for task.collect. No model calls or worker waits."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from session_event_bus import live_tool_progress

logger = logging.getLogger(__name__)


def brief(value, limit: int) -> str:
    """Bound a public text field and keep each record on one line."""
    from agent_harness import _redact_runtime_log_text
    from security.store import redact_security_value

    if not isinstance(value, str):
        return ""
    text = " ".join(redact_security_value(_redact_runtime_log_text(value)).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _timestamp(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _current_events(manager, child_id: str, run_id: str, v2: bool) -> list[dict]:
    if v2:
        from runtime_v2 import RuntimeUiProjection

        projection = RuntimeUiProjection(
            manager.sessions_dir, path_resolver=getattr(manager, "_resolve_session_path", None)
        )
        events = projection.read_ui_page(child_id, turns=1, event_budget=120)["events"]
    else:
        events = manager._load_ui_events(child_id)[-120:]
    # Some legacy UI records have no run_id. Only use those after this turn's
    # user boundary. An earlier final must never stand in for a resumed run.
    rows = []
    for event in events:
        if not isinstance(event, dict) or event.get("_subagent_forward"):
            continue
        if event.get("type") == "user":
            rows.clear()
        event_run = event.get("run_id") or event.get("turn_id")
        if run_id and event_run and event_run != run_id:
            continue
        rows.append(event)
    return rows


def _operation(event: dict) -> str:
    name = brief(event.get("tool") or event.get("tool_name") or event.get("name"), 72)
    args = event.get("args") or event.get("tool_args")
    if isinstance(args, dict):
        path = brief(args.get("path") or args.get("file_path") or args.get("target_directory"), 120)
        if path and name:
            return f"{name} {path}"
    return name


def _plan_lines(plan: dict) -> list[str]:
    items = [item for item in plan.get("items") or [] if isinstance(item, dict)]
    if not items:
        return []
    done = sum(item.get("status") == "completed" for item in items)
    lines = [f"任务计划（{done}/{len(items)}）"]
    markers = {"completed": "✓", "in_progress": "●"}
    for item in items[:16]:
        title = brief(item.get("text") or item.get("content"), 120)
        lines.append(f"{markers.get(item.get('status'), '○')} {title}")
    if len(items) > 16:
        lines.append(f"另有 {len(items) - 16} 项")
    return lines


def _plan(manager, child_id: str, started: float, v2: bool) -> dict:
    if not v2:
        return manager.get_todo_plan_snapshot(child_id)
    from runtime_v2 import SessionExtensionStateStore
    from session_todo_extension import TODO_EXTENSION_ID, TODO_NAMESPACE

    row = SessionExtensionStateStore(
        manager.sessions_dir, path_resolver=getattr(manager, "_resolve_session_path", None)
    ).get(child_id, TODO_EXTENSION_ID, TODO_NAMESPACE)
    # The plan is session-scoped and may still belong to the preceding run.
    if started and _timestamp(row.get("updated_at")) < started:
        return {}
    return row.get("value") or {}


def read_progress(manager, child_id: str, meta: dict, *, running: bool, v2: bool) -> tuple[str, str]:
    """Return a bounded progress note and the current turn's final, if present."""
    run_id = str(meta.get("subagent_run_id") or "")
    started = _timestamp(meta.get("subagent_run_started_at"))
    finished = _timestamp(meta.get("subagent_run_finished_at"))
    lines = []
    if started and (running or finished):
        end = datetime.now(timezone.utc).timestamp() if running else finished
        minutes, seconds = divmod(max(0, int(end - started)), 60)
        lines.append(f"运行耗时 {minutes}分{seconds}秒")
    try:
        events = _current_events(manager, child_id, run_id, v2)
    except Exception:
        logger.warning("Could not read subagent progress for %s", child_id, exc_info=True)
        events = []
        lines.append("本轮执行记录暂时不可用。")
    final = next((str(e.get("content") or "").strip() for e in reversed(events)
                  if e.get("type") == "final"), "")
    if not running and final and meta.get("subagent_run_status") == "completed":
        return "\n".join(lines), final

    try:
        lines.extend(_plan_lines(_plan(manager, child_id, started, v2)))
    except Exception:
        logger.warning("Could not read subagent plan for %s", child_id, exc_info=True)

    replies, tools, pending = [], [], {}
    last_error = ""
    for event in events:
        kind = event.get("type")
        if kind == "llm_response":
            reply = brief(event.get("content"), 320)
            if reply and reply != final and (not replies or reply != replies[-1]):
                replies.append(reply)
        elif kind == "tool_call":
            op = _operation(event)
            if op:
                status = event.get("status") or {}
                if isinstance(status, dict) and status.get("ok") is False:
                    reason = brief(status.get("code"), 64) or "失败"
                    op += f"（{reason}）"
                tools.append(op)
        elif kind in {"error", "run_failed"}:
            last_error = brief(event.get("error") or event.get("content"), 240)
        elif kind in {"approval_requested", "tool_approval_required", "interaction_requested"}:
            question = kind == "interaction_requested"
            key = event.get("interaction_id") if question else event.get("approval_id")
            detail = event.get("title") or event.get("tool")
            if question and isinstance(event.get("questions"), list) and event["questions"]:
                first = event["questions"][0]
                if isinstance(first, dict):
                    detail = first.get("question") or first.get("title")
            pending[key] = ("等待用户协助" if question else "等待审批") + " " + brief(detail, 120)
        elif kind in {"approval_cancelled", "approval_expired", "approval_resolved",
                      "interaction_cancelled", "interaction_expired", "interaction_resolved"}:
            pending.pop(event.get("interaction_id") or event.get("approval_id"), None)
    if replies:
        lines.append("最近公开回复\n- " + "\n- ".join(replies[-3:]))
    if running:
        active = {}
        for event in live_tool_progress(child_id, run_id):
            key = event.get("tool_call_id") or event.get("execution_id")
            if event.get("status") in {"completed", "failed", "interrupted", "timed_out", "unknown"}:
                active.pop(key, None)
            elif key not in active:
                op = _operation(event)
                if op:
                    active[key] = op
        if active:
            lines.append("当前操作：" + "、".join(list(active.values())[:5]))
        lines.extend(list(pending.values())[:5])
    if tools:
        lines.append("最近操作：" + "、".join(tools[-5:]))
    if last_error:
        lines.append("最近异常：" + last_error)
    return "\n".join(lines), final
