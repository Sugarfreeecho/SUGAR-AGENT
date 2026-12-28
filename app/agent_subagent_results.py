"""
agent_subagent_results — subagent 结果/通知的共享格式。
"""

from __future__ import annotations

from typing import Any, Dict
from functools import wraps
from threading import RLock


_pending_results_lock = RLock()


def pending_results_transaction(method):
    """Serialize pending-result updates from parent and background worker loops."""
    @wraps(method)
    def locked(*args, **kwargs):
        with _pending_results_lock:
            return method(*args, **kwargs)
    return locked


TERMINAL_SUBAGENT_STATUSES = frozenset({"completed", "failed", "interrupted"})


def format_pending_subagent_notification(item: Dict[str, Any]) -> str:
    """将 pending_subagent_results.json 的一行格式化为父 Agent 可读通知。"""
    if not isinstance(item, dict):
        return ""
    status = str(item.get("status") or "").strip()
    if status not in TERMINAL_SUBAGENT_STATUSES:
        return ""
    aid = str(item.get("agent_id") or "")
    desc = str(item.get("description") or "")
    result = str(item.get("result") or "").strip()
    error = str(item.get("error") or "").strip()
    body = result or (f"Error: {error}" if error else "")
    if not body:
        return ""
    label = {"completed": "已完成", "failed": "失败", "interrupted": "已中断"}[status]
    if item.get("subagent_type") == "best-of-n-runner":
        header = f"多方案任务 {aid}（{desc}）· {label}"
    else:
        header = f"Subagent {aid}（{desc}）· {label} · 相关工作可用 resume 继续"
    lines = [f"- {header}", body[:4000]]
    if error and error not in lines[-1]:
        lines.append(f"原因：{error[:400]}")
    output_file = str(item.get("output_file") or "").strip()
    if output_file:
        lines.append(f"Output file: {output_file}")
    return "\n".join(lines)
