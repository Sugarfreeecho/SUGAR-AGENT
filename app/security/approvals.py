"""全仓唯一的工具审批裁决与列表服务（Single Source of Truth）。

WebUI、控制面 RPC（approval.resolve / approval.list）、浏览器扩展与 IM 插件统一经由此处：
1. 校验持久化审批记录（摘要绑定、force_approval 限制、终态幂等）；
2. 无活跃等待协程时核对 ExecutionJournal 决定重启恢复或取消孤儿审批；
3. 先落盘安全授权（grants 票据 / 长期规则 / 持久化授权目录），再唤醒等待协程；
4. 广播 approval_resolved / approval_cancelled 事件。
"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from typing import Any, Optional

VALID_DECISIONS = frozenset({
    "allow_once",
    "allow_session",
    "allow_always",
    "allow_external_workspace",
    "allow_external_workspace_once",
    "deny",
})


@dataclass
class ApprovalResolutionOutcome:
    ok: bool
    approval: dict[str, Any]
    recovered: bool = False
    recovery_scheduled: bool = False
    cancelled: bool = False
    error: str = ""
    status_code: int = 200

    def as_http_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": self.ok, "approval": self.approval}
        if self.error:
            payload["error"] = self.error
        if not self.cancelled:
            payload["recovered"] = self.recovered
            payload["recovery_scheduled"] = self.recovery_scheduled
        return payload


def normalize_approval_decision(*, decision: Any = "", approve: Any = None, always: bool = False, scope: str = "") -> str:
    raw = str(decision or "").strip().lower().replace("-", "_")
    if raw in VALID_DECISIONS:
        return raw
    if raw in {"reject", "cancel"}:
        return "deny"
    if raw in {"approve", "allow"} or approve is not None:
        if raw not in {"approve", "allow"} and not bool(approve):
            return "deny"
        scope_low = str(scope or "").strip().lower()
        if always or scope_low == "always":
            return "allow_always"
        return "allow_session" if scope_low == "session" else "allow_once"
    return raw


def list_pending_approvals(session_id: str | None = None) -> list[dict[str, Any]]:
    from tool_approval_gate import list_pending_approvals as _list_gate

    return _list_gate(session_id)


def _host_attr(name: str):
    return getattr(sys.modules.get("webui"), name, None)


async def _publish_approval_event(session_id: str, event: dict[str, Any]) -> None:
    publish = _host_attr("publish_session_event")
    if publish is None:
        try:
            from session_event_bus import publish_session_event as publish
        except Exception:
            return
    try:
        out = publish(session_id, event)
        if asyncio.iscoroutine(out) or hasattr(out, "__await__"):
            await out
    except Exception:
        pass


def _apply_security_grants(session_id: str, record: dict[str, Any], decision_value: str) -> None:
    if decision_value in {"allow_external_workspace", "allow_external_workspace_once"}:
        if decision_value != "allow_external_workspace":
            return
        req_dirs = list(record.get("required_dirs") or [])
        if req_dirs:
            from session_authorized_dirs import add_authorized_dir

            for rd in req_dirs:
                add_authorized_dir(session_id, rd)
        else:
            from security import update_security_settings

            update_security_settings(allow_external_workspace_ops=True)
        return

    if decision_value not in {"allow_once", "allow_session", "allow_always"}:
        return

    from security import add_approval_grant, add_permission_rule

    rule_action = str(record.get("rule_action") or "").strip()
    rule_pattern = str(record.get("rule_pattern") or "").strip()
    if decision_value == "allow_always" and rule_action and rule_pattern:
        add_permission_rule(behavior="allow", action=rule_action, pattern=rule_pattern, source="user", session_id=session_id)
        return

    security_digest = str(record.get("security_request_digest") or "").strip()
    grant_digest = (
        str(record.get("security_grant_digest") or "").strip() if decision_value == "allow_session" else ""
    ) or security_digest
    if grant_digest:
        add_approval_grant(session_id, grant_digest, decision_value)


async def resolve_approval(
    session_id: str,
    approval_id: str,
    *,
    decision: Any = "",
    approve: Any = None,
    always: bool = False,
    scope: str = "",
    resolver: Optional[dict[str, Any]] = None,
    rejection_reason: str = "",
    expected_request_digest: str = "",
) -> ApprovalResolutionOutcome:
    from human_interaction import (
        HumanInteractionConflict,
        HumanInteractionNotFound,
        HumanInteractionValidationError,
        get_human_interaction_service,
    )
    from tool_approval_gate import (
        has_live_approval_waiter,
        resolve_tool_approval,
        resolve_tool_approval_decision,
    )

    sid, aid = str(session_id or "").strip(), str(approval_id or "").strip()
    if not sid or not aid:
        raise HumanInteractionValidationError("session_id and approval_id are required")

    normalized_decision = normalize_approval_decision(decision=decision, approve=approve, always=always, scope=scope)
    if normalized_decision not in VALID_DECISIONS:
        raise HumanInteractionValidationError(
            "decision must be allow_once, allow_session, allow_always, "
            "allow_external_workspace, allow_external_workspace_once, or deny"
        )
    reason = str(rejection_reason or "").strip() if normalized_decision == "deny" else ""

    live_waiter = has_live_approval_waiter(sid, aid)
    service = get_human_interaction_service()
    ephemeral_only = False
    if hasattr(service, "get"):
        try:
            await asyncio.to_thread(service.get, sid, aid, kind="approval")
        except HumanInteractionNotFound:
            ephemeral_only = True

    if ephemeral_only:
        if not live_waiter:
            raise HumanInteractionNotFound("approval not found")
        matched = (
            resolve_tool_approval_decision(sid, aid, normalized_decision)
            if normalized_decision in {"allow_external_workspace", "allow_external_workspace_once"}
            else resolve_tool_approval(sid, aid, normalized_decision != "deny", reason)
        )
        if not matched:
            raise HumanInteractionNotFound("approval is no longer pending")
        ephemeral = {"session_id": sid, "approval_id": aid, "decision": normalized_decision, "status": "resolved", "rejection_reason": reason}
        await _publish_approval_event(sid, {"type": "approval_resolved", **ephemeral})
        return ApprovalResolutionOutcome(ok=True, approval=ephemeral)

    recovered_execution: Optional[dict[str, Any]] = None
    original_record: Optional[dict[str, Any]] = None
    append_recovered = _host_attr("_append_recovered_approval_result")
    trigger_recovery = _host_attr("_schedule_human_interaction_recovery")

    if not live_waiter:
        from runtime_v2.execution_journal import ExecutionJournal

        has_local_worker = _host_attr("_has_local_worker_activity")
        if has_local_worker is not None and has_local_worker(sid):
            raise HumanInteractionConflict("会话正在执行，请等待当前执行结束后恢复审批。")
        foreign_owner_fn = _host_attr("_foreign_live_run_owner")
        if foreign_owner_fn is not None:
            foreign_owner = await asyncio.to_thread(foreign_owner_fn, sid)
            if foreign_owner is not None:
                msg_fn = _host_attr("_foreign_owner_conflict_message")
                raise HumanInteractionConflict(msg_fn(foreign_owner) if msg_fn else "会话正由其他进程执行。")

        original_record = await asyncio.to_thread(service.verified_approval_request, sid, aid)
        if expected_request_digest and str(expected_request_digest) != str(original_record.get("request_digest") or ""):
            raise HumanInteractionConflict("请求内容已变化，请刷新卡片后重试")
        recovery = await asyncio.to_thread(
            ExecutionJournal(service.mirror.event_log.root, service.mirror.event_log._path_resolver).read, sid
        )
        recovered_execution = next(
            (row for row in recovery["execution_records"] if row.get("execution_id") == original_record.get("execution_id")),
            None,
        )
        if recovered_execution and (
            recovered_execution.get("executed")
            or recovered_execution.get("status") not in {"waiting_approval", "waiting_execution", "interrupted"}
            or not isinstance(recovered_execution.get("args"), dict)
        ):
            raise HumanInteractionConflict("原操作已执行或执行状态无法确认，不能自动重复执行。")
        if recovered_execution and original_record.get("status") != "pending":
            if original_record.get("status") != "resolved":
                raise HumanInteractionConflict("该审批已经取消或过期，请重新发起操作。")
            appended = await asyncio.to_thread(append_recovered, original_record, recovered_execution) if append_recovered else False
            scheduled = bool(trigger_recovery(sid)) if appended and trigger_recovery else False
            return ApprovalResolutionOutcome(ok=True, approval=original_record, recovered=True, recovery_scheduled=scheduled)

        if recovered_execution is None:
            cancelled = await asyncio.to_thread(
                service.cancel, sid, aid, kind="approval", reason="原执行已结束，审批未执行；请让 Agent 重新发起该操作。"
            )
            await _publish_approval_event(sid, {"type": "approval_cancelled", **cancelled})
            return ApprovalResolutionOutcome(
                ok=False,
                approval=cancelled,
                cancelled=True,
                status_code=409,
                error="原执行已结束，不能继续执行旧审批；请让 Agent 重新发起。",
            )

    resolve_kwargs: dict[str, Any] = {"resolver": dict(resolver or {"channel": "core"})}
    digest_to_check = str(expected_request_digest or "").strip() or (
        str(original_record.get("request_digest") or "").strip() if original_record is not None else ""
    )
    if digest_to_check:
        resolve_kwargs["expected_request_digest"] = digest_to_check
    if normalized_decision == "deny":
        resolve_kwargs["rejection_reason"] = reason

    record = await asyncio.to_thread(service.resolve_approval, sid, aid, normalized_decision, **resolve_kwargs)
    decision_value = str(record.get("decision") or "")
    if not str(record.get("security_request_digest") or "").strip():
        raise ValueError("approval is not bound to a security request")

    await asyncio.to_thread(_apply_security_grants, sid, record, decision_value)

    if live_waiter:
        if decision_value in {"allow_external_workspace", "allow_external_workspace_once"}:
            resolve_tool_approval_decision(sid, aid, decision_value)
        elif decision_value in {"allow_once", "allow_session", "allow_always"}:
            resolve_tool_approval(sid, aid, True)
        else:
            resolve_tool_approval(sid, aid, False, str(record.get("rejection_reason") or ""))

    await _publish_approval_event(sid, {"type": "approval_resolved", **record})
    recovery_scheduled = False
    if recovered_execution is not None:
        appended = await asyncio.to_thread(append_recovered, record, recovered_execution) if append_recovered else False
        if appended and trigger_recovery:
            recovery_scheduled = bool(trigger_recovery(sid))
    return ApprovalResolutionOutcome(ok=True, approval=record, recovered=recovered_execution is not None, recovery_scheduled=recovery_scheduled)


__all__ = ["ApprovalResolutionOutcome", "VALID_DECISIONS", "list_pending_approvals", "normalize_approval_decision", "resolve_approval"]
