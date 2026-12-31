"""Built-in host service invokers.

These handlers intentionally contain capability-specific behavior, keeping it
out of ``agent_loop.py`` while preserving the host's authorization boundary.
"""
from __future__ import annotations

import asyncio
import json
import queue
from typing import Any, Mapping

from host_tool_registry import HostToolInvocationContext, host_tool_invokers
from human_interaction import HumanInteractionValidationError, ask_user_enabled, wait_for_user_answers
from tool_registry import ToolOutcome
from tool_execution_policy import ToolExecutionPolicy


async def _invoke_ask_user(
    context: HostToolInvocationContext,
    arguments: Mapping[str, Any],
) -> ToolOutcome:
    context.state["_runtime_stage"] = "waiting_user:ask_user"
    try:
        interaction = await wait_for_user_answers(
            context.session_id,
            dict(arguments),
            run_id=context.run_id,
            tool_call_id=context.tool_call_id,
            emit=context.services.get("raw_emit"),
            interrupt_check=context.service("interaction_interrupt_check"),
            react_iter=int(context.state.get("_current_react_iter") or 0),
        )
        status = str(interaction.get("status") or "resolved")
        payload = {
            "status": status,
            "interaction_id": interaction.get("interaction_id"),
            "answers": interaction.get("answers") or [],
        }
        if interaction.get("reason"):
            payload["reason"] = interaction.get("reason")
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if status in {"resolved", "cancelled"}:
            return ToolOutcome.completed(content)
        return ToolOutcome.failed("interaction_failed", status, content=content)
    except HumanInteractionValidationError as exc:
        content = json.dumps(
            {"status": "invalid_request", "error": str(exc)},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return ToolOutcome.failed("invalid_interaction", str(exc), content=content)


async def _invoke_context_manage(
    context: HostToolInvocationContext,
    arguments: Mapping[str, Any],
) -> ToolOutcome:
    mode = str(arguments.get("mode") or "compact").strip().lower()
    await_thread = context.service("await_thread_keepalive")

    if mode == "compact":
        await context.publish(
            {
                "type": "status",
                "content": "【context_manage·compact】正在进行上下文裁剪（可能需数秒，请稍候）…",
            }
        )
        hints: queue.Queue = queue.Queue()

        def hint_sink(item: Any) -> None:
            hints.put(context.service("progress_hint_event")(item))

        state = context.state
        history = context.service("llm_history")
        result = await await_thread(
            lambda: context.service("run_context_policy")(
                history,
                state.get("key_context", ""),
                context.session_id,
                force_user_compact=True,
                hint_sink=hint_sink,
                context_window=int(context.service("context_window")),
                prompt_language=state.get("_prompt_language", "zh-CN"),
                should_stop=context.service("run_interrupt_check"),
            ),
            hints,
            {
                "type": "context_summary_progress",
                "content": "【context_manage·compact】摘要模型仍在生成或等待响应中，请稍候…",
                "ephemeral": True,
            },
        )
        new_history, new_key_context, changed, _, used_summary, new_recap = result
        metadata = {"lifecycle_events": ["PostCompact"]}
        if changed:
            state["llm_history"] = new_history
            state["dialogue"] = context.service("derive_dialogue")(new_history)
            state["key_context"] = new_key_context
            callback = context.services.get("context_changed")
            if callable(callback):
                callback(context.state)
            metadata["control_result"] = {
                "type": "compact",
                "new_llm_history": new_history,
                "new_recap": new_recap,
                "used_llm_summary": used_summary,
            }
        else:
            metadata["control_result"] = {"type": "compact_noop"}
        completion_message = (
            "手动压缩已完成"
            if changed
            else "手动压缩已完成：当前上下文无需进一步裁剪或摘要"
        )
        return ToolOutcome.completed(completion_message, metadata=metadata)

    if mode == "edit_key_context":
        instruction = str(arguments.get("edit_instruction") or "").strip()
        if not instruction:
            return ToolOutcome.failed(
                "missing_edit_instruction",
                "edit_key_context 模式需要提供非空的 edit_instruction。",
                content="edit_key_context 模式需要提供非空的 edit_instruction。",
            )
        hints = queue.Queue()

        def hint_sink(item: Any) -> None:
            hints.put(context.service("progress_hint_event")(item))

        new_key_context, message = await await_thread(
            lambda: context.service("edit_key_context")(
                context.session_id,
                instruction,
                hint_sink=hint_sink,
                current_key_context=context.state.get("key_context", ""),
                prompt_language=context.state.get("_prompt_language", "zh-CN"),
            ),
            hints,
            {
                "type": "key_context_progress",
                "content": "【要点】模型仍在更新要点或等待响应中，请稍候…",
                "ephemeral": True,
            },
        )
        context.state["key_context"] = new_key_context
        context.service("persist_state")(context.state)
        return ToolOutcome.completed(message)

    message = f"无效的 mode：{mode!r}；仅支持 compact、edit_key_context。"
    return ToolOutcome.failed("invalid_context_mode", message, content=message)


async def _invoke_tool_status(
    context: HostToolInvocationContext,
    arguments: Mapping[str, Any],
) -> ToolOutcome:
    """本轮能调用哪些工具。权限按身份逐轮判定，历史里的拒绝不代表现在不可用。"""
    from session_permissions import (
        TRUSTED_ONLY_TOOLS,
        available_tools,
        axes_for,
        tool_decision,
        trusted_tools_allowed,
        turn_level,
    )

    level = turn_level(context.session_id)
    axes = axes_for(level)
    wanted = str(arguments.get("tool") or "").strip()
    payload: dict[str, Any] = {
        "level": level,
        "axes": axes.as_dict(),
        "note": "权限只作用于当前轮；下一轮按新的发言者身份重新判定。",
    }
    if wanted:
        allowed, rule, available = tool_decision(wanted, level)
        payload.update({"tool": wanted, "allowed": allowed, "rule": rule, "available_tools": available})
    else:
        available = available_tools(level)
        payload["available_tools"] = available
    if available == ["*"]:
        payload["unrestricted"] = True
        dir_note = "，仅限会话目录" if axes.directory <= 2 else ""
        if not trusted_tools_allowed(level):
            payload["restricted_tools"] = sorted(TRUSTED_ONLY_TOOLS)
            payload["note"] = (
                f"本轮不受工具名白名单限制（写文件、跑命令都可以{dir_note}；"
                "不含仅机主与白名单可用的宿主管理工具）。"
                "权限只作用于当前轮；下一轮按新的发言者身份重新判定。"
            )
        else:
            payload["note"] = (
                f"本轮不受工具名白名单限制（写文件、跑命令都可以{dir_note}）。"
                "权限只作用于当前轮；下一轮按新的发言者身份重新判定。"
            )
    return ToolOutcome.completed(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


async def _invoke_history_context(
    context: HostToolInvocationContext,
    arguments: Mapping[str, Any],
) -> ToolOutcome:
    """Search/read current or global durable conversation history."""
    from history_context import history_context

    try:
        payload = await asyncio.to_thread(
            history_context,
            context.service("session_manager"),
            context.session_id,
            action=str(arguments.get("action") or "search"),
            scope=str(arguments.get("scope") or "current"),
            query=str(arguments.get("query") or ""),
            ref=str(arguments.get("ref") or ""),
            limit=int(arguments.get("limit") or 10),
            offset=int(arguments.get("offset") or 0),
            max_chars=int(arguments.get("max_chars") or 8_000),
            include_source=bool(arguments.get("include_source", False)),
        )
    except (TypeError, ValueError) as exc:
        message = str(exc)
        return ToolOutcome.failed("invalid_history_context_request", message, content=message)
    return ToolOutcome.completed(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )


def _context_before_hooks(arguments: Mapping[str, Any]) -> tuple[str, ...]:
    if str(arguments.get("mode") or "compact").strip().lower() == "compact":
        return ("PreCompact",)
    return ()


async def _invoke_task(
    context: HostToolInvocationContext,
    arguments: Mapping[str, Any],
) -> ToolOutcome:
    from agent_subagent import run_subagent_task

    try:
        task_args = dict(arguments)
        if (str(task_args.get("action")).strip().lower() == "resume" and context.run_id
                and context.tool_call_id and not task_args.get("client_id")):
            task_args["client_id"] = f"{context.run_id}:{context.tool_call_id}"
        result = await context.service("await_steerable")(
            run_subagent_task(
                tool_args=task_args,
                parent_session_id=context.session_id,
                parent_key_context=context.state.get("key_context", ""),
                emit=context.services.get("raw_emit"),
                parent_run_id=context.run_id,
                parent_change_review_turn_id=str(
                    context.state.get("_change_review_turn_id") or context.run_id or ""
                ),
            ),
            "tool_task",
        )
    except Exception as exc:
        if context.service("should_propagate_exception")(exc):
            raise
        message = f"subagent 执行异常：{exc}"
        return ToolOutcome.failed("subagent_error", message, content=message)
    if isinstance(result, str) and result.startswith("Error:"):
        return ToolOutcome.failed("subagent_error", result, content=result)
    return ToolOutcome.completed(
        result,
        metadata={"lifecycle_events": ["SubagentStop"]},
    )


async def _invoke_tool_search(context, arguments):
    registry = context.service("tool_registry")
    disclosure = registry.disclosure
    if disclosure is None:
        return ToolOutcome.failed("tool_search_inactive", "Tool search is inactive")
    try:
        method = disclosure.search if context.service("tool_name") == "tool_search" else disclosure.describe
        result = method(arguments)
    except ValueError as exc:
        return ToolOutcome.failed("invalid_tool_search", str(exc), content=str(exc))
    return ToolOutcome.completed(json.dumps(result, ensure_ascii=False))


def _invoke_tool_call_unresolved(_context, _arguments):
    # The execution loop must unwrap before hooks and authorization. Calling
    # the invoker directly must never bypass that boundary.
    return ToolOutcome.failed("unresolved_tool_bridge", "tool_call must be resolved by the execution pipeline")


def register_builtin_host_tools() -> None:
    from session_control.model_tools import invoke_manage_scheduled_task, invoke_scheduled_tasks
    for name, invoker, effect in (("scheduled_tasks", invoke_scheduled_tasks, "read"),
                                  ("manage_scheduled_task", invoke_manage_scheduled_task, "workspace_write")):
        if not host_tool_invokers.has(name):
            host_tool_invokers.register(name, invoker, owner="core.schedules", effect=effect,
                policy=ToolExecutionPolicy(effect=effect, parallel_safe=effect == "read",
                                           early_stream_safe=False, interruptibility="safe"))
    if not host_tool_invokers.has("show_user"):
        from user_presentations import invoke_show_user
        host_tool_invokers.register(
            "show_user", invoke_show_user,
            policy=ToolExecutionPolicy(effect="control", early_stream_safe=False, interruptibility="safe"),
        )
    if not host_tool_invokers.has("request_restart"):
        from runtime_lifecycle import invoke_restart
        host_tool_invokers.register(
            "request_restart", invoke_restart,
            policy=ToolExecutionPolicy(effect="control", early_stream_safe=False,
                                       interruptibility="non_interruptible"),
        )
    if not host_tool_invokers.has("reload_plugin"):
        from plugin_hot_reload import invoke_reload_plugin
        host_tool_invokers.register(
            "reload_plugin", invoke_reload_plugin,
            policy=ToolExecutionPolicy(effect="control", early_stream_safe=False,
                                       interruptibility="non_interruptible"),
        )
    for name in ("tool_search", "tool_describe", "tool_call"):
        if not host_tool_invokers.has(name):
            host_tool_invokers.register(
                name,
                _invoke_tool_call_unresolved if name == "tool_call" else _invoke_tool_search,
                owner="core.tool_search",
                policy=ToolExecutionPolicy(
                    effect="control" if name == "tool_call" else "read",
                    parallel_safe=name != "tool_call",
                    early_stream_safe=False,
                    interruptibility="non_interruptible" if name == "tool_call" else "safe",
                ),
            )
    if not host_tool_invokers.has("ask_user"):
        host_tool_invokers.register(
            "ask_user",
            _invoke_ask_user,
            policy=ToolExecutionPolicy(
                effect="control",
                interactive=True,
                early_stream_safe=False,
                interruptibility="cooperative",
            ),
            enabled=ask_user_enabled,
        )
    if not host_tool_invokers.has("context_manage"):
        host_tool_invokers.register(
            "context_manage",
            _invoke_context_manage,
            emit_pending=False,
            before_hooks=_context_before_hooks,
            policy=ToolExecutionPolicy(
                effect="control",
                early_stream_safe=False,
                interruptibility="non_interruptible",
            ),
        )
    if not host_tool_invokers.has("history_context"):
        host_tool_invokers.register(
            "history_context",
            _invoke_history_context,
            policy=ToolExecutionPolicy(
                effect="read",
                parallel_safe=True,
                pressure_limited=True,
                early_stream_safe=True,
                interruptibility="safe",
            ),
        )
    if not host_tool_invokers.has("tool_status"):
        host_tool_invokers.register(
            "tool_status",
            _invoke_tool_status,
            policy=ToolExecutionPolicy(
                effect="read",
                parallel_safe=True,
                early_stream_safe=True,
                interruptibility="safe",
            ),
        )
    if not host_tool_invokers.has("task"):
        host_tool_invokers.register(
            "task",
            _invoke_task,
            before_hooks=lambda _arguments: ("SubagentStart",),
            policy=ToolExecutionPolicy(effect="control", interruptibility="cooperative"),
        )


register_builtin_host_tools()


__all__ = ["register_builtin_host_tools"]
