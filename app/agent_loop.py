"""
agent_loop — ReAct 主循环与 SSE 事件源。

流程（单轮用户消息）
------------------
1. `astream_events` 构建 state，顺序执行 `react_node` → `validate_final` → `finish`。
2. `react_node`：在 token 阈值内循环调用 `chat.completions`（带 tools），解析正文/思考/ tool_calls；
   按策略执行工具，结果写回 `llm_history`；通过 `emit` 将 `llm_reasoning`（先）/ `llm_response` / `tool_call` 等推入队列。
3. `validate_final`：验证事件（PASS）；`finish`：落盘、生成 `final` 事件。
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import time
import asyncio
import gc
import uuid
import runtime_files
import log_safety
import threading
from collections import Counter
from agent_fact_commit import run_fact_commit
from ui_process_timing import UiProcessTiming
import inspect
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import TypedDict, List, Dict, Any, AsyncGenerator, Awaitable, Callable, Mapping, Optional, Tuple
from agent_local_timing import flush_local_operation_summary, local_operation, local_step, mark_local

from agent_harness import (
    EXECUTOR_TEMPERATURE,
    EXECUTOR_EXTRA_BODY,
    MAX_OUTPUT_TOKENS,
    load_prompt_template,
    session_manager,
    logger,
    MAX_REACT_ITER,
    SUBAGENT_MAX_REACT_ITER,
    _serialize_message,
    _message_to_dict,
    _dict_to_message,
    _masked_model_label,
    setup_logging,
    normalize_prompt_language,
    prompt_template_revision,
    executor_http_client,
    key_context_body_for_system_prompt,
    session_plan_store,
    CONTEXT_WINDOW,
    CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES,
    REPEAT_DETECTION_THRESHOLD_SUMMARY,
    REPEAT_DETECTION_THRESHOLD_ERROR,
    apply_final_dedup_to_messages,
    derive_dialogue_from_assistant_history,
    LOG_TRUNCATE_KEEP_CHARS,
    LLM_CONTEXT_TRUNCATE_KEEP_CHARS,
    truncate_head_tail,
    truncate_tool_result_for_llm,
    MAX_PARALLEL_TOOLS,
    executor_one_shot_complete,
    strip_reasoning_for_api_request,
    resolve_executor_config_for_session,
    apply_model_concurrency_for_session_run,
    release_session_model_concurrency_lease,
    executor_config_generation,
    resolve_executor_candidates_for_session,
    executor_runtime_snapshot_for_session,
    EXECUTOR_REASONING_EFFORT,
    UserMessage,
    AssistantMessage,
    SystemMessage,
    ToolMessage,
    COMPACT_TRUNCATED_BOUNDARY_SYSTEM_EXACT,
    WORK_DIR,
    PROJECT_ROOT,
    session_work_root,
    session_work_root_raw,
    session_work_dir,
    LocalNetworkUnavailableError,
    LocalDnsUnavailableError,
    machine_network_available,
    local_dns_available,
    is_dns_resolution_error,
    _is_network_connectivity_error,
    _redact_runtime_log_text,
)
from agent_memory import (
    auto_length_strategy_status_line,
    compress_tail_fallback,
    run_context_policy,
    run_edit_key_context_instruction,
)
from agent_openai import (
    AssistantTurn,
    chat_completion,
    compact_responses_history,
    extract_usage_dict,
    parse_assistant_message,
    run_chat_completion_stream_worker,
)
from llm import LLMRequestContext, LLMRequestPurpose, merge_streamed_tool_name
from llm.types import response_status_code, safe_response_text
from model_profiles import extract_context_window_from_error
from tool_registry import (
    REMOVED_TOOL_ERRORS,
    DuplicateToolError,
    ToolInvocationKind,
    ToolOutcome,
    ToolOutcomeKind,
    ToolRegistry,
    ToolRegistryError,
)
from host_tool_registry import HostToolInvocationContext, host_tool_invokers
from tool_result_status import _tool_result_status, legacy_tool_outcome, tool_outcome_status
import tool_search
import tool_cancel
from stream_event_bridge import StreamEventBridge
from tool_execution_policy import (
    ToolExecutionPolicy,
    builtin_tool_policy,
    plugin_tool_policy,
)
import builtin_host_tools  # noqa: F401  # registers built-in host capabilities
from agent_reasoning import build_assistant_additional_kwargs
from agent_tools import (
    tools,
    get_skills_catalog,
    skills_catalog_generation,
    OPENAI_TOOL_DEFINITIONS,
    _compose_shell_command,
    AGENT_DEFAULT_WRITE_FILENAME,
    delete_file,
    safe_work_path,
    run_shell_runtime_context,
    tool_model_media_context,
    redact_sensitive_tool_obj,
    redact_sensitive_tool_text,
    tool_work_dir_override,
)
from agent_tokenizer import (
    estimate_calculated_input_tokens_for_messages,
    estimate_full_input_tokens_for_messages,
    estimate_full_input_tokens_for_llm_history,
    estimate_hybrid_input_tokens_for_llm_history,
    record_prompt_tokens_for_messages,
    inject_missing_tool_messages,
    messages_for_openai_turns,
    build_env_static,
    build_static_system_segments,
    build_context_breakdown,
)
import agent_mcp
import background_tools
import cpu_pressure
import execution_metrics
from runtime_observability import capture_workspace_state, diff_workspace_states
from agent_subagent_events import should_persist_ui_event, persist_execution_event
from agent_subagent_directory import actor_scope, has_task_call, history_options, local_owner, visible_history
from workflow_extensions import activate_bundled_workflow_callbacks, session_workflows
from workspace_media_snapshots import snapshot_workspace_images


LLM_FULL_CALL_TRACE = log_safety.MODE == "full" and str(
    os.getenv("LLM_FULL_CALL_TRACE", "0")
).strip().lower() in {
    "1", "true", "yes", "on",
}
from session_event_bus import close_session_stream, prune_session_ephemeral, publish_session_event
from tool_approval_gate import (
    ApprovalPersistenceError,
    new_approval_id,
    wait_tool_ui_approval_after_emit,
)
from runtime_power import AgentRunPowerGuard, RuntimeResume
from security import (
    DecisionOutcome,
    PermissionMode,
    SecurityDecision,
    add_approval_grant,
    always_ask_for,
    authorize_request,
    authorize_tool,
    classify_hook,
    execution_scope,
    forced_approval_for,
    session_permission_mode,
)
from security.reviewer import review_request


# Dispatcher handle and the monotonic time it was resolved. ``_workflow_callbacks``
# takes ``_ACTIVATION_LOCK`` on every call and sits in the per-round hot path. The
# registry only changes when plugins are reloaded or a callback is (un)registered,
# so a short-lived handle is correct and removes activation work from nearly every
# round. Callback-body costs are measured separately below.
#
# ``invalidate_bundled_workflow_callbacks`` mutates this same registry in place, so
# a cached reference stays valid across a plugin reload -- it simply has fewer
# owners until the TTL expires and re-activation runs. Two seconds bounds that
# window without putting the lock back on the hot path.
_WORKFLOW_CALLBACKS_CACHE: Optional[Any] = None
_WORKFLOW_CALLBACKS_CACHE_AT = 0.0
_WORKFLOW_CALLBACKS_TTL_SEC = 2.0


def _workflow_callbacks():
    global _WORKFLOW_CALLBACKS_CACHE, _WORKFLOW_CALLBACKS_CACHE_AT
    now = time.monotonic()
    cached = _WORKFLOW_CALLBACKS_CACHE
    if cached is not None and (now - _WORKFLOW_CALLBACKS_CACHE_AT) < _WORKFLOW_CALLBACKS_TTL_SEC:
        return cached
    import sys

    activate_bundled_workflow_callbacks(sys.modules[__name__])
    _WORKFLOW_CALLBACKS_CACHE = session_workflows
    _WORKFLOW_CALLBACKS_CACHE_AT = now
    return _WORKFLOW_CALLBACKS_CACHE

EXECUTOR_STREAM = os.getenv("EXECUTOR_STREAM", "true").lower() in ("1", "true", "yes")
NETWORK_RECONNECT_MAX_ATTEMPTS = max(0, int(os.getenv("NETWORK_RECONNECT_MAX_ATTEMPTS", "5")))
LOCAL_NETWORK_POLL_SECONDS = max(1.0, float(os.getenv("LOCAL_NETWORK_POLL_SECONDS", "5")))
TITLE_GENERATION_TIMEOUT_SEC = max(1.0, float(os.getenv("TITLE_GENERATION_TIMEOUT_SEC", "30")))
TITLE_GENERATION_WORKERS = max(1, min(4, int(os.getenv("TITLE_GENERATION_WORKERS", "2"))))
CONTEXT_POLICY_IDLE_TIMEOUT_SEC = max(
    1.0, float(os.getenv("CONTEXT_POLICY_IDLE_TIMEOUT_SEC", "30"))
)
STREAM_WORKER_ABORT_TIMEOUT_SEC = max(
    0.1, float(os.getenv("STREAM_WORKER_ABORT_TIMEOUT_SEC", "5"))
)
STREAM_WORKER_IDLE_TIMEOUT_SEC = max(
    1.0, float(os.getenv("STREAM_WORKER_IDLE_TIMEOUT_SEC", "180"))
)
def _parse_read_tool_timeout_sec(raw: Optional[str], default: float = 300.0) -> float:
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return max(1.0, value)


_SYNCED_READ_TOOL_TIMEOUT_SEC = _parse_read_tool_timeout_sec(
    os.getenv("READ_TOOL_TIMEOUT_SEC")
)
READ_TOOL_TIMEOUT_SEC = _SYNCED_READ_TOOL_TIMEOUT_SEC


def refresh_read_tool_timeout_from_env() -> float:
    """Sync READ_TOOL_TIMEOUT_SEC from os.environ after WebUI /api/env saves."""
    global READ_TOOL_TIMEOUT_SEC, _SYNCED_READ_TOOL_TIMEOUT_SEC
    value = _parse_read_tool_timeout_sec(os.getenv("READ_TOOL_TIMEOUT_SEC"))
    _SYNCED_READ_TOOL_TIMEOUT_SEC = value
    READ_TOOL_TIMEOUT_SEC = value
    return value


def _read_tool_timeout_sec() -> float:
    # Honor explicit in-process overrides (e.g. unit tests monkeypatching
    # READ_TOOL_TIMEOUT_SEC), while picking up .env updates saved via /api/env
    # without requiring a process restart.
    if READ_TOOL_TIMEOUT_SEC != _SYNCED_READ_TOOL_TIMEOUT_SEC:
        try:
            override = float(READ_TOOL_TIMEOUT_SEC)
            if math.isfinite(override) and override > 0:
                return override
        except (TypeError, ValueError):
            pass
    return _parse_read_tool_timeout_sec(os.getenv("READ_TOOL_TIMEOUT_SEC"))
execution_metrics.configure(
    session_manager.sessions_dir,
    path_resolver=session_manager._resolve_session_path,
)


def _llm_runtime_policy(emit: Optional[Callable[[Dict[str, Any]], Any]]) -> Dict[str, Any]:
    """Choose one LLM request's output mode from process-wide pressure."""
    pressure = cpu_pressure.snapshot()
    # Severe pressure suppresses per-delta UI work, but transport remains
    # streaming so first-token hedge and loser cancellation still work.
    use_stream = bool(EXECUTOR_STREAM and (emit or pressure.degraded))
    emit_deltas = bool(use_stream and emit and not pressure.degraded)
    if pressure.degraded:
        reason = pressure.reason or "cpu_pressure"
    elif not EXECUTOR_STREAM:
        reason = "stream_disabled"
    elif not emit:
        reason = "no_event_sink"
    else:
        reason = ""
    return {
        "use_stream": use_stream,
        "emit_deltas": emit_deltas,
        "output_mode": (
            "stream" if emit_deltas else ("buffered_stream" if use_stream else "non_stream")
        ),
        "reason": reason,
        "cpu_pressure_mode": pressure.mode,
        "cpu_percent": pressure.cpu_percent,
        "cpu_average_percent": pressure.cpu_average_percent,
        "memory_percent": pressure.memory_percent,
        "available_memory_gb": pressure.available_memory_gb,
        "process_cpu_percent": pressure.process_cpu_percent,
        "event_loop_lag_ms": pressure.event_loop_lag_ms,
        "pressure_trigger": pressure.trigger,
        "pressure_snapshot": pressure,
    }


def _cpu_pressure_metrics_text(pressure: Any) -> str:
    parts: List[str] = []
    cpu_average = getattr(pressure, "cpu_average_percent", None)
    cpu_current = getattr(pressure, "cpu_percent", None)
    if cpu_average is not None:
        parts.append(f"CPU 滑动均值 {float(cpu_average):.1f}%")
    elif cpu_current is not None:
        parts.append(f"CPU {float(cpu_current):.1f}%")
    memory = getattr(pressure, "memory_percent", None)
    if memory is not None:
        parts.append(f"内存 {float(memory):.1f}%")
    process_cpu = getattr(pressure, "process_cpu_percent", None)
    if process_cpu is not None:
        parts.append(f"Agent CPU {float(process_cpu):.1f}%")
    loop_lag = getattr(pressure, "event_loop_lag_ms", None)
    if loop_lag is not None:
        parts.append(f"事件循环延迟 {float(loop_lag):.0f}ms")
    return "，".join(parts) or "指标暂不可用"


def _cpu_pressure_transition_event(
    previous_mode: Optional[str],
    pressure: Any,
) -> Optional[Dict[str, Any]]:
    """Build a durable process-log entry whenever the pressure level changes."""
    mode = str(getattr(pressure, "mode", "normal") or "normal")
    # Accept snapshots produced by the previous binary during a hot reload.
    if mode == "degraded":
        mode = "severe"
    if previous_mode == "degraded":
        previous_mode = "severe"
    if mode == previous_mode or (previous_mode is None and mode == "normal"):
        return None

    metrics = _cpu_pressure_metrics_text(pressure)
    if mode == "severe":
        content = (
            f"系统进入严重压力状态（{metrics}），已切换为整段输出，"
            "并限制本地资源型工具并发。"
        )
    elif mode == "busy":
        content = (
            f"系统进入繁忙状态（{metrics}），继续逐 token 流式输出，"
            "并保持低开销合并与延迟写入优化。"
        )
    else:
        content = f"系统负载已恢复（{metrics}），已还原逐 token 流式输出和正常本地并发。"

    return {
        "type": "status",
        "status_kind": "cpu_pressure",
        "cpu_pressure_mode": mode,
        "cpu_percent": getattr(pressure, "cpu_percent", None),
        "cpu_average_percent": getattr(pressure, "cpu_average_percent", None),
        "memory_percent": getattr(pressure, "memory_percent", None),
        "process_cpu_percent": getattr(pressure, "process_cpu_percent", None),
        "event_loop_lag_ms": getattr(pressure, "event_loop_lag_ms", None),
        "pressure_trigger": getattr(pressure, "trigger", ""),
        "content": content,
    }
try:
    import runtime_observability

    runtime_observability.configure(
        session_manager.sessions_dir,
        path_resolver=session_manager._resolve_session_path,
    )
except Exception:
    pass

_STEER_LOCK = threading.Lock()
_STEER_QUEUES: Dict[str, List[Dict[str, Any]]] = {}
_STEER_RUN_LOCK = threading.Lock()
_STEER_FENCE_REGISTRATION_LOCKS: Dict[str, threading.RLock] = {}
_ACTIVE_STEER_RUNS: Dict[str, Any] = {}
_CONTEXT_POLICY_LOCKS_LOCK = threading.Lock()
_CONTEXT_POLICY_LOCKS: Dict[str, threading.Lock] = {}
_STEER_QUEUE_SIGNATURES: Dict[str, Tuple[int, int]] = {}
_STEER_TERMINAL_RETENTION = max(16, int(os.getenv("MYAGENT_STEER_TERMINAL_RETENTION", "128")))

_TITLE_GENERATION_QUEUE: queue.Queue = queue.Queue()
_TITLE_GENERATION_LOCK = threading.Lock()
_TITLE_GENERATION_PENDING: set[str] = set()
_TITLE_GENERATION_WORKERS_STARTED = False

_STEER_PENDING_STATES = {"queued", "claimed", "interrupting", "restarting", "deferred"}
_STEER_CLAIMABLE_STATES = {"queued", "interrupting"}
_STEER_TERMINAL_STATES = {"consumed", "cancelled", "failed"}
_STEER_MODES = {"interrupt", "append"}


def _default_steer_mode() -> str:
    mode = str(os.getenv("MYAGENT_STEER_MODE", "append") or "append").strip().lower()
    return mode if mode in _STEER_MODES else "append"


_USER_STEER_MODEL_TAG = "[补充]"
_NON_USER_STEER_SOURCES = frozenset({
    "parent_agent",
    "subagent",
    "model_switch",
    "internal",
    "system",
    "automation",
})


def _should_tag_user_steer(
    source: Any = "",
    *,
    client_id: Any = "",
    operation_id: Any = "",
) -> bool:
    """Whether an in-turn steer comes from a user/IM channel (not internal/parent control)."""
    normalized_source = _normalize_run_source(source)
    if normalized_source in _NON_USER_STEER_SOURCES:
        return False
    for identifier in (client_id, operation_id):
        if str(identifier or "").strip().startswith("model-switch-"):
            return False
    return True


def _prepend_user_steer_tag_to_text(text: str) -> str:
    raw = str(text or "")
    if not raw.strip():
        return _USER_STEER_MODEL_TAG
    if raw.lstrip().startswith(_USER_STEER_MODEL_TAG):
        return raw
    return f"{_USER_STEER_MODEL_TAG} {raw}"


def _prepend_user_steer_tag(content: Any) -> Any:
    """Prepend ``[补充] `` to model-facing user steer content without mutating inputs."""
    if isinstance(content, str):
        return _prepend_user_steer_tag_to_text(content)
    if isinstance(content, list):
        from attachments.im import InlineImage

        updated = list(content)
        for index, block in enumerate(updated):
            if (
                isinstance(block, dict)
                and not isinstance(block, InlineImage)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                updated[index] = {
                    **block,
                    "text": _prepend_user_steer_tag_to_text(block["text"]),
                }
                return updated
        return [{"type": "text", "text": _USER_STEER_MODEL_TAG}, *updated]
    return content


def _hook_decision_reason(result: Any, fallback: str) -> str:
    for item in getattr(result, "results", ()) or ():
        reason = str(getattr(item, "reason", "") or getattr(item, "error", "")).strip()
        if reason:
            return reason
    messages = list(getattr(result, "user_messages", ()) or ())
    return str(messages[0]).strip() if messages else fallback


def _tool_review_text(value: Any) -> str:
    """Normalize conversation values for the security review context."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, dict)):
        try:
            return json.dumps(value, ensure_ascii=False, default=str).strip()
        except Exception:
            pass
    return str(value or "").strip()


def _capture_tool_review_assistant_context(
    state: Dict[str, Any],
    reasoning: Any,
    response: Any,
) -> None:
    rows = state.setdefault("_tool_review_assistant_context", [])
    reasoning_text = _tool_review_text(reasoning)
    response_text = _tool_review_text(response)
    if reasoning_text:
        rows.append({"kind": "reasoning", "content": reasoning_text})
    if response_text:
        rows.append({"kind": "response", "content": response_text})


def _capture_tool_review_user_followup(state: Dict[str, Any], content: Any) -> None:
    text = _tool_review_text(content)
    if text:
        state.setdefault("_tool_review_user_followups", []).append(text)


def _tool_review_conversation_from_events(session_id: str) -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return {}
    try:
        event_log = _runtime_v2_react_history_ops().event_log
        read_tail_window = getattr(event_log, "read_tail_window", None)
        if callable(read_tail_window):
            events, reached_start = read_tail_window(
                sid,
                max_bytes=4 * 1024 * 1024,
                max_events=4000,
            )
            user_types = {"message_user", "user_turn_committed", "model_user"}
            if not reached_start and not any(
                str(getattr(event, "type", "") or "").strip() in user_types
                for event in events
            ):
                events = list(event_log.iter_events(sid))
        else:
            events = list(event_log.iter_events(sid))
    except Exception:
        logger.debug(
            "Could not reconstruct tool-review conversation for session=%s",
            sid,
            exc_info=True,
        )
        return {}

    visible_user_event_types = {"message_user", "user_turn_committed"}
    user_event_types = {*visible_user_event_types, "model_user"}
    assistant_event_types = {
        "message_assistant_final",
        "assistant_final_committed",
        "model_assistant",
    }
    origin_index = -1
    for index, event in enumerate(events):
        event_type = str(getattr(event, "type", "") or "").strip()
        if event_type not in visible_user_event_types:
            continue
        payload = dict(getattr(event, "payload", {}) or {})
        if (
            event_type == "user_turn_committed"
            and str(payload.get("ui_type") or "user") == "user_steer"
        ):
            continue
        origin_index = index
    if origin_index < 0:
        for index, event in enumerate(events):
            if str(getattr(event, "type", "") or "").strip() == "model_user":
                origin_index = index
    if origin_index < 0:
        return {}

    initial_user_question: Any = ""
    user_followups: List[Any] = []
    assistant_context: List[Dict[str, str]] = []
    last_user_entry: Optional[Tuple[str, str, str]] = None
    last_assistant_entry: Optional[Tuple[str, str]] = None
    for event in events[origin_index:]:
        event_type = str(getattr(event, "type", "") or "").strip()
        payload = dict(getattr(event, "payload", {}) or {})
        event_run_id = str(getattr(event, "run_id", "") or "").strip()
        if event_type in user_event_types:
            content_value = payload.get("ui_content")
            if content_value is None:
                content_value = payload.get("content")
            text = _tool_review_text(content_value)
            if not text:
                continue
            if (
                last_user_entry is not None
                and last_user_entry[:2] == (event_run_id, text)
                and last_user_entry[2] != event_type
            ):
                continue
            last_user_entry = (event_run_id, text, event_type)
            if initial_user_question in (None, ""):
                initial_user_question = content_value
            else:
                user_followups.append(content_value)
            continue
        if event_type not in assistant_event_types:
            continue
        additional = payload.get("additional_kwargs")
        if not isinstance(additional, dict):
            additional = {}
        reasoning = (
            additional.get("reasoning_content")
            or additional.get("reasoning")
            or payload.get("reasoning_content")
            or payload.get("reasoning")
        )
        for kind, value in (("reasoning", reasoning), ("response", payload.get("content"))):
            text = _tool_review_text(value)
            if not text:
                continue
            entry_key = (kind, text)
            if entry_key == last_assistant_entry:
                continue
            assistant_context.append({"kind": kind, "content": text})
            last_assistant_entry = entry_key
    return {
        "initial_user_question": initial_user_question,
        "user_followups": user_followups,
        "assistant_context": assistant_context[-10:],
    }


def _build_tool_review_context(
    state: Dict[str, Any],
    tool_arguments: Any,
) -> Dict[str, Any]:
    context = _tool_review_conversation_from_events(
        str(state.get("session_id") or "")
    )
    if not context:
        context = {
            "initial_user_question": (
                state.get("_submitted_user_input")
                or state.get("user_input")
                or ""
            ),
            "user_followups": list(
                state.get("_tool_review_user_followups") or []
            ),
            "assistant_context": list(
                state.get("_tool_review_assistant_context") or []
            )[-10:],
        }
    try:
        frozen_arguments = json.loads(
            json.dumps(tool_arguments, ensure_ascii=False, default=str)
        )
    except Exception:
        frozen_arguments = str(tool_arguments)
    return {
        **context,
        "tool_arguments": frozen_arguments,
    }


async def _authorize_hook_before_execute(
    definition: Any,
    payload: Dict[str, Any],
    state: Dict[str, Any],
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    workspace: Path,
) -> tuple[bool, str]:
    """Authorize a Hook before any Hook-controlled code is started."""
    session_id = str(state.get("session_id") or "")
    request = classify_hook(definition, payload, workspace)
    decision, context = authorize_request(
        session_id=session_id, request=request, workspace=workspace
    )
    if decision.outcome == DecisionOutcome.DENY:
        return False, decision.reason
    if decision.outcome == DecisionOutcome.ALLOW:
        return True, decision.reason

    if context.mode == PermissionMode.APPROVE_FOR_ME:
        hook_review_context = _build_tool_review_context(
            state,
            {
                "command": request.resource,
                "hook": dict(request.metadata or {}),
                "payload": payload,
            },
        )
        review = await review_request(
            request,
            user_intent=str(state.get("_submitted_user_input") or ""),
            session_id=session_id,
            review_context=hook_review_context,
        )
        if not review.approved:
            return False, review.reason
        # Hook approval is intentionally session-scoped: unchanged Hook
        # configuration does not repeatedly interrupt the same task.
        add_approval_grant(session_id, decision.request_digest, "allow_session")
    else:
        if emit is None:
            return False, "Hook approval is required but no interactive channel is available."
        approval_id = new_approval_id()
        hook_id = str(getattr(definition, "id", "hook") or "hook")
        event = str(getattr(definition, "event", "") or "Hook")

        async def _emit_hook_approval() -> None:
            await _emit_tool_approval_required_sse(
                emit,
                session_id,
                approval_id,
                "hook.exec",
                "Hook 请求执行",
                f"项目或扩展 Hook `{hook_id}` 将在 `{event}` 阶段运行命令。",
                str(request.resource),
                f"hook:{hook_id}",
                extra={
                    "force_approval": False,
                    "approval_level": "warning",
                    "allow_always_available": False,
                },
            )

        approved = await wait_tool_ui_approval_after_emit(
            session_id,
            approval_id,
            _emit_hook_approval,
            metadata={
                "_durable": True,
                "run_id": str(state.get("_runtime_v2_run_id") or ""),
                "tool_call_id": f"hook:{hook_id}",
                "tool": "hook.exec",
                "title": "Hook 请求执行",
                "message": f"{event} / {hook_id}",
                "subtitle": str(request.resource),
                "security_request_digest": decision.request_digest,
                "security_rule_id": decision.rule_id,
                "allow_always_available": False,
                "force_approval": False,
                "approval_level": "warning",
            },
            review_context={
                "request": request,
                "user_intent": str(state.get("_submitted_user_input") or ""),
                "review_context": _build_tool_review_context(
                    state,
                    {
                        "command": request.resource,
                        "hook": dict(request.metadata or {}),
                        "payload": payload,
                    },
                ),
            },
        )
        if not approved:
            return False, "Hook execution was denied by the user."
        add_approval_grant(session_id, decision.request_digest, "allow_session")

    final_decision, _ = authorize_request(
        session_id=session_id, request=request, workspace=workspace
    )
    if final_decision.outcome != DecisionOutcome.ALLOW:
        return False, "Hook approval could not be bound to the final Hook request."
    return True, final_decision.reason


@local_operation("hook_dispatch", slow_ms=100)
async def _dispatch_state_hook(
    event: str,
    state: Dict[str, Any],
    payload: Optional[Dict[str, Any]] = None,
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
):
    """Dispatch one lifecycle Hook with common run identity and audit fields."""

    from agent_extensions import dispatch_hook

    data = dict(payload or {})
    data.setdefault("session_id", str(state.get("session_id") or ""))
    data.setdefault("run_id", str(state.get("_runtime_v2_run_id") or ""))
    run_source = _normalize_run_source(state.get("_run_source"))
    if run_source:
        data.setdefault("source", run_source)
        data.setdefault("run_source", run_source)
    data.setdefault("app_root", str(PROJECT_ROOT))
    data.setdefault("shared_root", str(WORK_DIR))
    hook_workspace = hook_workspace_before = None

    async def prepare_payload():
        nonlocal hook_workspace, hook_workspace_before
        with local_step("hook_session_metadata"):
            try:
                hook_meta = session_manager._load_metadata(data["session_id"]) or {}
            except Exception:
                hook_meta = {}
        # 含用户指定的会话工作目录：默认目录/子代理 worktree 的行为与以前完全一致，
        # 只有"自定义目录的根会话"才会多出 workspace_root（这正是需要的）。
        with local_step("hook_workspace_prepare"):
            hook_workspace = session_work_root_raw(hook_meta)
            data.setdefault("project_root", str(session_work_root(hook_meta)))
            if hook_workspace:
                data.setdefault("workspace_root", hook_workspace)
                data.setdefault("worktree_isolated", bool(hook_meta.get("git_worktree_managed")))
            security_workspace = Path(hook_workspace or WORK_DIR).resolve()
        data["_hook_authorizer"] = lambda definition, call_payload: _authorize_hook_before_execute(
            definition,
            dict(call_payload or {}),
            state,
            emit,
            security_workspace,
        )
        with local_step("hook_workspace_before"):
            hook_workspace_before = (
                await asyncio.to_thread(capture_workspace_state, hook_workspace)
                if hook_workspace
                else None
            )
        return data

    result = await dispatch_hook(
        event,
        data,
        prepare_payload=prepare_payload,
        session_manager=session_manager,
        session_id=str(state.get("session_id") or ""),
        run_id=str(state.get("_runtime_v2_run_id") or ""),
    )
    if hook_workspace:
        with local_step("hook_workspace_after"):
            hook_workspace_after = await asyncio.to_thread(
                capture_workspace_state,
                hook_workspace,
            )
        hook_changes = diff_workspace_states(
            hook_workspace_before,
            hook_workspace_after,
        )
        if hook_changes:
            try:
                import runtime_observability

                runtime_observability.record_file_changes(
                    str(state.get("session_id") or ""),
                    str(state.get("_runtime_v2_run_id") or ""),
                    hook_changes,
                    tool=f"hook:{event}",
                )
            except Exception:
                logger.debug("Hook file audit failed", exc_info=True)
    notices = [*list(result.warnings or ()), *list(result.user_messages or ())]
    if event == "SessionStart":
        notices.extend(f"Hook configuration: {item}" for item in result.config_errors or ())
        try:
            from agent_extensions import load_plugins

            notices.extend(f"Plugin load: {item}" for item in load_plugins().errors)
        except Exception as exc:
            notices.append(f"Plugin registry: {exc}")
    if emit and notices:
        await _push_stream_event(
            state,
            {
                "type": "status",
                "content": "【Hook · %s】%s" % (event, "\n".join(str(x) for x in notices if x)),
            },
            emit=emit,
        )
    return result


def _append_hook_context(state: Dict[str, Any], text: str, event: str) -> None:
    content = str(text or "").strip()
    if not content:
        return
    message = SystemMessage(content=f"[Hook additional context · {event}]\n{content}")
    state.setdefault("work_messages", []).append(message)
    state.setdefault("llm_history", []).append(message)
    _persist_state_with_model_append(state, message)


def _blocked_tool_result(
    tool_name: str,
    tool_args: Dict[str, Any],
    tool_id: str,
    reason: str,
    *,
    paused: bool = False,
    identity_denial: Dict[str, Any] | None = None,
    session_id: str = "",
    run_id: str = "",
) -> Dict[str, Any]:
    status = "paused" if paused else "blocked"
    message = f"Hook {status} `{tool_name}`: {reason}"
    llm_message = message
    if identity_denial:
        custom_guidance = str(identity_denial.get("llm_guidance") or "").strip()
        if custom_guidance:
            llm_message = custom_guidance
            if session_id and identity_denial.get("rule") == "im.main_session.delegate_to_subagent":
                from agent_subagent import format_subagent_directory
                from agent_subagent_directory import consulted
                from session_permissions import get_turn_actor, same_subagent_actor

                actor = get_turn_actor(session_id)
                if not consulted(session_id, actor, run_id):
                    directory = format_subagent_directory(session_id, actor=actor)
                    if directory and same_subagent_actor(actor, get_turn_actor(session_id)):
                        llm_message += "\n\n" + directory
                        consulted(session_id, actor, run_id, mark=True)
        else:
            # 身份档位只作用于本轮。给模型的话必须中性，否则拒绝记录会留在
            # 上下文里，让后续更高权限的轮次误以为该工具永久不可用。
            level = str(identity_denial.get("denied_by") or "")
            llm_message = (
                f"本轮身份为“{level}”，`{tool_name}` 未执行（权限档位不足）。"
                "该限制只作用于本轮；工具本身没有被禁用。需要确认现在能用什么，请调用 `tool_status`，"
                "不要根据这条历史记录判断工具是否可用。"
            )
    return {
        "type": "tool",
        "tool_name": tool_name,
        "tool_args": tool_args,
        "tool_id": tool_id,
        "result": message,
        "tool_detail_log": message,
        "tool_detail_llm": llm_message,
        "tool_detail_ui": message,
        "result_for_log": message,
        "identity_denial": bool(identity_denial),
        "turn_level": str((identity_denial or {}).get("denied_by") or ""),
        "tool_failed": True,
        "tool_status": _tool_result_status(tool_name, message, failed=True),
    }


def _tool_execution_error_result(
    tool_call: Dict[str, Any],
    error: Exception,
) -> Dict[str, Any]:
    """Keep unexpected execution failures attached to their original call."""
    tool_name = str(tool_call.get("name") or "")
    message = f"工具执行异常: {error}"
    logger.error(message)
    return {
        "type": "tool",
        "tool_name": tool_name,
        "tool_args": tool_call.get("args") or {},
        "tool_id": str(tool_call.get("id") or ""),
        "tool_call_index": tool_call.get("index"),
        "result": message,
        "tool_detail_log": message,
        "tool_detail_llm": message,
        "tool_detail_ui": message,
        "result_for_log": message,
        "tool_failed": True,
        "tool_status": _tool_result_status(tool_name, message, failed=True),
    }


def _tool_timeout_result(
    tool_call: Dict[str, Any],
    timeout_sec: float,
    *,
    duration_ms: Optional[int] = None,
    stream_seq: Optional[Any] = None,
    react_iter: Optional[int] = None,
) -> Dict[str, Any]:
    """Return a protocol-level timeout result for a read-only tool."""
    tool_name = str(tool_call.get("name") or "")
    message = (
        f"Error: {tool_name} timed out after {timeout_sec:g}s "
        "(READ_TOOL_TIMEOUT_SEC); results incomplete."
    )
    logger.error(message)
    status = _tool_result_status(tool_name, message, failed=True)
    if duration_ms is not None:
        status["duration_ms"] = max(0, int(duration_ms))
    result: Dict[str, Any] = {
        "type": "tool",
        "tool_name": tool_name,
        "tool_args": tool_call.get("args") or {},
        "tool_id": str(tool_call.get("id") or ""),
        "tool_call_index": tool_call.get("index"),
        "result": message,
        "tool_detail_log": message,
        "tool_detail_llm": message,
        "tool_detail_ui": message,
        "result_for_log": message,
        "tool_failed": True,
        "tool_status": status,
        "_read_tool_timed_out": True,
    }
    if stream_seq is not None:
        result["execution_stream_seq"] = stream_seq
    if react_iter is not None:
        result["execution_react_iter"] = int(react_iter)
    return result


async def _await_read_tool(
    tool_call: Dict[str, Any],
    awaitable,
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout_sec: Optional[float] = None,
    stream_seq: Optional[Any] = None,
    react_iter: Optional[int] = None,
    is_detached: Optional[Callable[[], bool]] = None,
):
    """Run a read-only tool with a deadline and cooperative cancel signal."""
    effective_timeout = (
        float(timeout_sec)
        if timeout_sec is not None and math.isfinite(float(timeout_sec)) and float(timeout_sec) > 0
        else _read_tool_timeout_sec()
    )
    event = cancel_event if cancel_event is not None else threading.Event()
    started = time.perf_counter()
    token = tool_cancel.set_cancel_event(event)
    # Create the task while ``event`` is bound in contextvars so non-early
    # worker threads spawned via asyncio.to_thread inherit it immediately.
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=effective_timeout)
        if task in done:
            return task.result()
        # Signal worker threads BEFORE cancelling the task so cooperative tools
        # stop immediately rather than waiting out cancellation grace periods.
        event.set()
        task.add_done_callback(_discard_task_result)
        task.cancel()
        await asyncio.wait({task}, timeout=5.0)
        duration_ms = _timing_ms(started)
        logger.warning(
            "read-only tool %s exceeded %ss; returning timeout result",
            tool_call.get("name"),
            effective_timeout,
        )
        return _tool_timeout_result(
            tool_call,
            effective_timeout,
            duration_ms=duration_ms,
            stream_seq=stream_seq,
            react_iter=react_iter,
        )
    except asyncio.CancelledError:
        # User stop / run cancellation: also signal worker threads to exit,
        # unless the tool call was handed off to the background.
        if not (callable(is_detached) and is_detached()):
            event.set()
        if not task.done():
            task.add_done_callback(_discard_task_result)
            task.cancel()
            try:
                await asyncio.wait({task}, timeout=0.5)
            except asyncio.CancelledError:
                pass
        raise
    finally:
        tool_cancel.reset_cancel_event(token)


def _unknown_tool_result(
    tool_name: str,
    tool_args: Dict[str, Any],
    tool_id: str,
) -> Dict[str, Any]:
    """Return a tool-protocol error without running Hooks or security review."""
    message = REMOVED_TOOL_ERRORS.get(tool_name) or f"Unknown or unavailable tool: {tool_name}"
    return {
        "type": "tool",
        "tool_name": tool_name,
        "tool_args": tool_args,
        "tool_id": tool_id,
        "result": message,
        "tool_detail_log": message,
        "tool_detail_llm": message,
        "tool_detail_ui": message,
        "result_for_log": message,
        "tool_failed": True,
        "tool_status": _tool_result_status(tool_name, message, failed=True),
    }


_STREAM_CORRUPTED_ARGUMENTS_KEY = "_stream_corrupted_arguments"


def _corrupted_stream_args_result(
    tool_name: str,
    tool_id: str,
    tool_call_index: Any = None,
    corrupted_length: int = 0,
) -> Dict[str, Any]:
    """Tool-protocol error for arguments lost/corrupted in the LLM stream.

    Marks the failure as a transport fault so the model retries the same call
    instead of rewriting arguments it believes were wrong.
    """
    message = (
        f"传输层错误：`{tool_name}` 的流式参数 JSON 损坏（收到 {corrupted_length} 字符但无法解析），"
        "本次调用未执行。这不是参数构造问题；请直接重试同样的工具调用。"
        "若连续失败，请改用参数更简单的替代方案。"
    )
    result = {
        "type": "tool",
        "tool_name": tool_name,
        "tool_args": {},
        "tool_id": tool_id,
        "result": message,
        "tool_detail_log": message,
        "tool_detail_llm": message,
        "tool_detail_ui": message,
        "result_for_log": message,
        "tool_failed": True,
        "tool_status": _tool_result_status(tool_name, message, failed=True),
    }
    if tool_call_index is not None:
        result["tool_call_index"] = tool_call_index
    return result


async def _apply_stop_hooks(
    state: Dict[str, Any],
    emit: Optional[Callable[[Dict[str, Any]], Any]],
) -> Dict[str, Any]:
    """Let a Stop Hook request more work, with a hard retry boundary."""

    if state.get("_run_error"):
        return state
    max_retries = max(0, min(10, int(os.getenv("STOP_HOOK_MAX_RETRIES", "3"))))
    for attempt in range(max_retries + 1):
        result = await _dispatch_state_hook(
            "Stop",
            state,
            {
                "matcher_value": "stop",
                "attempt": attempt + 1,
                "final_response": str(state.get("final_response") or ""),
            },
            emit,
        )
        if result.additional_context:
            _append_hook_context(state, result.additional_context, "Stop")
        if result.should_pause or result.requires_approval:
            reason = _hook_decision_reason(result, "Stop Hook paused the run.")
            state["_queue_continuation_blocked"] = True
            state["final_response"] = f"执行已由 Stop Hook 暂停：{reason}"
            return state
        if not result.blocked:
            return state
        reason = _hook_decision_reason(result, "Stop Hook requested more work.")
        if attempt >= max_retries:
            state["_queue_continuation_blocked"] = True
            state["final_response"] = (
                f"Stop Hook 在 {max_retries + 1} 次检查后仍阻止结束：{reason}"
            )
            return state
        continuation = SystemMessage(
            content=(
                "[Stop Hook blocked completion]\n"
                f"{reason}\nContinue working and address this requirement before stopping again."
            )
        )
        state.setdefault("work_messages", []).append(continuation)
        state.setdefault("llm_history", []).append(continuation)
        _persist_state_with_model_append(state, continuation)
        state["final_response"] = ""
        state = await _run_react_node_off_loop(state, emit)
    return state


@contextmanager
def _runtime_session_path_scope():
    scope = getattr(session_manager, "_session_path_resolution_scope", None)
    if callable(scope):
        with scope():
            yield
    else:
        yield


def _active_session_path(session_id: str) -> Path:
    resolver = getattr(session_manager, "_resolve_session_path", None)
    if callable(resolver):
        return Path(resolver(str(session_id)))
    return Path(session_manager.sessions_dir) / str(session_id)


def _steer_inbox_path(session_id: str) -> Path:
    return _active_session_path(session_id) / "steer_inbox.json"


def _load_steer_queue_locked(session_id: str) -> List[Dict[str, Any]]:
    path = _steer_inbox_path(session_id)
    try:
        stat = path.stat()
        signature = (int(stat.st_mtime_ns), int(stat.st_size))
    except OSError:
        signature = (-1, -1)
    if session_id in _STEER_QUEUES and _STEER_QUEUE_SIGNATURES.get(session_id) == signature:
        return _STEER_QUEUES[session_id]
    rows: List[Dict[str, Any]] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        rows = [dict(x) for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except Exception:
        logger.warning("failed to load steer inbox for %s", session_id, exc_info=True)
    # An empty inbox is also a valid cached result. Its stat signature still
    # invalidates the cache when another process creates or changes the file.
    _STEER_QUEUES[session_id] = rows
    _STEER_QUEUE_SIGNATURES[session_id] = signature
    return rows


def _save_steer_queue_locked(session_id: str, rows: List[Dict[str, Any]]) -> None:
    path = _steer_inbox_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        _STEER_QUEUES.pop(session_id, None)
        _STEER_QUEUE_SIGNATURES.pop(session_id, None)
        try:
            path.unlink(missing_ok=True)
        except Exception:
            logger.warning("failed to remove steer inbox for %s", session_id, exc_info=True)
        return
    _STEER_QUEUES[session_id] = rows
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)
    stat = path.stat()
    _STEER_QUEUE_SIGNATURES[session_id] = (int(stat.st_mtime_ns), int(stat.st_size))


def _normalize_steer_item(item: Dict[str, Any]) -> Dict[str, Any]:
    row = dict(item or {})
    row["state"] = str(row.get("state") or "queued").strip().lower()
    if row["state"] not in _STEER_PENDING_STATES | _STEER_TERMINAL_STATES:
        row["state"] = "queued"
    # Older writers deferred every interrupt-mode row, including ordinary
    # queued turns that had never been promoted to an in-turn steer.
    if row.get("after_turn") and row["state"] in {"deferred", "interrupting"}:
        row["state"] = "queued"
    row["version"] = max(0, int(row.get("version") or 0))
    row["source_run_id"] = str(row.get("source_run_id") or "").strip()
    row["replacement_run_id"] = str(row.get("replacement_run_id") or "").strip()
    row["mode"] = str(row.get("mode") or "interrupt").strip().lower()
    if row["mode"] not in _STEER_MODES:
        row["mode"] = "interrupt"
    return row


def _trim_steer_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    pending = [_normalize_steer_item(x) for x in rows if str((x or {}).get("state") or "queued") not in _STEER_TERMINAL_STATES]
    terminal = [_normalize_steer_item(x) for x in rows if str((x or {}).get("state") or "queued") in _STEER_TERMINAL_STATES]
    terminal.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0.0))
    return pending + terminal[-_STEER_TERMINAL_RETENTION:]


@contextmanager
def _steer_transaction(session_id: str):
    session_dir = _active_session_path(session_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    lock_path = session_dir / ".steer.lock"
    with lock_path.open("a+b") as fh:
        if os.name == "nt":
            import msvcrt

            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class _SteerRestartRequested(Exception):
    """Raised inside the active ReAct run when a user steer should restart the turn."""


class _SteerRunControl:
    def __init__(self, session_id: str, run_id: str):
        self.session_id = str(session_id or "").strip()
        self.run_id = str(run_id or "").strip()
        self.abort_event = threading.Event()
        self.reason = ""
        self.created_at = time.time()
        self.fence_token = str(uuid.uuid4())
        self._listener_lock = threading.Lock()
        self._abort_listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    def abort(self, reason: str = "steer") -> None:
        self.reason = str(reason or "steer")
        self.abort_event.set()
        with self._listener_lock:
            listeners = list(self._abort_listeners)
        for loop, event in listeners:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def reset(self) -> None:
        self.reason = ""
        self.abort_event.clear()
        with self._listener_lock:
            listeners = list(self._abort_listeners)
        for loop, event in listeners:
            try:
                loop.call_soon_threadsafe(event.clear)
            except RuntimeError:
                pass

    def is_aborted(self) -> bool:
        return self.abort_event.is_set()

    def subscribe_abort(self, loop: asyncio.AbstractEventLoop) -> asyncio.Event:
        event = asyncio.Event()
        with self._listener_lock:
            self._abort_listeners.add((loop, event))
        if self.abort_event.is_set():
            event.set()
        return event

    def unsubscribe_abort(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._listener_lock:
            self._abort_listeners.discard((loop, event))


def _steer_fence_registration_lock(session_id: str) -> threading.RLock:
    with _STEER_RUN_LOCK:
        lock = _STEER_FENCE_REGISTRATION_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _STEER_FENCE_REGISTRATION_LOCKS[session_id] = lock
        return lock


def has_registered_run(session_id: str) -> bool:
    with _STEER_RUN_LOCK:
        return session_id in _ACTIVE_STEER_RUNS


def _register_steer_run_control(session_id: str, run_id: str) -> _SteerRunControl:
    from runtime_lifecycle import is_draining
    if is_draining():
        raise RuntimeError("Agent backend is draining for restart")
    control = _SteerRunControl(session_id, run_id)
    sid = control.session_id
    if sid:
        from run_ownership import current_process_identity, inspect_run_fence

        fence_path = _active_session_path(sid) / "active_run_fence.json"
        owner_pid, owner_started_at = current_process_identity()
        try:
            # The per-session transaction serializes ownership persistence.
            # Keep its file I/O outside the process-wide in-memory map lock:
            # another session must still be able to check or cancel its run.
            with (_steer_fence_registration_lock(sid),
                  local_step("steer_fence_register_io"), _steer_transaction(sid)):
                from agent_subagent import subagent_registry
                if subagent_registry.is_running(sid):
                    raise RuntimeError("Subagent already owns this session")
                owner = inspect_run_fence(fence_path)
                if owner.status == "unknown" or (owner.status == "live" and owner.pid != owner_pid):
                    raise RuntimeError(
                        f"session {sid} may still be owned by process {owner.pid}"
                    )
                tmp = fence_path.with_suffix(".json.tmp")
                tmp.write_text(
                    json.dumps({
                        "run_id": control.run_id,
                        "token": control.fence_token,
                        "created_at": control.created_at,
                        "owner_pid": owner_pid,
                        "owner_started_at": owner_started_at,
                    }),
                    encoding="utf-8",
                )
                tmp.replace(fence_path)
                with _STEER_RUN_LOCK:
                    _ACTIVE_STEER_RUNS[sid] = control
        except Exception:
            logger.warning("failed to persist active run fence for %s", sid, exc_info=True)
            raise
        # A crashed owner cannot run the finally block of a deferred wait.
        # A newly registered owner has not started any such wait yet. Take
        # the inbox locks in normal order, outside the registration transaction.
        if _steer_inbox_path(sid).is_file():
            try:
                _set_session_steers_deferred(
                    sid, False, run_state={"session_id": sid, "_steer_control": control}
                )
            except BaseException:
                _clear_steer_run_control(sid, control)
                raise
    return control


def _clear_steer_run_control(session_id: str, control: _SteerRunControl) -> None:
    sid = str(session_id or "").strip()
    if not sid:
        return
    with _STEER_RUN_LOCK:
        if _ACTIVE_STEER_RUNS.get(sid) is control:
            _ACTIVE_STEER_RUNS.pop(sid, None)
    try:
        fence_path = _active_session_path(sid) / "active_run_fence.json"
        with _steer_fence_registration_lock(sid), _steer_transaction(sid):
            current = json.loads(fence_path.read_text(encoding="utf-8")) if fence_path.exists() else {}
            if str(current.get("token") or "") == control.fence_token:
                fence_path.unlink(missing_ok=True)
    except Exception:
        logger.debug("failed to clear active run fence for %s", sid, exc_info=True)


def abort_session_steer_run(session_id: str, reason: str = "steer", *, expected_run_id: str = "") -> bool:
    sid = str(session_id or "").strip()
    if not sid:
        return False
    with _STEER_RUN_LOCK:
        control = _ACTIVE_STEER_RUNS.get(sid)
    if not control or (expected_run_id and control.run_id != expected_run_id):
        return False
    try:
        control.abort(reason)
        return True
    except Exception:
        logger.debug("abort steer run failed: session_id=%s", sid, exc_info=True)
        return False


def _state_run_has_write_fence(state: State) -> bool:
    """Whether this run still owns process-local writes for its session."""
    control = _steer_control_from_state(state) if isinstance(state, dict) else None
    if control is None:
        return True
    sid = str(state.get("session_id") or "").strip()
    with local_step("write_fence_local_lock"):
        with _STEER_RUN_LOCK:
            local_current = _ACTIVE_STEER_RUNS.get(sid)
    if local_current is not control:
        return False
    try:
        with local_step("write_fence_session_path"):
            fence_path = _active_session_path(sid) / "active_run_fence.json"
        with local_step("write_fence_disk_read"):
            current = json.loads(fence_path.read_text(encoding="utf-8")) if fence_path.exists() else {}
        token = str(current.get("token") or "")
        return token == control.fence_token
    except Exception:
        return False


def _state_interrupt_requested(state: State) -> bool:
    """Return an interrupt only when it targets this exact run."""

    if isinstance(state, dict) and state.get("_background_tool"):
        # A detached tool outlives the run that started it; a later stop of
        # the foreground run must not kill work that already left it.
        return False
    sid = str(state.get("session_id") or "").strip()
    run_id = str(state.get("_runtime_v2_run_id") or "").strip()
    return bool(sid and session_manager.is_interrupt_requested(sid, run_id))


def _context_policy_lock_for_session(session_id: str) -> threading.Lock:
    sid = str(session_id or "").strip()
    with _CONTEXT_POLICY_LOCKS_LOCK:
        lock = _CONTEXT_POLICY_LOCKS.get(sid)
        if lock is None:
            lock = threading.Lock()
            _CONTEXT_POLICY_LOCKS[sid] = lock
        return lock


def _run_context_policy_serialized(
    llm_history: List,
    key_context: str,
    session_id: str,
    *,
    force_user_compact: bool,
    hint_sink: Optional[Callable[[Any], None]] = None,
    context_window: Optional[int] = None,
    prompt_language: Optional[str] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
):
    lock = _context_policy_lock_for_session(session_id)
    with lock:
        return run_context_policy(
            llm_history,
            key_context,
            session_id,
            force_user_compact=force_user_compact,
            hint_sink=hint_sink,
            context_window=context_window,
            prompt_language=prompt_language,
            tools=tools,
            should_stop=should_stop,
        )


def _wait_context_policy_idle(
    session_id: str,
    timeout_sec: Optional[float] = None,
) -> bool:
    lock = _context_policy_lock_for_session(session_id)
    if timeout_sec is None:
        acquired = lock.acquire()
    else:
        acquired = lock.acquire(timeout=max(0.0, float(timeout_sec)))
    if not acquired:
        return False
    lock.release()
    return True


def enqueue_session_steer(
    session_id: str,
    content: str,
    client_id: str = "",
    ui_content: str = "",
    *,
    source_run_id: str = "",
    target_run_id: str = "",
    mode: str = "",
    source: str = "",
    promote_after_turn: bool = False,
    user_content: Optional[Any] = None,
    attachments: Optional[List[Dict[str, Any]]] = None,
    ui_attachments: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    text = str(content or "").strip()
    if not sid:
        return {"ok": False, "error": "missing session_id"}
    if not text:
        return {"ok": False, "error": "empty message"}
    steer_mode = str(mode or _default_steer_mode()).strip().lower()
    if steer_mode not in _STEER_MODES:
        return {"ok": False, "error": "invalid steer mode"}
    item = {
        "id": str(uuid.uuid4()),
        "content": text,
        "ui_content": str(ui_content or "").strip() or text,
        "client_id": str(client_id or "").strip(),
        "created_at": time.time(),
        "updated_at": time.time(),
        "state": "queued",
        "version": 1,
        "source_run_id": str(source_run_id or "").strip(),
        "replacement_run_id": "",
        "mode": steer_mode,
    }
    if target_run_id:
        # An automatically merged message must never be claimed by another
        # turn. The control service requeues it if its original turn ends.
        item["target_run_id"] = target_run_id
    if user_content is not None:
        item["user_content"] = user_content
    if attachments is not None:
        item["attachments"] = attachments
    if ui_attachments is not None:
        item["ui_attachments"] = ui_attachments
    normalized_source = _normalize_run_source(source)
    if normalized_source:
        item["source"] = normalized_source
    with _STEER_LOCK:
        with _steer_transaction(sid):
            q = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
            client = str(client_id or "").strip()
            if client:
                for existing in q:
                    if str(existing.get("client_id") or "") == client:
                        # Promotion and deduplication share one transaction. Only
                        # the caller that actually promotes may signal an abort.
                        if (promote_after_turn and existing.get("after_turn")
                                and existing["state"] == "queued"):
                            existing.update(after_turn=False, mode=steer_mode,
                                            version=existing["version"] + 1, updated_at=time.time())
                            if normalized_source and not existing.get("source"):
                                existing["source"] = normalized_source
                            _save_steer_queue_locked(sid, _trim_steer_rows(q))
                            return {"ok": True, "item": dict(existing), "queued": len(q), "promoted": True}
                        return {"ok": True, "item": dict(existing), "queued": len(q), "deduplicated": True}
            q.append(item)
            _save_steer_queue_locked(sid, _trim_steer_rows(q))
            depth = sum(1 for x in q if x.get("state") in _STEER_PENDING_STATES)
    return {"ok": True, "item": item, "queued": depth}


def sync_session_followup_queue(session_id: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Publish/reorder ordinary queued turns without interrupting their owner.

    Only pending entries supplied by this client are reordered. Claimed and
    terminal entries are never resurrected by an older browser snapshot.
    """
    sid = str(session_id or "").strip()
    with _STEER_LOCK, _steer_transaction(sid):
        rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
        by_client = {str(x.get("client_id") or ""): x for x in rows}
        ordered = []
        result = []
        for entry in items:
            client_id = str(entry["client_id"])
            item = by_client.get(client_id)
            if item is None:
                now = time.time()
                item = {**entry, "id": str(uuid.uuid4()), "state": "queued",
                        "version": 1, "created_at": now, "updated_at": now,
                        "after_turn": True, "replacement_run_id": ""}
                rows.append(item)
                by_client[client_id] = item
            if item.get("after_turn") and item.get("state") == "queued":
                ordered.append(item)
            result.append(dict(item))
        # Preserve other clients' slots and all in-flight operations.
        supplied_ids = {item["id"] for item in ordered}
        iterator = iter(ordered)
        rows = [next(iterator) if row["id"] in supplied_ids else row for row in rows]
        _save_steer_queue_locked(sid, _trim_steer_rows(rows))
    return {"ok": True, "items": result}


def remove_session_steer(session_id: str, steer_id: str = "", client_id: str = "") -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    target_id = str(steer_id or "").strip()
    target_client = str(client_id or "").strip()
    if not sid:
        return {"ok": False, "error": "missing session_id"}
    if not target_id and not target_client:
        return {"ok": False, "error": "missing steer id"}
    with _STEER_LOCK:
        with _steer_transaction(sid):
            q = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
            keep: List[Dict[str, Any]] = []
            removed: Optional[Dict[str, Any]] = None
            for item in q:
                same_id = target_id and str(item.get("id") or "") == target_id
                same_client = target_client and str(item.get("client_id") or "") == target_client
                if removed is None and (same_id or same_client) and item.get("state") in {"queued", "interrupting", "deferred"}:
                    item["state"] = "cancelled"
                    item["version"] = int(item.get("version") or 0) + 1
                    item["updated_at"] = time.time()
                    item["cancelled_at"] = item["updated_at"]
                    removed = dict(item)
                keep.append(item)
            if removed is None:
                return {"ok": False, "error": "steer already claimed or not pending"}
            _save_steer_queue_locked(sid, _trim_steer_rows(keep))
    return {"ok": True, "item": removed, "queued": sum(1 for x in keep if x.get("state") in _STEER_PENDING_STATES)}


def _normalize_steer_modes(modes: Optional[set[str]]) -> set[str]:
    if modes is None:
        return set(_STEER_MODES)
    return {str(mode or "").strip().lower() for mode in modes} & _STEER_MODES


def _pop_session_steers(session_id: str, *, modes: Optional[set[str]] = None) -> List[Dict[str, Any]]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    allowed_modes = _normalize_steer_modes(modes)
    with _STEER_LOCK:
        # Peek, then acknowledge each item only after its durable Runtime V2
        # user-turn commit succeeds. This survives process loss mid-consume.
        items = [
            _normalize_steer_item(x)
            for x in _load_steer_queue_locked(sid)
            if str((x or {}).get("state") or "queued") in _STEER_CLAIMABLE_STATES
            and not (x or {}).get("after_turn")
            and str((x or {}).get("mode") or "interrupt").strip().lower() in allowed_modes
        ]
    return items


def _has_session_steers(session_id: str, *, modes: Optional[set[str]] = None) -> bool:
    sid = str(session_id or "").strip()
    if not sid:
        return False
    allowed_modes = _normalize_steer_modes(modes)
    with _STEER_RUN_LOCK:
        active = _ACTIVE_STEER_RUNS.get(sid)
        run_id = active.run_id if active else ""
    if not run_id:
        # Delegated runs execute react_node directly, outside the UI run map.
        from agent_subagent import subagent_registry
        run_id = subagent_registry.active_run_id(sid)
    with _STEER_LOCK:
        return any(
            str((x or {}).get("state") or "queued") in _STEER_CLAIMABLE_STATES
            and not (x or {}).get("after_turn")
            and (not x.get("target_run_id") or x["target_run_id"] == run_id)
            and str((x or {}).get("mode") or "interrupt").strip().lower() in allowed_modes
            for x in _load_steer_queue_locked(sid)
        )


def get_session_steer(session_id: str, steer_id: str = "", client_id: str = "") -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    target_id = str(steer_id or "").strip()
    target_client = str(client_id or "").strip()
    if not sid or (not target_id and not target_client):
        return {"ok": False, "error": "missing steer id"}
    with _STEER_LOCK:
        rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
        for item in rows:
            if (target_id and item.get("id") == target_id) or (target_client and item.get("client_id") == target_client):
                return {"ok": True, "item": dict(item)}
    return {"ok": False, "error": "steer not found"}


def list_session_steers(session_id: str, *, include_terminal: bool = False) -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "missing session_id"}
    with _STEER_LOCK:
        rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
    if not include_terminal:
        rows = [x for x in rows if x.get("state") in _STEER_PENDING_STATES]
    if not any(row.get("after_turn") for row in rows):
        rows.sort(key=lambda x: float(x.get("created_at") or 0.0))
    return {"ok": True, "items": rows}


def transition_session_steer(
    session_id: str,
    steer_id: str,
    from_states: set[str],
    to_state: str,
    *,
    expected_claimant: Optional[str] = None,
    **updates: Any,
) -> Dict[str, Any]:
    sid = str(session_id or "").strip()
    target_id = str(steer_id or "").strip()
    target_state = str(to_state or "").strip().lower()
    if not sid or not target_id or target_state not in _STEER_PENDING_STATES | _STEER_TERMINAL_STATES:
        return {"ok": False, "error": "invalid steer transition"}
    allowed = {str(x).strip().lower() for x in from_states}
    with _STEER_LOCK:
        with _steer_transaction(sid):
            rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
            for index, item in enumerate(rows):
                if item.get("id") != target_id:
                    continue
                if expected_claimant is not None and (
                    item["state"] != "claimed" or item.get("claimed_by") != expected_claimant
                ):
                    return {"ok": False, "error": "steer claim changed"}
                if item.get("state") == target_state:
                    if target_state == "restarting" and item.get("replacement_run_id"):
                        return {"ok": True, "item": dict(item), "deduplicated": True}
                    if target_state == "claimed" and "claimed" not in allowed:
                        return {"ok": False, "error": "steer already claimed"}
                    changed_updates = {k: v for k, v in updates.items() if v is not None and item.get(k) != v}
                    if changed_updates:
                        item.update(changed_updates)
                        item["version"] = int(item.get("version") or 0) + 1
                        item["updated_at"] = time.time()
                        rows[index] = item
                        _save_steer_queue_locked(sid, _trim_steer_rows(rows))
                    return {"ok": True, "item": dict(item), "deduplicated": True}
                if item.get("state") not in allowed:
                    return {"ok": False, "error": f"steer is {item.get('state')}"}
                if item["state"] == "deferred" and target_state == "restarting":
                    # Check under the same file lock as run registration. A
                    # stale browser snapshot must not take over a live write.
                    from run_ownership import inspect_session_run_fence
                    owner = inspect_session_run_fence(_active_session_path(sid))
                    if owner.status not in {"absent", "dead"}:
                        return {"ok": False, "error": "deferred steer still has an owner"}
                item.update({k: v for k, v in updates.items() if v is not None})
                item["state"] = target_state
                item["version"] = int(item.get("version") or 0) + 1
                item["updated_at"] = time.time()
                rows[index] = item
                _save_steer_queue_locked(sid, _trim_steer_rows(rows))
                return {"ok": True, "item": dict(item)}
    return {"ok": False, "error": "steer not found"}


def _claim_session_steers(
    session_id: str,
    run_id: str,
    *,
    modes: Optional[set[str]] = None,
    after_turn: bool = False,
    run_state: Optional[State] = None,
) -> List[Dict[str, Any]]:
    sid = str(session_id or "").strip()
    owner = str(run_id or "").strip()
    if not sid:
        return []
    allowed_modes = _normalize_steer_modes(modes)
    now = time.time()
    claimed: List[Dict[str, Any]] = []
    with _STEER_LOCK:
        with _steer_transaction(sid):
            if run_state is not None and not _state_run_has_write_fence(run_state):
                raise asyncio.CancelledError()
            rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
            changed = False
            for index, item in enumerate(rows):
                if bool(item.get("after_turn")) != after_turn:
                    continue
                if item.get("target_run_id") and item["target_run_id"] != owner:
                    continue
                if str(item.get("mode") or "interrupt") not in allowed_modes:
                    continue
                state_name = str(item.get("state") or "queued")
                stale_claim = state_name == "claimed" and now - float(item.get("claimed_at") or 0.0) >= 30.0
                same_owner = state_name == "claimed" and owner and str(item.get("claimed_by") or "") == owner
                if state_name not in _STEER_CLAIMABLE_STATES and not stale_claim and not same_owner:
                    continue
                item["state"] = "claimed"
                item["claimed_by"] = owner
                item["claimed_at"] = now
                item["updated_at"] = now
                item["version"] = int(item.get("version") or 0) + 1
                rows[index] = item
                claimed.append(dict(item))
                changed = True
                if after_turn:
                    break  # Ordinary queued turns keep one answer per input.
            if changed:
                _save_steer_queue_locked(sid, _trim_steer_rows(rows))
    return claimed


def _set_session_steers_deferred(
    session_id: str, deferred: bool, *, run_state: Optional[State] = None
) -> None:
    sid = str(session_id or "").strip()
    if not sid:
        return
    source_states = {"queued", "interrupting"} if deferred else {"deferred"}
    target_state = "deferred" if deferred else "interrupting"
    with _STEER_LOCK:
        with _steer_transaction(sid):
            if run_state is not None and not _state_run_has_write_fence(run_state):
                return
            rows = [_normalize_steer_item(x) for x in _load_steer_queue_locked(sid)]
            changed = False
            for item in rows:
                if item.get("after_turn") or item["mode"] != "interrupt":
                    continue
                if item.get("target_run_id") and item["target_run_id"] != (run_state or {}).get("_runtime_v2_run_id"):
                    continue
                if item.get("state") not in source_states:
                    continue
                item["state"] = target_state
                item["version"] = int(item.get("version") or 0) + 1
                item["updated_at"] = time.time()
                changed = True
            if changed:
                _save_steer_queue_locked(sid, _trim_steer_rows(rows))


def _is_followup_interrupt(session_id: str) -> bool:
    try:
        return session_manager.get_interrupt_reason(session_id) == "followup"
    except Exception:
        return False

# ---------------------------------------------------------------------------
# 压缩兜底（agent_memory：compress_tail_fallback）
# ---------------------------------------------------------------------------


def _compress_history_fallback_kind(nl: Optional[List[Any]]) -> str:
    """非空表示走了截尾兜底：llm 首条为 COMPACT_TRUNCATED_BOUNDARY 或旧版中文截尾通知。"""
    if not nl:
        return ""
    m0 = nl[0]
    if not isinstance(m0, SystemMessage):
        return ""
    c = str(m0.content or "").strip()
    if c == COMPACT_TRUNCATED_BOUNDARY_SYSTEM_EXACT.strip():
        return "truncated"
    if any(
        s in c
        for s in (
            "上下文摘要异常",
            "上下文压缩异常",
            "已达最大轮次",
            "Conversation truncated",
        )
    ):
        return "truncated"
    return ""

# ---------------------------------------------------------------------------
# 工具调用：OpenAI 返回的是参数字典，必须 **kwargs 传入 Python 函数
# ---------------------------------------------------------------------------


def _filter_kwargs_for_callable(func: Callable[..., Any], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """只传入可调用对象签名中接受的形参，避免模型多传键导致 TypeError。若带 **kwargs 则原样传递。"""
    if not isinstance(kwargs, dict):
        return {}
    try:
        sig = inspect.signature(func)
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
            return dict(kwargs)
        accept = {
            p.name
            for p in sig.parameters.values()
            if p.kind
            in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        }
        return {k: v for k, v in kwargs.items() if k in accept}
    except (TypeError, ValueError):
        return dict(kwargs)


# ============================================================
# 定时器：检测 reasoning/content 停止后发送"正在思考中..."
# ============================================================
async def _thinking_timer(emit, state, delay=8, should_emit=None):
    """等待 delay 秒后，发送'正在思考中...'状态"""
    await asyncio.sleep(delay)
    if should_emit is not None and not should_emit():
        return
    if emit:
        await _push_stream_event(state, {"type": "status", "content": "正在思考中...", "ephemeral": True}, emit=emit)
        await asyncio.sleep(0)


async def _invoke_plain_tool(tool_func: Callable[..., Any], tool_args: Any, *, grep_metadata=None) -> Any:
    """
    使用 OpenAI 返回的参数字典调用纯 Python 工具。
    必须 ** 解包，不能用 func(tool_args) 把整包 dict 当作第一个位置参数（否则会引发各类 'dict' has no attribute ...）。
    """
    if not isinstance(tool_args, dict):
        tool_args = {}
    ka = _filter_kwargs_for_callable(tool_func, tool_args)
    if inspect.iscoroutinefunction(tool_func):
        return await tool_func(**ka)
    if tool_func is tools.get("grep"):
        from grep_runtime import invoke
        return await invoke(tool_func, ka, grep_metadata or {})
    return await asyncio.to_thread(lambda: tool_func(**ka))


# ---------------------------------------------------------------------------
# 图状态：llm_history 为唯一完整多轮；运行中 dialogue 由 llm derive（与模型侧主链一致）；dialogue_history.json 落盘来自 ui_events（完整用户可见主链）。
# ---------------------------------------------------------------------------
class State(TypedDict):
    dialogue: List                                    # 由 llm_history 派生的主对话（用户 + 对用户的最终助手）
    work_messages: List                               # 原始工作消息（全量，与前端/落盘 work_messages 一致）
    llm_history: List                                 # LLM 上下文历史（可压缩，已持久化）
    user_input: str                                  # 当前用户输入
    final_response: str                               # 最终响应
    stream_events: List[Dict[str, Any]]               # 流式事件队列
    final_printed: bool                               # 是否已输出最终结果
    session_id: str                                   # 会话 ID
    llm_calls: List[Dict[str, Any]]                   # 记录所有 LLM 调用
    key_context: str                                 # 持久化关键信息块（与 key_context.md 同步）
    # 重复检测状态（持久化）
    repeat_count: int                                 # 连续重复次数
    last_response_content: str                        # 上一次响应内容
    last_tool_calls_signature: str                    # 上一次工具调用签名
    reminder_inserted: bool                           # 是否已插入提醒


def _truncate_xml_content_blocks(xml_text: str, keep_chars: int) -> str:
    """
    仅截断 XML 文本内每个 <content>...</content> 块的内容，
    不对整段 XML 做整体截断。
    """
    if not isinstance(xml_text, str):
        xml_text = str(xml_text)

    pattern = re.compile(r"(<content>)(.*?)(</content>)", re.DOTALL)

    def _repl(match: re.Match) -> str:
        start_tag, inner_text, end_tag = match.groups()
        return f"{start_tag}{truncate_head_tail(inner_text, keep_chars)}{end_tag}"

    return pattern.sub(_repl, xml_text)


def _tool_call_names(calls: Any) -> List[str]:
    """只取工具名（枚举），不读取参数，用于日志里的调用概览。"""
    names: List[str] = []
    for call in calls or []:
        if isinstance(call, dict):
            name = call.get("name")
        else:
            name = getattr(call, "name", None)
        if name:
            names.append(str(name))
    return names


tools_dict = {k: v for k, v in tools.items()}

# Control tools whose completion rewrites model history or process state.
# Read-only calls must not cross such a barrier inside one tool batch.
BATCH_BARRIER_TOOL_NAMES = frozenset({"context_manage", "request_restart", "reload_plugin", "tool_call"})


def _can_execute_closed_stream_tool(
    tool_name: str, descriptor: Any = None
) -> bool:
    """A closed, schema-valid streamed call may run before the turn finishes.

    context_manage is a ReAct control operation that replaces the very history
    currently being used to assemble this assistant turn, so it remains in the
    post-turn phase. External/read/write/Shell/MCP tools have no such dependency.
    """
    name = str(tool_name or "").strip()
    policy = (
        descriptor
        if descriptor is not None
        else host_tool_invokers.policy(name)
        if host_tool_invokers.has(name)
        else builtin_tool_policy(name)
    )
    return bool(name) and bool(policy.early_stream_safe)


def _tool_steer_policy(tool_name: str, descriptor: Any = None) -> Dict[str, str]:
    """Describe cancellation semantics without claiming external rollback."""
    name = str(tool_name or "").strip()
    policy = (
        descriptor
        if descriptor is not None
        else host_tool_invokers.policy(name)
        if host_tool_invokers.has(name)
        else builtin_tool_policy(name)
    )
    side_effect = (
        "none"
        if policy.effect == "read"
        else "reversible"
        if policy.effect == "control"
        else "irreversible"
    )
    interruptibility = policy.interruptibility
    if name == "run_shell":
        from session_control.integration import shell_background_allowed
        if not shell_background_allowed(descriptor):
            interruptibility = "non_interruptible"
    return {"interruptibility": interruptibility, "side_effect": side_effect}
READ_ONLY_TOOL_VIRTUAL_LINE_CHARS = 1000


def _wrap_read_only_tool_output_lines(text: Any, max_chars: int = READ_ONLY_TOOL_VIRTUAL_LINE_CHARS) -> str:
    raw = redact_sensitive_tool_text(text)
    limit = max(1, int(max_chars or READ_ONLY_TOOL_VIRTUAL_LINE_CHARS))
    out: List[str] = []
    for line in raw.splitlines(keepends=True):
        newline = ""
        if line.endswith("\r\n"):
            body = line[:-2]
            newline = "\r\n"
        elif line.endswith("\n") or line.endswith("\r"):
            body = line[:-1]
            newline = line[-1]
        else:
            body = line
        if body == "":
            out.append(line)
            continue
        for i in range(0, len(body), limit):
            chunk = body[i : i + limit]
            if i + limit < len(body):
                chunk += "\n"
            else:
                chunk += newline
            out.append(chunk)
    return "".join(out) if out else raw


def compute_context_tokens_for_session(
    session_id: str,
    tool_definitions: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    与 react_node 中发往模型前的整包输入 token 估算一致；不依赖前端缓存。

    不含仅在循环中途临时插入的系统条目不包含在内（与稳定快照相比误差通常很小）。
    """
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "invalid session_id"}
    if _runtime_v2_is_primary():
        llm_history_dicts = _load_runtime_v2_model_history_dicts(sid)
        key_context = _load_runtime_v2_context_summary(sid)
    else:
        try:
            _sid, _dialogue, _wm, llm_history_dicts, key_context, _md = session_manager.get_or_create_session(sid)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    llm_history = [_dict_to_message(m) for m in visible_history(llm_history_dicts, sid)]
    try:
        prompt_language = normalize_prompt_language(
            (session_manager._load_metadata(sid) or {}).get("prompt_language")
        )
    except Exception:
        prompt_language = "zh-CN"
    token_mode = get_context_token_mode()
    if token_mode == "calculated":
        full_input_est = estimate_full_input_tokens_for_llm_history(
            sid,
            llm_history,
            key_context or "",
            prompt_language,
            tools=tool_definitions,
        )
        token_source = "local_calculated"
    else:
        full_input_est, token_source = estimate_hybrid_input_tokens_for_llm_history(
            sid,
            llm_history,
            key_context or "",
            prompt_language,
            tools=tool_definitions,
        )
    _client, active_model, _max_out, active_context_window = resolve_executor_config_for_session(
        sid
    )
    return {
        "ok": True,
        "estimated": int(full_input_est),
        "threshold": int(active_context_window),
        "model": active_model,
        "source": "runtime_v2_projection" if _runtime_v2_is_primary() else "legacy_history",
        "token_source": token_source,
        "token_mode": token_mode,
        "breakdown": compute_context_breakdown_for_llm_history(
            sid,
            key_context or "",
            prompt_language,
            tool_definitions,
            full_input_est,
        ),
    }


def _leading_system_messages(messages: List[Any]) -> List[Any]:
    """The leading run of system messages of one assembled request.

    Only that run is the system prompt; a system note injected mid-history stays
    with the conversation lane, matching the DSH rule that everything except the
    prompt is priced as messages.
    """
    end = 0
    for message in messages or []:
        if not isinstance(message, SystemMessage):
            break
        end += 1
    return list(messages[:end])


def compute_context_breakdown_for_llm_history(
    session_id: str,
    key_context: str,
    language: str = "zh-CN",
    tools: Optional[List[Dict[str, Any]]] = None,
    total_tokens: Optional[int] = None,
) -> Dict[str, int]:
    """Breakdown of the request this module would assemble from a stored session.

    Builds exactly the system prefix of ``estimate_full_input_tokens_for_llm_history``
    (static segments + the key_context body) so the three lanes describe the same
    package the meter's total came from.
    """
    sid = str(session_id or "").strip()
    try:
        session_meta = (session_manager._load_metadata(sid) or {}) if sid else {}
    except ValueError:
        session_meta = {}  # Token previews also support an unsaved session.
    kc_body = key_context_body_for_system_prompt(key_context or "")
    static_segments = _build_static_segments_for_session(sid, session_meta, language)
    system_messages: List[Any] = [SystemMessage(content=s) for s in static_segments]
    if kc_body:
        system_messages.append(SystemMessage(content=kc_body))
    return build_context_breakdown(system_messages, total_tokens, tools)


def backfill_context_breakdown_for_session(
    session_id: str,
    total_tokens: Optional[int],
    tool_definitions: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, int]]:
    """Price the three lanes for a checkpoint that recorded only a total.

    Context checkpoints written before the breakdown existed, and snapshots of
    sessions that have not run since, carry ``estimated`` alone. The meter reads
    such a snapshot on session open, so without this the panel would stay empty
    until the next request. The stored total is never recomputed or replaced --
    only the composition is added, and any failure returns None so the caller
    keeps serving the snapshot unchanged.
    """
    sid = str(session_id or "").strip()
    if not sid:
        return None
    try:
        if _runtime_v2_is_primary():
            key_context = _load_runtime_v2_context_summary(sid)
        else:
            _sid, _dialogue, _wm, _history, key_context, _md = session_manager.get_or_create_session(sid)
        try:
            prompt_language = normalize_prompt_language(
                (session_manager._load_metadata(sid) or {}).get("prompt_language")
            )
        except Exception:
            prompt_language = "zh-CN"
        return compute_context_breakdown_for_llm_history(
            sid,
            key_context or "",
            prompt_language,
            tool_definitions,
            total_tokens,
        )
    except Exception as exc:
        logger.warning("Context breakdown backfill failed for %s: %s", sid, exc)
        return None


def get_context_token_mode(value: Any = None) -> str:
    raw = value
    if raw is None or str(raw).strip() == "":
        raw = os.getenv("CONTEXT_TOKEN_MODE", os.getenv("CONTEXT_TOKEN_ACCOUNTING_MODE", "hybrid"))
    mode = str(raw or "").strip().lower()
    if "#" in mode:
        mode = mode.split("#", 1)[0].strip()
    if mode:
        mode = mode.split()[0]
    if mode in {"calculated", "compute", "pure", "pure_compute"}:
        return "calculated"
    return "hybrid"

# ==================== 辅助函数：实时持久化 ====================
def _persist_session_messages(state: State) -> None:
    """Persist the current model/work/context state if this run owns the fence."""
    if _runtime_v2_is_primary():
        state["dialogue"] = derive_dialogue_from_assistant_history(state["llm_history"])
        # Model messages have their own fresh fence check and durable commit.
        # With an unchanged summary this path writes nothing; do not open the
        # ownership file again merely to rediscover that no write is needed.
        # A real summary commit checks its fence below, before any disk access.
        _runtime_v2_commit_context_summary(state)
        return
    if not _state_run_has_write_fence(state):
        logger.info("suppressed stale run persistence: session=%s run=%s", state.get("session_id"), state.get("_runtime_v2_run_id"))
        return
    state["dialogue"] = derive_dialogue_from_assistant_history(state["llm_history"])
    _materialize_lazy_work_messages(state)
    session_manager.update_session(
        state["session_id"],
        [_message_to_dict(m) for m in state["work_messages"]],
        [_message_to_dict(m) for m in state["llm_history"]],
        state.get("key_context", ""),
        dialogue_history=session_manager.dialogue_dicts_from_ui_events_file(state["session_id"]),
        **history_options(state),
    )


def _persist_state(state: State):
    """实时保存当前会话的所有状态到磁盘。"""
    try:
        _persist_session_messages(state)
    except Exception as e:
        logger.warning(f"实时持久化失败: {e}")
        if _runtime_v2_is_primary():
            raise


def _assistant_tool_call_ids(msg: Any) -> List[str]:
    if not isinstance(msg, AssistantMessage):
        return []
    tool_calls = getattr(msg, "tool_calls", None)
    if not isinstance(tool_calls, list) or not tool_calls:
        return []
    ids: List[str] = []
    for idx, tc in enumerate(tool_calls):
        if isinstance(tc, dict):
            raw = tc.get("id") or tc.get("tool_call_id") or ""
        else:
            raw = getattr(tc, "id", "") or getattr(tc, "tool_call_id", "") or ""
        tid = str(raw or "").strip()
        ids.append(tid or f"__missing_tool_call_id_{idx}")
    return ids


def _drop_orphan_tool_messages(messages: List[Any]) -> tuple[List[Any], List[int]]:
    """Drop ToolMessage rows not owned by the immediately preceding assistant step.

    Providers require each tool result to directly answer a tool call from the
    preceding assistant message.  Legacy token-tail truncation could retain the
    result while dropping that assistant; keeping the orphan makes the whole
    request invalid.  Missing results are handled separately by the existing
    unclosed-tool-call sanitizer.
    """
    src = list(messages or [])
    out: List[Any] = []
    dropped: List[int] = []
    active_ids: Optional[set[str]] = None
    seen_ids: set[str] = set()
    for idx, msg in enumerate(src):
        if isinstance(msg, ToolMessage):
            tool_id = str(getattr(msg, "tool_call_id", "") or "").strip()
            if active_ids is not None and tool_id in active_ids and tool_id not in seen_ids:
                out.append(msg)
                seen_ids.add(tool_id)
            else:
                dropped.append(idx)
            continue

        active_ids = None
        seen_ids = set()
        out.append(msg)
        ids = _assistant_tool_call_ids(msg)
        if ids:
            active_ids = set(ids)
    return out, dropped


def _has_invalid_tool_calls(tool_calls: Any) -> bool:
    return isinstance(tool_calls, list) and any(
        not isinstance(call, dict)
        or not str(call.get("name") or "").strip()
        or not str(call.get("id") or "").strip()
        for call in tool_calls
    )


def _remove_invalid_assistant_history(messages: List[Any]) -> tuple[List[Any], bool]:
    """Remove empty replies and malformed tool turns before they reach the API.

    A mixed batch can contain calls already executed in an older run.  Keep
    those identifiable calls and their matching results, but never forward an
    empty tool name/id or a result attached to one.
    """
    out: List[Any] = []
    changed = False
    allowed_result_ids: Optional[set[str]] = None
    for msg in messages:
        if isinstance(msg, ToolMessage) and allowed_result_ids is not None:
            if str(getattr(msg, "tool_call_id", "") or "").strip() in allowed_result_ids:
                out.append(msg)
            else:
                changed = True
            continue
        allowed_result_ids = None
        if isinstance(msg, AssistantMessage):
            calls = getattr(msg, "tool_calls", None)
            if _has_invalid_tool_calls(calls):
                valid_calls = [
                    call for call in calls
                    if isinstance(call, dict)
                    and str(call.get("name") or "").strip()
                    and str(call.get("id") or "").strip()
                ]
                allowed_result_ids = {str(call["id"]).strip() for call in valid_calls}
                changed = True
                if valid_calls:
                    out.append(msg.model_copy(update={"tool_calls": valid_calls}))
                continue
            if not calls and not str(getattr(msg, "content", "") or "").strip():
                changed = True
                continue
        out.append(msg)
    return out, changed


def _persist_orphan_cleanup_after_outgoing_detection(
    state: State,
    work_messages: List[Any],
    llm_history: List[Any],
) -> tuple[List[Any], List[Any]]:
    """Repair durable histories only after the actual outgoing turns prove dirty."""
    clean_llm, llm_orphans = _drop_orphan_tool_messages(llm_history)
    clean_work, work_orphans = _drop_orphan_tool_messages(work_messages)
    if not llm_orphans and not work_orphans:
        return work_messages, llm_history
    state["work_messages"] = clean_work
    state["llm_history"] = clean_llm
    state["dialogue"] = derive_dialogue_from_assistant_history(clean_llm)
    state.pop("_prompt_turn_cache", None)
    logger.warning(
        "Persisted orphan tool cleanup after outgoing validation: session=%s "
        "llm_orphans=%s work_orphans=%s",
        state.get("session_id"),
        llm_orphans,
        work_orphans,
    )
    _persist_state_with_model_replace(
        state, clean_llm, "sanitize_orphan_tools_before_api"
    )
    return clean_work, clean_llm


def _load_runtime_v2_model_history_dicts(session_id: str) -> List[Dict[str, Any]]:
    from runtime_v2 import RuntimeModelProjection

    # An empty projection is a valid new session. A projection exception is
    # not: converting it to [] would send an API request with silently lost
    # context and can permanently fork the model history.
    return RuntimeModelProjection(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
    ).read_message_dicts(session_id)


def _load_runtime_v2_run_bootstrap(session_id: str) -> Dict[str, Any]:
    """Load the V2 context summary and model history from one projection."""
    from runtime_v2 import RuntimeModelProjection

    bootstrap = RuntimeModelProjection(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
    ).read_run_bootstrap(session_id)
    if bootstrap.get("subagent_scope") and bootstrap["subagent_scope"] != actor_scope(session_id):
        return {**bootstrap, "context_summary": ""}
    return bootstrap


def _llm_request_context(session_id: str) -> LLMRequestContext:
    sid = str(session_id or "").strip()
    values: Dict[str, Any] = {
        "session_id": sid,
        "history_generation": 0,
        "purpose": LLMRequestPurpose.MAIN.value,
    }
    if _runtime_v2_is_primary() and sid:
        try:
            from runtime_v2 import RuntimeModelProjection

            values.update(
                RuntimeModelProjection(
                    session_manager.sessions_dir,
                    path_resolver=session_manager._get_session_path,
                ).read_request_context(sid)
            )
        except Exception:
            logger.warning(
                "Runtime V2 LLM request context read failed for %s",
                sid,
                exc_info=True,
            )
    checkpoint = values.get("responses_compaction")
    if isinstance(checkpoint, dict) and checkpoint:
        checkpoint = dict(checkpoint)
        tag = checkpoint.pop("subagent_scope", None)
        from session_permissions import get_turn_actor
        current = get_turn_actor(sid)
        legacy_local = tag is None and local_owner(current)
        values["responses_compaction"] = checkpoint if legacy_local or (tag and tag == actor_scope(sid)) else {}
    return LLMRequestContext.from_value(values)


def _responses_compacted_input_estimate(
    client: Any,
    model: str,
    request_context: LLMRequestContext,
    full_input_estimate: int,
) -> Optional[int]:
    raw = request_context.responses_compaction
    if not isinstance(raw, Mapping) or not raw:
        return None
    candidate_getter = getattr(client, "next_candidate", None)
    if not callable(candidate_getter):
        candidate_getter = getattr(client, "current_candidate", None)
    candidate = candidate_getter() if callable(candidate_getter) else {}
    transport = candidate.get("transport") if isinstance(candidate, dict) else None
    issuer = str(getattr(transport, "issuer", "") or "")
    active_model = str(
        candidate.get("model") if isinstance(candidate, dict) else ""
    ) or str(model or "")
    if (
        str(raw.get("issuer") or "") != issuer
        or str(raw.get("model") or "") != active_model
        or int(raw.get("source_history_generation") or 0)
        != int(request_context.history_generation)
    ):
        return None
    source_tokens = int(raw.get("source_estimated_tokens") or 0)
    usage = raw.get("usage") if isinstance(raw.get("usage"), Mapping) else {}
    compacted_tokens = int(
        usage.get("completion_tokens")
        or usage.get("output_tokens")
        or 0
    )
    if compacted_tokens <= 0:
        compacted_items = raw.get("compacted_output_items")
        if isinstance(compacted_items, list) and compacted_items:
            compacted_tokens = max(
                1,
                len(
                    json.dumps(
                        compacted_items,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=str,
                    )
                )
                // 4,
            )
    if source_tokens <= 0 or compacted_tokens <= 0:
        return None
    return max(0, int(full_input_estimate) - source_tokens) + compacted_tokens


def _load_runtime_v2_context_summary(session_id: str) -> str:
    from runtime_v2 import SnapshotStore

    snapshot = SnapshotStore(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
    ).read_consistent_view(session_id)
    context = snapshot.get("context") if isinstance(snapshot, dict) else {}
    summary = context.get("summary") if isinstance(context, dict) else {}
    if isinstance(summary, dict):
        if summary.get("subagent_scope") and summary["subagent_scope"] != actor_scope(session_id):
            return ""
        return str(summary.get("summary") or "")
    return ""


def _load_key_context_for_run(session_id: str) -> str:
    if _runtime_v2_is_primary():
        return _load_runtime_v2_context_summary(session_id)
    key_context = session_manager._load_key_context(session_id)
    migrated = _workflow_callbacks().call(
        "migrate_key_context", session_id, key_context
    )
    return str(migrated) if migrated is not None else key_context


def _load_model_history_dicts_v2_primary(session_id: str, *, reconcile_legacy: bool) -> List[Dict[str, Any]]:
    if _runtime_v2_is_primary():
        return _load_runtime_v2_model_history_dicts(session_id)
    if reconcile_legacy:
        session_manager.reconcile_llm_work_to_ui_user_count(session_id, include_work=False)
    return session_manager._load_llm_history(session_id)


def _load_work_history_dicts_for_run(session_id: str) -> List[Dict[str, Any]]:
    if _runtime_v2_is_primary():
        return []
    return session_manager._load_work_messages(session_id)


def _pre_api_timing_mark(timings: Dict[str, int], name: str, start: float) -> None:
    timings[name] = int(max(0.0, (time.perf_counter() - start) * 1000.0))


# Diagnostic sub-spans are intentionally retained in ``events`` but must not be
# added to the phase total: each is already covered by an enclosing exclusive
# span.  Keeping this rule in one helper prevents logs and execution_metrics from
# silently using different totals as new probes are added.
_PRE_API_NESTED_TIMINGS = frozenset({
    "build_messages",                 # static_segments + turn_cache
    "static_segments_build",          # inside static_segments
    "before_round_callback",          # inside before_round
    "before_round_lookup",            # inside before_round
    "before_round_reminder_persist",  # inside before_round
    "tool_registry_revision",         # inside registry hit/build span
    "context_tokens_emit",            # inside post_config_setup
    "context_policy_decision",         # inside post_config_setup
    "context_policy_run",              # inside post_config_setup
    "model_config_client",             # inside resolve_model_config
    "model_config_language",           # inside resolve_model_config
    "model_config_request_context",    # inside resolve_model_config
    "model_config_compaction",         # inside resolve_model_config
    "model_config_thread_cpu",         # diagnostic, not wall time
    "tool_registry_total",            # diagnostic inclusive registry envelope
})


def _pre_api_timing_total(timings: Mapping[str, Any]) -> int:
    return int(sum(
        int(value or 0)
        for name, value in timings.items()
        if name not in _PRE_API_NESTED_TIMINGS
    ))


# Process-level cache for the static system prompt segments, keyed by
# (session_id, is_subagent, has_inherited_segments).  Each value carries the
# revision it was built at, so a revision drift (skill toggle, plugin change)
# can serve the last-known-good segments while rebuilding off the critical
# path (stale-while-revalidate).
_STATIC_SEGMENTS_PROCESS_CACHE: Dict[tuple, tuple] = {}
_STATIC_SEGMENTS_REBUILD_INFLIGHT: set = set()


def _request_system_messages(state: State, contents: List[str]) -> List[Any]:
    """Keep unchanged system-prefix identities for the incremental request caches."""
    key = tuple(contents)
    cached = state.get("_request_system_message_cache")
    if (isinstance(cached, tuple) and len(cached) == 2 and cached[0] == key
            and all(message.content == content for message, content in zip(cached[1], key))):
        return list(cached[1])
    messages = tuple(SystemMessage(content=content) for content in key)
    state["_request_system_message_cache"] = (key, messages)
    return list(messages)


def _build_static_segments_for_session(
    session_id: str,
    session_meta: Any,
    prompt_language: str,
) -> tuple[str, ...]:
    """Build static system segments exactly as the inline pre_api path would."""

    from session_system_context import assemble_session_system_segments, effective_system_context_mode

    from session_control.configuration import apply_metadata
    metadata = apply_metadata(session_id, session_meta if isinstance(session_meta, dict) else {})
    replacement = effective_system_context_mode(metadata) == "replace"
    env_static = build_env_static(session_id or None, language=prompt_language)
    segments = tuple(build_static_system_segments(
        get_skills_catalog(), env_static, prompt_language, include_identity=not replacement,
    ))

    return assemble_session_system_segments(
        segments, env_static, metadata,
    )


def _session_static_cache_key(session_id: str, session_meta: dict) -> tuple:
    from session_system_context import system_context_revision

    return (
        session_id,
        str(session_work_root(session_meta)),
        bool(session_meta.get("is_subagent")),
        isinstance(session_meta.get("fork_runtime_config"), dict)
        and bool(session_meta["fork_runtime_config"].get("system_segments")),
        # Explicit edits must bypass stale-while-revalidate immediately.
        system_context_revision(session_meta),
    )


def warm_prompt_build_path(prompt_language: str = "zh-CN") -> None:
    """Pre-build the session-independent parts of the first request's prompt.

    A fresh process builds the skills catalog and the environment block on the
    first request; measured cold that is ~235 ms of directory walks and stat
    calls (skills catalog alone ~198 ms, env block ~36 ms). Both are cached
    process-wide and are the same for every session, so warming them at startup
    moves that cost off the user's first message. ``_STATIC_SEGMENTS_PROCESS_CACHE``
    is keyed by session id and cannot be pre-seeded, so the segment assembly
    itself (~25 ms) still runs once per session.

    Safe to call repeatedly and safe to fail: every step is cache-backed and a
    failure only leaves the work for the first request, as before.
    """
    try:
        started = time.perf_counter()
        get_skills_catalog()
        build_env_static(None, language=prompt_language)
        prompt_template_revision(prompt_language)
        logger.info(
            "prompt build path warmed ms=%.0f language=%s",
            (time.perf_counter() - started) * 1000.0,
            prompt_language,
        )
    except Exception:
        logger.debug("prompt build path warm-up failed", exc_info=True)


def _schedule_static_segments_rebuild(
    state: State,
    session_meta: Any,
    prompt_language: str,
    target_revision: tuple,
    static_key: tuple,
) -> None:
    """Rebuild the static system segments off the critical path.

    Called when the cached segments' revision no longer matches.  The rebuild
    lands in ``_STATIC_SEGMENTS_PROCESS_CACHE`` for the next request; only one
    rebuild per cache key is in flight at a time.
    """
    if static_key in _STATIC_SEGMENTS_REBUILD_INFLIGHT:
        return
    _STATIC_SEGMENTS_REBUILD_INFLIGHT.add(static_key)
    sid = str(state.get("session_id") or "")
    rebuild_meta = dict(session_meta) if isinstance(session_meta, Mapping) else None

    async def _rebuild() -> None:
        started = time.perf_counter()
        try:
            segments = await asyncio.to_thread(
                _build_static_segments_for_session, sid, rebuild_meta, prompt_language
            )
            _STATIC_SEGMENTS_PROCESS_CACHE[static_key] = (target_revision, segments)
            logger.info(
                "background static segments rebuilt: session=%s ms=%d",
                sid,
                int((time.perf_counter() - started) * 1000),
            )
        except Exception as exc:
            logger.warning(
                "background static segments rebuild failed: session=%s error=%s",
                sid,
                exc,
            )
        finally:
            _STATIC_SEGMENTS_REBUILD_INFLIGHT.discard(static_key)

    state["_static_segments_revalidate_task"] = asyncio.create_task(_rebuild())


def _pre_api_timing_log(session_id: str, timings: Dict[str, int], **extra: Any) -> None:
    try:
        total = _pre_api_timing_total(timings)
        parts = [f"{k}={int(v)}ms" for k, v in timings.items()]
        # Token-count path counters (how many were exact/prefix/full, and at which
        # call site). Printed without a "ms" suffix so they are not mistaken for
        # timings, and reported per round so a "full" pass is visible next to the
        # time it caused.
        for name in ("exact", "prefix", "full", "full_chars", "blocks", "block_encoded_chars"):
            if name in extra:
                parts.append(f"tok_{name}={extra.pop(name)}")
        sites = {k: v for k, v in extra.items() if ":" in str(k)}
        for k in sorted(sites):
            parts.append(f"tok_{k}={extra.pop(k)}")
        for k, v in extra.items():
            parts.append(f"{k}={v}")
        logger.info("pre_api_timing session=%s total=%sms %s", session_id, total, " ".join(parts))
    except Exception:
        logger.debug("pre_api_timing log failed", exc_info=True)


def _gc_probe_extras(state: State) -> Dict[str, Any]:
    """Gen2/GC deltas and the next callback's scheduling delay for this round."""
    extras: Dict[str, Any] = {}
    round_gap = int(state.get("_last_round_gap_ms") or 0)
    if round_gap:
        extras["round_gap_ms"] = round_gap
    anchor = state.pop("_gc_round_anchor", None)
    loop_probe = state.pop("_loop_callback_probe", None)
    if isinstance(loop_probe, dict) and loop_probe.get("delay_ms") is not None:
        extras["loop_callback_delay_ms"] = int(loop_probe["delay_ms"])
    if not anchor:
        return extras
    try:
        stats = gc.get_stats()
        extras["gc2_runs"] = max(0, int(stats[2]["collections"]) - int(anchor[0]))
        extras["gc2_objs"] = max(0, int(stats[2]["collected"]) - int(anchor[1]))
        extras["gc0_runs"] = max(0, int(stats[0]["collections"]) - int(anchor[2]))
    except Exception:
        pass
    return extras


def _timing_ms(start: float, end: Optional[float] = None) -> int:
    if end is None:
        end = time.perf_counter()
    return int(max(0.0, (end - start) * 1000.0))


def _pipeline_timing_log(label: str, session_id: str, timings: Dict[str, int], **extra: Any) -> None:
    try:
        total = int(sum(int(v or 0) for v in timings.values()))
        parts = [f"{k}={int(v)}ms" for k, v in timings.items()]
        for k, v in extra.items():
            parts.append(f"{k}={v}")
        logger.info("%s session=%s total=%sms %s", label, session_id, total, " ".join(parts))
    except Exception:
        logger.debug("%s log failed", label, exc_info=True)


def _pipeline_step_timing_log(label: str, session_id: str, step: str, ms: int, **extra: Any) -> None:
    # Step timings are accumulated by the caller and emitted through the
    # corresponding phase-level *_timing log. Keep this as a compatibility
    # shim for older call sites without adding one log line per step.
    return


def _llm_stream_timing_log(
    session_id: str,
    react_iter: int,
    model: str,
    timings: List[Dict[str, Any]],
) -> None:
    if not timings:
        return
    try:
        parts: List[str] = []
        total_since_api = 0
        for item in timings:
            step = str(item.get("step") or "").strip()
            if not step:
                continue
            try:
                ms_since_api_start = int(float(item.get("ms_since_api_start") or 0))
            except Exception:
                ms_since_api_start = 0
            total_since_api = max(total_since_api, ms_since_api_start)
            extras: List[str] = []
            for k, v in item.items():
                if k in {"step", "ms_since_api_start", "model"} or v is None:
                    continue
                extras.append(f"{k}={v}")
            detail = f"{step}@{max(0, ms_since_api_start)}ms"
            if extras:
                detail += "(" + ",".join(extras) + ")"
            parts.append(detail)
        if not parts:
            return
        logger.info(
            "llm_stream_timing session=%s react_iter=%s total_since_api=%sms model=%s steps=%s",
            session_id,
            int(react_iter),
            max(0, total_since_api),
            redact_sensitive_tool_text(str(model or "")),
            " ".join(parts),
        )
    except Exception:
        logger.debug("llm_stream_timing log failed", exc_info=True)


def _runtime_v2_react_transaction_timeout_seconds() -> Optional[float]:
    from runtime_v2 import runtime_v2_react_transaction_timeout_seconds

    return runtime_v2_react_transaction_timeout_seconds()


def _runtime_v2_react_history_ops():
    from runtime_v2 import RuntimeHistoryOps

    return RuntimeHistoryOps(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
        transaction_timeout_seconds=_runtime_v2_react_transaction_timeout_seconds(),
    )


@local_operation("model_commit", slow_ms=50)
def _runtime_v2_append_model_message(state: State, msg: Any) -> Any:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return
    if not _state_run_has_write_fence(state):
        return
    t0 = time.perf_counter()
    role = ""
    try:
        t_pre_dict = time.perf_counter()
        data = _message_to_dict(msg)
        t_post_dict = time.perf_counter()
        msg_type = str(data.get("type") or "").strip()
        role = {
            "human": "user",
            "llm": "assistant",
            "ai": "assistant",
            "agent": "assistant",
        }.get(msg_type, msg_type)
        if role not in {"user", "assistant", "tool", "system"}:
            return
        payload = dict(data)
        content = payload.pop("content", "") or ""
        payload.pop("type", None)
        run_id = str(state.get("_runtime_v2_run_id") or "").strip()
        if run_id:
            payload["run_id"] = run_id
        t_pre_call = time.perf_counter()
        state["_runtime_stage"] = "persist_model_message"
        logger.info(
            "runtime_v2_write_started session=%s op=append_model_message role=%s",
            sid,
            role,
        )
        committed = _runtime_v2_react_history_ops().append_model_message(
            sid,
            role,
            content,
            **payload,
        )
        t_post_call = time.perf_counter()
        if role == "tool":
            state["_last_tool_result_committed_perf"] = t_post_call
        step_dict_ms = _timing_ms(t_pre_dict, t_post_dict)
        step_outer_overhead_ms = _timing_ms(t_post_dict, t_pre_call)
        step_inner_total_ms = _timing_ms(t_pre_call, t_post_call)
        logger.info(
            "runtime_v2_write_timing session=%s op=append_model_message role=%s ms=%s "
            "step_dict_ms=%s step_outer_overhead_ms=%s step_inner_total_ms=%s",
            sid,
            role,
            _timing_ms(t0),
            step_dict_ms,
            step_outer_overhead_ms,
            step_inner_total_ms,
        )
        state["_runtime_stage"] = "react"
        return committed
    except Exception as exc:
        state["_runtime_stage"] = "react"
        logger.warning("Runtime V2 model append failed for %s: %s", sid, exc)
        raise


from session_lifecycle import (
    AUTO_RESUME_INTERRUPT_REASONS,
    MANUAL_STOP_INTERRUPT_REASONS,
)


def _interrupt_terminal_text(session_id: str, *, parent: bool = False) -> str:
    try:
        reason = str(session_manager.get_interrupt_reason(session_id) or "unspecified").strip().lower()
    except Exception:
        reason = "unspecified"
    if reason in MANUAL_STOP_INTERRUPT_REASONS:
        return "任务已由用户中断（父会话）。" if parent else "任务已由用户中断。"
    if reason == "plugin_disabled":
        return "发起本次任务的插件已停用，任务已中止；请重新启用插件后重发消息继续。"
    if reason in AUTO_RESUME_INTERRUPT_REASONS:
        # 非用户中断不一定是进程停止/重启（连接断开同样会走到这里），文案不得误导归因；
        # 仅当 reason 命中 _runtime_v2_auto_resume_pending 白名单时，服务恢复后才会自动继续。
        return "任务因运行中断而暂停，服务恢复后会自动继续；若长时间未恢复，可重新发送消息继续。"
    return "任务因运行中断而中止，不会自动继续；请重新发送消息继续。"


def _mark_run_terminal_unread(session_id: str, event_type: str, run_id: str = "") -> None:
    """Update result attention only after the durable run terminal commits."""

    if event_type != "run_finished":
        session_manager.mark_session_unread_result(
            session_id,
            status="failed",
            run_id=run_id,
        )
        return
    try:
        from agent_goal import goal_enabled, goal_result_status, manager_for

        goal = manager_for(session_manager).get(session_id) if goal_enabled() else None
        result_status = goal_result_status(goal)
    except Exception:
        result_status = None
    from session_activity import background_work_snapshot

    if result_status != "failed" and any(
        background_work_snapshot(session_manager).get(session_id, {}).values()
    ):
        result_status = "pending"
    if result_status == "pending":
        session_manager.clear_session_unread_result(session_id)
    else:
        session_manager.mark_session_unread_result(
            session_id,
            status=result_status or "success",
            run_id=run_id,
        )


def _runtime_v2_commit_user_turn(
    state: State,
    msg: Any,
    *,
    ui_content: str,
    ui_type: str = "user",
    operation_id: str = "",
    ui_metadata: Optional[Dict[str, Any]] = None,
) -> bool:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return False
    try:
        data = _message_to_dict(msg)
        model_content = data.pop("content", "") or ""
        data.pop("type", None)
        ui_event_metadata = dict(ui_metadata or {})
        from attachments.request_budget import walk_images
        attachments = [block["attachment"] for block in walk_images(model_content)]
        if attachments:
            ui_event_metadata["attachments"] = attachments
            data["attachments"] = attachments
        if ui_type == "user_steer":
            op_id = str(operation_id or "").strip()
            if op_id:
                ui_event_metadata.setdefault("steer_id", op_id)
                try:
                    steer_status = get_session_steer(sid, steer_id=op_id)
                    steer_item = steer_status.get("item") if isinstance(steer_status.get("item"), dict) else {}
                except Exception:
                    steer_item = {}
                if steer_item:
                    ui_event_metadata.setdefault("client_id", str(steer_item.get("client_id") or ""))
                    ui_event_metadata.setdefault("steer_mode", str(steer_item.get("mode") or "interrupt"))
                    steer_src = _normalize_run_source(steer_item.get("source"))
                    if steer_src:
                        ui_event_metadata.setdefault("steer_source", steer_src)
            for key in ("steer_id", "client_id", "steer_mode", "steer_source"):
                value = str(ui_event_metadata.get(key) or "").strip()
                if value:
                    data[key] = value
        else:
            run_source = _normalize_run_source(state.get("_run_source"))
            if run_source:
                ui_event_metadata.setdefault("source", run_source)
        run_id = str(state.get("_runtime_v2_run_id") or "").strip()
        data.update(ui_event_metadata)
        # Admission/hooks can yield after a claim. Serialize the final owner
        # check and the durable write with fence replacement. Do not look up
        # inbox metadata inside this section (that would invert lock order).
        fenced = bool(operation_id and _steer_control_from_state(state))
        with _steer_transaction(sid) if fenced else nullcontext():
            if fenced and not _state_run_has_write_fence(state):
                raise asyncio.CancelledError()
            committed_event = _runtime_v2_react_history_ops().commit_user_turn(
                sid,
                model_content,
                ui_content=ui_content,
                ui_type=ui_type,
                operation_id=operation_id or (f"user:{run_id}" if run_id else ""),
                run_id=run_id or None,
                model_payload=data,
            )
        state["_last_user_turn_was_deduplicated"] = committed_event is None and bool(operation_id)
        if ui_type == "user" and committed_event is not None:
            state["_runtime_v2_user_turn_seq"] = int(getattr(committed_event, "seq", 0) or 0)
            state["_runtime_v2_user_turn_started_at"] = str(getattr(committed_event, "timestamp", "") or "")
        side_effects = getattr(session_manager, "_apply_appended_ui_event_side_effects", None)
        side_effect_event = {
            "type": ui_type,
            "content": ui_content,
            "steer": ui_type == "user_steer",
            **{key: value for key, value in ui_event_metadata.items() if value not in (None, "")},
        }
        if callable(side_effects):
            side_effects(sid, side_effect_event)
        else:
            # Lightweight/test SessionManager implementations may expose only
            # append_ui_event. Production uses the side-effect-only path above
            # to avoid duplicating the already committed Runtime V2 event.
            append_ui = getattr(session_manager, "append_ui_event", None)
            if callable(append_ui):
                append_ui(sid, side_effect_event)
        return True
    except Exception as exc:
        logger.warning("Runtime V2 atomic user turn commit failed for %s: %s", sid, exc)
        raise


def _normalize_run_source(value: Optional[str]) -> str:
    return str(value or "").strip().lower()


_IM_ORIGIN_PREFIXES = ("sugar-assistant", "feishu-transport", "im:", "im-")
_IM_CREATED_BY_PREFIXES = ("sugar:", "feishu-transport")
_IM_CONTEXT_MARKERS = (
    "[当前对话身份]",
    "即时通讯在场与表达规范",
    "[应用：QQ]",
    "[应用：微信]",
    "[应用：飞书]",
    "sugar_send_file",
    "sugar_notify",
)
_DESKTOP_TURN_IM_GUIDANCE = (
    "[当前轮次来源：本机桌面端]\n"
    "本轮消息来自本机桌面端/WebUI（而非飞书/微信/QQ 等外部即时通讯应用），用户就在电脑前直接查看本会话。\n"
    "- 请直接在本对话回复或展示本地文件/图片结果，不要假定用户在手机端。\n"
    "- 即使会话人设或历史消息里提到了 QQ/微信/飞书，也仅代表该会话关联过外部应用，不代表本轮来自外部应用。\n"
    "- 除非用户在本轮明确要求发送到某个外部应用，否则不要调用 `sugar_send_file` / `sugar_notify` 等外部发送工具把结果推送到绑定的 IM。"
)


def _is_im_associated_session(session_meta: Optional[Mapping[str, Any]]) -> bool:
    """Return True when session metadata indicates an IM-bound or IM-origin session."""
    if not isinstance(session_meta, Mapping):
        return False
    origin = str(session_meta.get("origin") or "").strip().lower()
    if origin.startswith(_IM_ORIGIN_PREFIXES):
        return True
    created_by = str(session_meta.get("created_by") or "").strip().lower()
    if created_by.startswith(_IM_CREATED_BY_PREFIXES):
        return True
    try:
        from session_system_context import effective_system_context

        sys_ctx = effective_system_context(session_meta)
    except Exception:
        sys_ctx = str(session_meta.get("system_context") or "")
    return bool(sys_ctx and any(marker in sys_ctx for marker in _IM_CONTEXT_MARKERS))


def _desktop_turn_im_source_guidance(
    state: Optional[Mapping[str, Any]],
    session_meta: Optional[Mapping[str, Any]],
) -> str:
    """Per-request notice when a desktop/WebUI turn runs inside an IM-associated session."""
    run_source = _normalize_run_source((state or {}).get("_run_source"))
    if run_source not in {"desktop", "webui"}:
        return ""
    if not _is_im_associated_session(session_meta):
        return ""
    return _DESKTOP_TURN_IM_GUIDANCE


def _latest_chat_run_source(session_id: str) -> str:
    """Return the explicit ``source`` of the latest non-steer user turn or chat run."""
    sid = str(session_id or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return ""
    try:
        event_log = _runtime_v2_react_history_ops().event_log
        events = event_log.read_all(sid)
    except Exception:
        return ""
    for event in reversed(events):
        etype = str(getattr(event, "type", "") or "")
        payload = dict(getattr(event, "payload", {}) or {})
        if etype == "user_turn_committed":
            if str(payload.get("ui_type") or "user") == "user_steer":
                continue
            source = _normalize_run_source(payload.get("source"))
            if source:
                return source
        elif etype == "run_started":
            if str(payload.get("mode") or "").strip().lower() == "chat":
                return _normalize_run_source(payload.get("source"))
    return ""


def _latest_official_user_turn_id(session_id: str) -> str:
    """Return the durable id of the latest non-steer user turn.

    A turn starts only at a visible user message. ``user_steer`` records are
    deliberately skipped so continuations, follow-ups and child work keep the
    same change-review baseline until the next ordinary user input.
    """
    sid = str(session_id or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return ""

    def official_turn_id(event: Any) -> str:
        if str(getattr(event, "type", "") or "") not in {"message_user", "user_turn_committed"}:
            return ""
        payload = dict(getattr(event, "payload", {}) or {})
        if str(payload.get("ui_type") or "user") == "user_steer":
            return ""
        if payload.get("turn_id"):
            return str(payload["turn_id"])
        run_id = str(getattr(event, "run_id", "") or "").strip()
        if run_id:
            return run_id
        seq = getattr(event, "seq", None)
        return f"turn:{seq}" if seq is not None else ""

    try:
        event_log = _runtime_v2_react_history_ops().event_log
        reader = getattr(event_log, "read_tail_window", None)
        if callable(reader):
            events, _ = reader(sid, max_bytes=2 * 1024 * 1024, max_events=4000)
            for event in reversed(events):
                turn_id = official_turn_id(event)
                if turn_id:
                    return turn_id
            # A long Goal can push its user message outside both tail limits.
            # Search older indexed windows instead of treating a continuation
            # as a new user turn (which retires the cumulative review baseline).
            before_reader = getattr(event_log, "read_before_seq", None)
            if callable(before_reader):
                before = events[0].seq if events else event_log.next_seq(sid)
                while before > 1:
                    older = before_reader(sid, before, 4000)
                    if not older:
                        break
                    for event in reversed(older):
                        turn_id = official_turn_id(event)
                        if turn_id:
                            return turn_id
                    before = older[0].seq
                return ""
        # Compatibility readers may only expose streaming iteration. Retain
        # the newest matching id without materializing the full event log.
        latest = ""
        for event in event_log.iter_events(sid):
            latest = official_turn_id(event) or latest
        return latest
    except Exception:
        logger.debug("Could not resolve latest official user turn: session=%s", sid, exc_info=True)
    return ""


def _snapshot_assistant_ui_content(session_id: str, content: str) -> str:
    try:
        return snapshot_workspace_images(str(content or ""), WORK_DIR, source_root=session_work_dir(session_id))
    except Exception as exc:
        logger.warning("Workspace image snapshot failed for %s: %s", session_id, exc)
        return str(content or "")


def _runtime_v2_commit_assistant_final(
    state: State,
    content: str,
    *,
    ui_content: Optional[str] = None,
) -> bool:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return False
    if not _state_run_has_write_fence(state):
        return False
    try:
        run_id = str(state.get("_runtime_v2_run_id") or "").strip()
        turn_id = str(state.get("_runtime_v2_turn_id") or run_id)
        run_source = _normalize_run_source(state.get("_run_source"))
        final_model_payload: Dict[str, Any] = {"metadata": {"is_final": True}}
        if run_source:
            final_model_payload["source"] = run_source
        committed_event = _runtime_v2_react_history_ops().commit_assistant_final(
            sid,
            str(content or ""),
            ui_content=ui_content,
            operation_id=f"final:{turn_id}" if turn_id else "",
            run_id=run_id or None,
            model_payload=final_model_payload,
        )
        from session_lifecycle import mark_run_finalizing

        phase_seq = int(getattr(committed_event, "seq", 0) or 0)
        state["_runtime_v2_final_seq"] = phase_seq
        mark_run_finalizing(sid, run_id, phase_seq=phase_seq)
        side_effects = getattr(session_manager, "_apply_appended_ui_event_side_effects", None)
        event = {
            "type": "final",
            "content": str(ui_content if ui_content is not None else content or ""),
        }
        if callable(side_effects):
            side_effects(sid, event)
        else:
            append_ui = getattr(session_manager, "append_ui_event", None)
            if callable(append_ui):
                append_ui(sid, event)
        return True
    except Exception as exc:
        logger.warning("Runtime V2 atomic final commit failed for %s: %s", sid, exc)
        raise


def _runtime_v2_replace_model_history(state: State, messages: List[Any], reason: str) -> None:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return
    if not _state_run_has_write_fence(state):
        return
    t0 = time.perf_counter()
    try:
        event = _runtime_v2_react_history_ops().reconcile_model_history(
            sid,
            [_message_to_dict(m) for m in list(messages or [])],
            reason=reason,
            summary=str(state.get("key_context") or ""),
            **({"subagent_scope": state["_subagent_summary_scope"]} if state.get("_subagent_summary_scope") else {}),
            **history_options(state),
        )
        logger.info(
            "runtime_v2_write_timing session=%s op=reconcile_model_history event=%s reason=%s messages=%s ms=%s",
            sid,
            getattr(event, "type", "unchanged") if event is not None else "unchanged",
            reason,
            len(list(messages or [])),
            _timing_ms(t0),
        )
    except Exception as exc:
        logger.warning("Runtime V2 model reconciliation failed for %s: %s", sid, exc)
        raise


# Last key_context this process committed per session, so the per-round persist
# can skip reading the published snapshot when nothing changed.
_RUNTIME_V2_COMMITTED_SUMMARY: Dict[str, str] = {}


def invalidate_runtime_v2_committed_summary(session_id: str) -> None:
    sid = str(session_id or "").strip()
    if sid:
        _RUNTIME_V2_COMMITTED_SUMMARY.pop(sid, None)


def _runtime_v2_commit_context_summary(state: State) -> None:
    sid = str(state.get("session_id") or "").strip()
    summary = str(state.get("key_context") or "")
    if not sid or not _runtime_v2_is_primary():
        return
    # Most persists in a ReAct run carry an unchanged key_context, and confirming
    # that via read_consistent_view means reading and deserializing the published
    # snapshot from disk every round just to compare one string. Remembering what
    # this process last committed lets the common case skip the read entirely; a
    # miss still goes through the snapshot so another writer's change is never
    # missed. Observed persist_state: median 8-17 ms, p90 ~660 ms.
    if _RUNTIME_V2_COMMITTED_SUMMARY.get(sid) == summary:
        return
    if not _state_run_has_write_fence(state):
        logger.info("suppressed stale run summary persistence: session=%s run=%s", sid, state.get("_runtime_v2_run_id"))
        return
    try:
        from runtime_v2 import SnapshotStore

        resolver = getattr(session_manager, "_resolve_session_path", None)
        # read_consistent_view returns the published projection without the
        # full deep copy; we only compare the summary string here, and every
        # persist in a ReAct run pays this path.
        snapshot = SnapshotStore(
            session_manager.sessions_dir,
            path_resolver=resolver,
        ).read_consistent_view(sid)
        current = snapshot.get("context", {}).get("summary", {}) if isinstance(snapshot, dict) else {}
        if isinstance(current, dict) and str(current.get("summary") or "") == summary:
            _RUNTIME_V2_COMMITTED_SUMMARY[sid] = summary
            return
        current_scope = current.get("subagent_scope") if isinstance(current, dict) else ""
        if not summary and current_scope and current_scope != actor_scope(sid):
            # A foreign snapshot was hidden at admission. An unchanged blank view
            # is not an instruction to erase another actor's durable summary.
            return
        scope = state.get("_subagent_summary_scope") or (actor_scope(sid) if current_scope else "")
        _runtime_v2_react_history_ops().commit_context_summary(
            sid, summary, **({"subagent_scope": scope} if scope else {}))
        _RUNTIME_V2_COMMITTED_SUMMARY[sid] = summary
    except Exception as exc:
        logger.warning("Runtime V2 context summary commit failed for %s: %s", sid, exc)
        raise


def _runtime_v2_commit_responses_compaction(
    state: State,
    checkpoint: Any,
    *,
    reason: str,
) -> None:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary() or not _state_run_has_write_fence(state):
        raise RuntimeError("Responses compaction requires an active Runtime V2 write fence")
    payload = checkpoint.to_dict() if hasattr(checkpoint, "to_dict") else dict(checkpoint or {})
    payload = {**payload, "subagent_scope": actor_scope(sid)}
    _runtime_v2_react_history_ops().commit_responses_compaction(
        sid,
        payload,
        reason=reason,
    )


def _runtime_v2_checkpoint_context_tokens(state: State, payload: Dict[str, Any]) -> None:
    sid = str(state.get("session_id") or "").strip()
    if not sid or not _runtime_v2_is_primary() or not _state_run_has_write_fence(state):
        return
    try:
        _runtime_v2_react_history_ops().checkpoint_context_tokens(sid, payload)
    except Exception as exc:
        logger.warning("Runtime V2 context token checkpoint failed for %s: %s", sid, exc)
        raise


def _runtime_v2_is_primary() -> bool:
    try:
        from runtime_v2 import runtime_v2_primary

        return runtime_v2_primary()
    except Exception:
        return True


_RUNTIME_TERMINAL_EVENT_TYPES = {
    "run_finished",
    "run_failed",
    "run_interrupted",
}


class _RuntimeV2RunLifecycle:
    """Single durable lifecycle writer for one run."""

    def __init__(self, session_id: str, run_id: str, mode: str) -> None:
        self.session_id = str(session_id or "").strip()
        self.run_id = str(run_id or "").strip()
        self.mode = str(mode or "").strip()
        self.terminal_event_type = ""
        self._commit_lock = asyncio.Lock()

    @property
    def terminal_committed(self) -> bool:
        return bool(self.terminal_event_type)

    def allows_stream_event(self, event_type: str) -> bool:
        event_type = str(event_type or "")
        return not self.terminal_committed or event_type in _RUNTIME_TERMINAL_EVENT_TYPES

    def _append_once(self, event_type: str, payload: Dict[str, Any]) -> None:
        if not _runtime_v2_is_primary():
            return
        from runtime_v2.mirror import RuntimeMirror

        mirror = RuntimeMirror(
            session_manager.sessions_dir,
            path_resolver=getattr(session_manager, "_resolve_session_path", None),
            transaction_timeout_seconds=_runtime_v2_react_transaction_timeout_seconds(),
        )
        data = dict(payload or {})
        if event_type in _RUNTIME_TERMINAL_EVENT_TYPES:
            data.setdefault("operation_id", f"terminal:{self.run_id}")
        if event_type == "run_failed":
            data.setdefault("error", "unknown error")
        event = mirror.append(
            self.session_id,
            event_type,
            data,
            run_id=self.run_id,
            raise_on_error=True,
        )
        if event is None:
            raise RuntimeError(
                f"Runtime V2 lifecycle commit returned no event: {event_type} "
                f"session={self.session_id} run_id={self.run_id}"
            )

    async def commit(
        self,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        async with self._commit_lock:
            return await self._commit_serialized(event_type, payload)

    async def _commit_serialized(
        self,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        event_type = str(event_type or "")
        is_terminal = event_type in _RUNTIME_TERMINAL_EVENT_TYPES
        if self.terminal_committed:
            if is_terminal and event_type == self.terminal_event_type:
                return False
            if is_terminal:
                logger.warning(
                    "suppressed conflicting terminal transition: session=%s "
                    "run_id=%s committed=%s ignored=%s",
                    self.session_id,
                    self.run_id,
                    self.terminal_event_type,
                    event_type,
                )
                return False
            logger.info(
                "suppressed post-terminal runtime event: session=%s run_id=%s type=%s",
                self.session_id,
                self.run_id,
                event_type,
            )
            return False

        attempts = 3 if event_type in _RUNTIME_TERMINAL_EVENT_TYPES | {"run_started"} else 1
        last_error: Optional[BaseException] = None
        for attempt in range(attempts):
            try:
                await asyncio.to_thread(self._append_once, event_type, dict(payload or {}))
                if is_terminal:
                    self.terminal_event_type = event_type
                    from session_lifecycle import mark_run_terminal

                    mark_run_terminal(self.session_id, self.run_id)
                return True
            except Exception as exc:
                last_error = exc
                if isinstance(exc, RuntimeError) and "can't start new thread" in str(exc).lower():
                    try:
                        # Terminal durability is more important than keeping a
                        # tiny file append off the event loop. This emergency
                        # path prevents thread exhaustion from leaving a
                        # permanently-running snapshot row.
                        self._append_once(event_type, dict(payload or {}))
                        if is_terminal:
                            self.terminal_event_type = event_type
                            from session_lifecycle import mark_run_terminal

                            mark_run_terminal(self.session_id, self.run_id)
                        return True
                    except Exception as direct_exc:
                        last_error = direct_exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05 * (2 ** attempt))
        raise RuntimeError(
            f"Runtime V2 lifecycle commit failed: {event_type} "
            f"session={self.session_id} run_id={self.run_id}"
        ) from last_error


@local_operation("run_finalize")
async def _finalize_agent_run_lifecycle(
    *,
    state: State,
    session_id: str,
    run_id: str,
    mode: str,
    continuation: bool,
    completed: bool,
    terminal_event: Dict[str, Any],
    runtime_lifecycle: _RuntimeV2RunLifecycle,
    power_guard: AgentRunPowerGuard,
    steer_control: Any,
    emit: Callable[[Dict[str, Any]], Any],
    queue: asyncio.Queue,
    consumer_attached: bool,
) -> None:
    """Run the shared chat/continuation terminal protocol exactly once."""

    try:
        try:
            with local_step("power_guard_close"):
                await power_guard.close()
        except Exception:
            logger.warning(
                "run power guard cleanup failed: session=%s run_id=%s",
                session_id,
                run_id,
                exc_info=True,
            )

        react_limit_reached = bool(state.get("react_limit_reached"))
        run_error = str(state.get("_run_error") or "").strip()
        if run_error:
            # ReAct preserves an error card/final response for display rather
            # than raising API failures. That is still a failed execution.
            completed = False
            terminal_event = {"type": "run_failed", "error": run_error, "ephemeral": True}
        workflow_outcome = (
            ("react_limit" if react_limit_reached else "finished")
            if completed
            else ("failed" if terminal_event.get("type") == "run_failed" else "interrupted")
        )
        workflow_result_status = None
        mark_local("workflow_accounting_started")
        try:
            workflow_after_run = _workflow_callbacks().call(
                "record_run_usage",
                state,
                continuation=continuation,
                outcome=workflow_outcome,
                error=(
                    "ReAct reached the maximum iteration limit."
                    if workflow_outcome == "react_limit"
                    else str(
                        terminal_event.get("error")
                        or terminal_event.get("reason")
                        or ""
                    )
                ),
            )
            if workflow_after_run:
                workflow_event = _workflow_callbacks().call(
                    "state_event", workflow_after_run, "run_accounted"
                )
                if workflow_event:
                    await emit(workflow_event)
                workflow_result_status = _workflow_callbacks().call(
                    "sync_unread_result",
                    session_id,
                    workflow_after_run,
                    workflow_outcome,
                    run_id=run_id,
                )
        except Exception:
            logger.warning(
                "post-run workflow accounting failed: session=%s run_id=%s",
                session_id,
                run_id,
                exc_info=True,
            )

        mark_local("workflow_accounting_finished")
        _clear_steer_run_control(session_id, steer_control)
        try:
            with local_step("queued_turn_cleanup"):
                _release_pending_queued_turn(state)
        except Exception:
            logger.warning("queued turn claim cleanup failed: session=%s run_id=%s", session_id, run_id, exc_info=True)
        # 取消/异常结束的 run 走不到 SessionEnd 钩子。这里补一次结果锚定，
        # 否则结束前一刻落盘的子代理结果会永远停在 pending（父会话再不会被唤醒）。
        try:
            with local_step("anchor_pending_subagents"):
                anchor_results = getattr(session_manager, "anchor_pending_subagent_results_for_run", None)
                anchored = int(anchor_results(session_id, run_id) or 0) if callable(anchor_results) else 0
                has_pending = bool(getattr(session_manager, "has_pending_subagent_notifications", None)
                                   and session_manager.has_pending_subagent_notifications(session_id))
            if anchored or has_pending:
                # 本任务此刻还没返回，session_lifecycle.is_run_live 仍会把它当成
                # 活着的 run；把延迟唤醒排在通知器的常驻事件循环上，避免 WebUI
                # /chat 的临时 worker 事件循环退出后把定时器一起丢掉。
                from agent_subagent_notifications import notify_pending as _notify_pending

                _notify_pending(session_manager, session_id, delay=1.0)
        except Exception:
            logger.warning(
                "subagent result anchoring failed: session=%s run_id=%s",
                session_id,
                run_id,
                exc_info=True,
            )
        if completed:
            terminal_event = {
                "type": "run_finished",
                "run_id": run_id,
                "ephemeral": True,
            }
        if workflow_result_status in {"success", "failed", "pending"}:
            terminal_event["result_status"] = workflow_result_status
        terminal_type = str(terminal_event.get("type") or "run_interrupted")
        run_order_reader = getattr(session_manager, "get_run_start_order", None)
        if callable(run_order_reader):
            run_order = run_order_reader(session_id, run_id)
            if run_order:
                terminal_event["result_run_order"] = run_order
        from session_activity import background_work_snapshot

        background_work = background_work_snapshot(session_manager).get(session_id, {})
        terminal_event.update(
            background_jobs_running=background_work.get("background_jobs_running", 0),
            subagent_running=background_work.get("subagent_running", 0),
        )
        if (
            terminal_type == "run_finished"
            and terminal_event.get("result_status") != "failed"
            and any(background_work.values())
        ):
            terminal_event["result_status"] = "pending"
        terminal_payload = {
            key: value
            for key, value in terminal_event.items()
            if key not in {"type", "ephemeral", "run_id", "background_jobs_running", "subagent_running"}
        }
        terminal_payload.setdefault("mode", mode)
        run_source = _normalize_run_source(state.get("_run_source"))
        if run_source:
            terminal_payload.setdefault("source", run_source)
        terminal_error: Optional[BaseException] = None
        try:
            with local_step("terminal_commit"):
                await runtime_lifecycle.commit(terminal_type, terminal_payload)
            with local_step("terminal_attention"):
                _mark_run_terminal_unread(session_id, terminal_type, run_id)
            from agent_subagent_sync import finish_manual_subagent_run
            await finish_manual_subagent_run(session_manager, state, terminal_event)
            with local_step("terminal_emit"):
                await emit(terminal_event)
        except BaseException as exc:
            terminal_error = exc
            logger.error(
                "run terminal persistence failed: session=%s run_id=%s type=%s",
                session_id,
                run_id,
                terminal_type,
                exc_info=True,
            )

        try:
            with local_step("metrics_finish"):
                execution_metrics.finish_run(
                    session_id, run_id, workflow_outcome,
                    reason=str(terminal_event.get("reason") or terminal_event.get("error") or ""),
                )
        except Exception:
            logger.warning(
                "run metrics finalization failed: session=%s run_id=%s",
                session_id,
                run_id,
                exc_info=True,
            )
        if terminal_error is not None:
            restart_id = state.get("_lifecycle_restart_id")
            if restart_id:
                from runtime_lifecycle import current
                if current() is not None:
                    await asyncio.to_thread(current().store.transition, restart_id, "failed",
                                            error="运行终态保存失败，未执行重启")
            raise terminal_error
        restart_id = state.get("_lifecycle_restart_id")
        if restart_id and state.get("_lifecycle_tool_checkpointed"):
            from runtime_lifecycle import current
            service = current()
            if service is not None:
                await asyncio.to_thread(service.checkpoint, restart_id, session_id, run_id)
    finally:
        with local_step("stream_close"):
            await close_session_stream(session_id)
        if consumer_attached:
            await queue.put(None)


def _build_stream_event_emitter(
    *,
    get_state: Callable[[], State],
    session_id: str,
    run_id: str,
    mode: str,
    runtime_lifecycle: _RuntimeV2RunLifecycle,
    queue: asyncio.Queue,
    is_consumer_attached: Callable[[], bool],
    process_timing: UiProcessTiming,
) -> Callable[[Dict[str, Any]], Awaitable[None]]:
    """Build the shared event emitter for ``chat`` and ``continuation`` runs."""

    async def emit_event(ev: Dict[str, Any]) -> None:
        # 与浏览器 SSE 一致；ephemeral（如 llm_*_delta）仅实时推送，不写入 ui_events
        # 子 agent 转发事件仅推 SSE，不写入父会话 ui_events
        current_state = get_state()
        ev = dict(ev)
        ev.setdefault("run_id", run_id)
        ev.setdefault("stream_seq", current_state.get("_active_stream_seq"))
        run_source = _normalize_run_source(current_state.get("_run_source"))
        if run_source:
            ev.setdefault("source", run_source)
        event_type = str(ev.get("type") or "")
        if not runtime_lifecycle.allows_stream_event(event_type):
            logger.info(
                "suppressed post-terminal %s stream event: session=%s run_id=%s type=%s",
                mode,
                session_id,
                run_id,
                event_type,
            )
            return
        process_timing.annotate(ev)
        ev = await persist_execution_event(session_manager, session_id, ev, commit_ui=True)
        runtime_committed = bool(ev.get("_runtime_v2_committed"))
        if ev.get("type") == "final":
            model_content = str(ev.get("content") or "")
            ui_content = await asyncio.to_thread(
                _snapshot_assistant_ui_content, session_id, model_content
            )
            ev["content"] = ui_content
            if not runtime_committed:
                runtime_committed = _runtime_v2_commit_assistant_final(
                    current_state, model_content, ui_content=ui_content
                )
            if current_state.get("_runtime_v2_final_seq"):
                ev.setdefault("runtime_seq", current_state["_runtime_v2_final_seq"])
        public_event = {k: v for k, v in ev.items() if k != "_runtime_v2_committed"}
        persist = should_persist_ui_event(ev) and not runtime_committed
        if persist and ev.get("type") != "tool_call":
            # Progress/status writes can stall on the filesystem just like
            # tool results. Keep the caller's loop free (including HTTP-loop
            # continuations), but settle this selected write
            # before publishing or allowing cancellation to unwind the run.
            await run_fact_commit(
                lambda _state: session_manager.append_ui_event(session_id, ev),
                current_state,
            )
        if persist and ev.get("type") == "tool_call":
            # A completed tool row is a durable UI claim.  Persist it before
            # either the originating response or reconnecting observers can
            # display it, so interrupt/refresh cannot expose an uncommitted
            # result.
            await asyncio.to_thread(session_manager.append_ui_event, session_id, ev)
            await publish_session_event(session_id, public_event)
            if is_consumer_attached():
                await queue.put(public_event)
            return
        await publish_session_event(session_id, public_event)
        if is_consumer_attached():
            await queue.put(public_event)

    async def emit(ev: Dict[str, Any]) -> None:
        with _runtime_session_path_scope():
            await emit_event(ev)

    _attach_tool_batch_emitter(
        emit,
        get_state(),
        session_id,
        run_id,
        runtime_lifecycle,
        queue,
        is_consumer_attached,
        process_timing,
    )
    return emit


async def _run_react_and_final_pipeline(
    state: State,
    *,
    set_state: Callable[[State], None],
    session_id: str,
    run_id: str,
    mode: str,
    emit: Callable[[Dict[str, Any]], Awaitable[None]],
    should_stop: Optional[Callable[[str], bool]],
) -> State:
    """Execute the ReAct → StopHook → validate/prepare/finish loop for a run."""

    while True:
        state = await _run_react_node_off_loop(state, emit)
        set_state(state)
        state = await _apply_stop_hooks(state, emit)
        set_state(state)
        final_timings: Dict[str, int] = {}
        _t_final = time.perf_counter()
        await emit({"type": "status", "content": "Loop finished"})
        final_timings["emit_loop_finished"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "emit_loop_finished",
            final_timings["emit_loop_finished"],
            run_id=run_id,
            mode=mode,
        )
        stream_event_count_after_react = len(state["stream_events"])
        _t_final = time.perf_counter()
        state = validate_final(state)
        set_state(state)
        final_timings["validate_final"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "validate_final",
            final_timings["validate_final"],
            run_id=run_id,
            mode=mode,
        )
        _t_final = time.perf_counter()
        for evt in state["stream_events"][stream_event_count_after_react:]:
            if evt.get("type") in ("status", "validate_final", "final"):
                await emit(evt)
        final_timings["emit_validate_events"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "emit_validate_events",
            final_timings["emit_validate_events"],
            run_id=run_id,
            mode=mode,
        )
        stream_event_count_after_validate = len(state["stream_events"])
        _t_final = time.perf_counter()
        state = prepare_final_event(state)
        set_state(state)
        final_timings["prepare_final_event"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "prepare_final_event",
            final_timings["prepare_final_event"],
            run_id=run_id,
            mode=mode,
        )
        _t_final = time.perf_counter()
        for evt in state["stream_events"][stream_event_count_after_validate:]:
            if evt.get("type") in ("status", "validate_final", "final"):
                await emit(evt)
        final_timings["emit_final_event"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "emit_final_event",
            final_timings["emit_final_event"],
            run_id=run_id,
            mode=mode,
        )
        _t_final = time.perf_counter()
        await asyncio.sleep(0)
        final_timings["yield_after_final"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "yield_after_final",
            final_timings["yield_after_final"],
            run_id=run_id,
            mode=mode,
        )
        stream_event_count_after_final = len(state["stream_events"])
        state = await _finish_after_final_off_loop(state, final_timings)
        set_state(state)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "finish_after_final",
            final_timings["finish_after_final"],
            run_id=run_id,
            mode=mode,
        )
        _t_final = time.perf_counter()
        for evt in state["stream_events"][stream_event_count_after_final:]:
            if evt.get("type") in ("status", "validate_final", "final"):
                await emit(evt)
        final_timings["emit_finish_events"] = _timing_ms(_t_final)
        _pipeline_step_timing_log(
            "final_pipeline_step_timing",
            session_id,
            "emit_finish_events",
            final_timings["emit_finish_events"],
            run_id=run_id,
            mode=mode,
        )
        timing_kwargs: Dict[str, Any] = {
            "run_id": run_id,
            "final_chars": len(str(state.get("final_response") or "")),
        }
        if mode != "chat":
            timing_kwargs["mode"] = mode
        _pipeline_timing_log("final_pipeline_timing", session_id, final_timings, **timing_kwargs)
        execution_metrics.record_phase(
            session_id,
            run_id,
            max(1, int(state.get("_current_react_iter") or 1)),
            "final_pipeline",
            final_timings,
            total_ms=sum(int(v or 0) for v in final_timings.values()),
        )
        if not await _continue_with_queued_turn(state, emit, should_stop):
            break
    await _finish_session_end_hooks(state, emit, mode=mode, run_id=run_id)
    return state


async def _stream_managed_agent_run(
    *,
    run_body: Callable[[], Awaitable[None]],
    get_state: Callable[[], State],
    session_id: str,
    run_id: str,
    mode: str,
    continuation: bool,
    runtime_lifecycle: _RuntimeV2RunLifecycle,
    power_guard: AgentRunPowerGuard,
    steer_control: Any,
    emit: Callable[[Dict[str, Any]], Awaitable[None]],
    queue: asyncio.Queue,
    should_stop: Optional[Callable[[str], bool]],
    is_consumer_attached: Callable[[], bool],
    detach_consumer: Callable[[], None],
) -> AsyncGenerator[Dict[str, Any], None]:
    """Run an agent body in a registered task and stream its events to the caller."""

    async def runner() -> None:
        completed = False
        terminal_event: Dict[str, Any] = {
            "type": "run_interrupted",
            "run_id": run_id,
            "ephemeral": True,
        }
        try:
            await run_body()
            completed = True
        except asyncio.CancelledError:
            current_state = get_state()
            terminal_event = {
                "type": "run_interrupted",
                "run_id": run_id,
                "ephemeral": True,
            }
            cancel_reason = (
                "superseded_by_new_run"
                if not _state_run_has_write_fence(current_state)
                else session_manager.get_interrupt_reason(session_id, run_id)
                or ("process_restart" if current_state.get("_lifecycle_tool_checkpointed") else "cancelled")
            )
            terminal_event["reason"] = cancel_reason
            raise
        except Exception as exc:
            current_state = get_state()
            try:
                await _dispatch_state_hook(
                    "RunFailed",
                    current_state,
                    {"matcher_value": mode, "mode": mode, "error": str(exc)},
                    emit,
                )
            except Exception:
                logger.debug("RunFailed Hook dispatch failed", exc_info=True)
            logger.exception("Agent run failed: session=%s run=%s mode=%s", session_id, run_id, mode)
            terminal_event = {
                "type": "run_failed",
                "run_id": run_id,
                "error": str(exc),
                "ephemeral": True,
            }
            raise
        finally:
            await _finalize_agent_run_lifecycle(
                state=get_state(),
                session_id=session_id,
                run_id=run_id,
                mode=mode,
                continuation=continuation,
                completed=completed,
                terminal_event=terminal_event,
                runtime_lifecycle=runtime_lifecycle,
                power_guard=power_guard,
                steer_control=steer_control,
                emit=emit,
                queue=queue,
                consumer_attached=is_consumer_attached(),
            )

    task = asyncio.create_task(runner())
    from session_lifecycle import register_run_task

    register_run_task(session_id, task, run_id=run_id, mode=mode)
    cancel_requested_by_consumer = False
    try:
        while True:
            if should_stop and should_stop(session_id):
                reason = session_manager.get_interrupt_reason(session_id) or "unspecified"
                if reason in {"followup", "process_restart"}:
                    await runtime_lifecycle.commit("run_interrupted", {"reason": reason})
                    task.cancel()
                    cancel_requested_by_consumer = True
                    break
                terminal_text = _interrupt_terminal_text(session_id)
                ev1 = {"type": "status", "content": terminal_text.rstrip("。")}
                ev2 = {"type": "final", "content": terminal_text}
                await runtime_lifecycle.commit("run_interrupted", {"reason": reason})
                _mark_run_terminal_unread(session_id, "run_interrupted", run_id)
                session_manager.append_ui_event(session_id, ev1)
                session_manager.append_ui_event(session_id, ev2)
                yield ev1
                yield ev2
                task.cancel()
                cancel_requested_by_consumer = True
                break
            item = await queue.get()
            if item is None:
                break
            yield item
    finally:
        detach_consumer()
        if task.done() or cancel_requested_by_consumer:
            try:
                await task
            except asyncio.CancelledError:
                pass
        else:
            # A browser refresh/network detach only removes this consumer.  The
            # registered run keeps publishing through the session event bus so a
            # replacement observer can attach without converting the disconnect
            # into a user interruption.
            task.add_done_callback(_discard_task_result)


def _persist_state_with_model_append(state: State, msg: Any) -> None:
    if _runtime_v2_is_primary():
        _runtime_v2_append_model_message(state, msg)
        _persist_state(state)
    else:
        _persist_state(state)


@local_operation("model_commit_batch", slow_ms=50)
def _persist_completed_tool_batch(state: State, messages: List[Any]) -> bool:
    """Durably commit a ready batch, retaining one fact per tool result."""
    if len(messages) < 2 or not _runtime_v2_is_primary():
        return False
    ops = _runtime_v2_react_history_ops()
    append = getattr(ops, "append_model_tool_results", None)
    if not callable(append):
        return False  # Compatibility/test managers keep their single-result path.
    if not _state_run_has_write_fence(state):
        raise asyncio.CancelledError()
    started = time.perf_counter()
    payloads = []
    for message in messages:
        payload = dict(_message_to_dict(message))
        if payload.pop("type", None) != "tool":
            raise ValueError("completed tool batch contains a non-tool message")
        payloads.append(payload)
    events = append(state["session_id"], payloads, run_id=state.get("_runtime_v2_run_id") or None)
    if len(events) != len(messages):
        raise RuntimeError("completed tool batch did not commit all results")
    state["_last_tool_result_committed_perf"] = time.perf_counter()
    logger.info("runtime_v2_tool_batch_commit_timing session=%s run=%s items=%d elapsed_ms=%d",
                state["session_id"], state.get("_runtime_v2_run_id", ""), len(messages), _timing_ms(started))
    return True


def _refresh_subagent_directory(
    state: State, messages: List[Any], *, native_request: Optional[List[Any]] = None,
) -> None:
    """Rebuild only at compaction. Normal turns already append tool results and notifications."""
    from agent_subagent import format_subagent_directory

    marker = "[子代理目录]\n"
    if native_request is None:
        messages[:] = [m for m in messages if not (
            isinstance(m, SystemMessage) and str(m.content).startswith(marker)
        )]
        state.pop("_prompt_turn_cache", None)
    directory = format_subagent_directory(state["session_id"])
    if directory:
        # messages_for_openai_turns emits runtime notes in place, outside instructions.
        note = SystemMessage(content=marker + directory, subagent_scope=actor_scope(state["session_id"]))
        state["_subagent_summary_scope"] = note.subagent_scope
        messages.append(note)
        if native_request is not None:
            # A native checkpoint references the exact prior request prefix.
            # Append the note to both its durable tail and this in-flight request.
            state["llm_history"] = messages
            _persist_state_with_model_append(state, note)
            native_request.extend(messages_for_openai_turns([note]))


def _persist_state_with_model_replace(state: State, messages: List[Any], reason: str) -> None:
    if _runtime_v2_is_primary():
        _runtime_v2_replace_model_history(state, messages, reason)
        _persist_state(state)
    else:
        _persist_state(state)


def _persist_session_messages_with_model_replace(state: State, messages: List[Any], reason: str) -> None:
    if _runtime_v2_is_primary():
        _runtime_v2_replace_model_history(state, messages, reason)
        _persist_session_messages(state)
    else:
        _persist_session_messages(state)


def _materialize_lazy_work_messages(state: State) -> None:
    if not state.pop("_lazy_prepend_work_messages", False):
        return
    if _runtime_v2_is_primary():
        return
    sid = str(state.get("session_id") or "").strip()
    suffix = list(state.get("work_messages", []))
    if not sid:
        state["work_messages"] = suffix
        return
    try:
        prev = [_dict_to_message(m) for m in session_manager._load_work_messages(sid)]
    except Exception as e:
        logger.warning("lazy load work_messages failed: %s", e)
        prev = []
    if prev and suffix:
        try:
            p = prev[-1]
            s = suffix[0]
            if type(p) is type(s) and getattr(p, "content", None) == getattr(s, "content", None):
                suffix = suffix[1:]
        except Exception:
            pass
    state["work_messages"] = prev + suffix


async def _push_stream_event(
    state: State,
    event: Dict[str, Any],
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
):
    """追加 stream_events；若提供 emit（async 可调用），则同步推给前端。"""
    context_probe = event.get("type") == "context_tokens"
    if context_probe:
        probe_started = time.perf_counter()
        probe_thread_cpu_started = time.thread_time()
    if not _state_run_has_write_fence(state):
        logger.info(
            "suppressed stale run event: session=%s run=%s type=%s",
            state.get("session_id"), state.get("_runtime_v2_run_id"), event.get("type"),
        )
        return
    if context_probe:
        fence_ms = int((time.perf_counter() - probe_started) * 1000)
    if event.get("type") == "user" and event.get("_runtime_v2_committed"):
        user_turn_seq = int(state.get("_runtime_v2_user_turn_seq") or 0)
        if user_turn_seq > 0:
            # Queued follow-ups are emitted directly as live UI events. Use the
            # same durable boundary as their later execution records.
            event["runtime_seq"] = user_turn_seq
            event["process_group_id"] = f"turn:{user_turn_seq}"
            user_turn_started_at = state.get("_runtime_v2_user_turn_started_at")
            if user_turn_started_at:
                event["created_at"] = user_turn_started_at
    state["stream_events"].append(event)
    if emit:
        try:
            r = emit(event)
            if inspect.isawaitable(r):
                await r
        except Exception:
            pass
    if context_probe:
        total_ms = int((time.perf_counter() - probe_started) * 1000)
        if total_ms >= 50:
            logger.info(
                "context_tokens_emit_detail session=%s total_ms=%d fence_ms=%d emit_ms=%d thread_cpu_ms=%d",
                state.get("session_id"), total_ms, fence_ms,
                max(0, total_ms - fence_ms),
                int((time.thread_time() - probe_thread_cpu_started) * 1000),
            )


def _set_model_switch_status_callback(
    client: Any,
    callback: Optional[Callable[[Dict[str, Any]], None]],
) -> None:
    setter = getattr(client, "set_status_callback", None)
    if not callable(setter):
        return
    try:
        setter(callback)
    except Exception:
        logger.debug("设置模型切换状态回调失败", exc_info=True)


def _set_fallback_adopted_callback(
    client: Any,
    callback: Optional[Callable[[str, str, str], None]],
) -> None:
    setter = getattr(client, "set_fallback_adopted_callback", None)
    if not callable(setter):
        return
    try:
        setter(callback)
    except Exception:
        logger.debug("设置 fallback 接管回调失败", exc_info=True)


def _model_profile_bound_event(
    session_id: str,
    profile_id: str,
    model: str,
) -> Dict[str, Any]:
    """右下角模型选择器的同步事件：fallback 接管改绑会话之后推送。

    前端收到后静默重取 ``GET /sessions/{id}/model_profile`` 并重绘标签，
    修复“绑定已改写、显示仍停在旧模型，直到手动点开选择器才刷新”。
    标记 ephemeral：只走当前事件流与重连快照，不进持久历史（与
    “正在思考中...” 等临时状态一致），因此无需前端历史渲染分支。
    """
    return {
        "type": "model_profile_bound",
        "session_id": str(session_id or ""),
        "profile_id": str(profile_id or ""),
        "model": _masked_model_label(model),
        "ephemeral": True,
    }


def _should_suppress_model_switch_status(state: State, event: Dict[str, Any]) -> bool:
    if not isinstance(event, dict) or not event.get("model_switch"):
        return False
    if not event.get("network_error"):
        return False
    return int(state.get("_network_reconnect_attempts", 0) or 0) > 0



class _StreamActivityWatchdog:
    """Observe model chunks, independently of UI keepalives or delta buffering."""

    def __init__(self, timeout_sec: float):
        self.timeout_sec = timeout_sec
        self.last_activity_at: Optional[float] = None

    def touch(self) -> None:
        self.last_activity_at = time.monotonic()

    def stalled_error(self) -> Optional[TimeoutError]:
        last_activity = self.last_activity_at
        # The first-token hedge/deadline policy owns the wait before any output.
        if last_activity is None:
            return None
        if time.monotonic() - last_activity < self.timeout_sec:
            return None
        return TimeoutError(
            f"Model stream idle timeout: no model chunks for {self.timeout_sec:g}s"
        )


class _ThreadToAsyncQueue:
    """Bridge worker-thread events while coalescing model deltas per UI frame."""

    _TEXT_FLUSH_SECONDS = max(
        0.001,
        min(0.016, float(os.getenv("LLM_STREAM_COALESCE_MS", "12")) / 1000.0),
    )

    def __init__(self, loop: asyncio.AbstractEventLoop, target: asyncio.Queue):
        self._loop = loop
        self._target = target
        self._lock = threading.Lock()
        self._pending_text: List[Tuple[str, Any]] = []
        self._flush_scheduled = False
        self._flush_handle: Optional[asyncio.Handle] = None
        self._sent_first_text = False

    def _drain_pending(self) -> List[Tuple[str, Any]]:
        with self._lock:
            rows = self._pending_text
            self._pending_text = []
            self._flush_scheduled = False
            self._flush_handle = None
        return rows

    def _flush_text(self) -> None:
        for row in self._drain_pending():
            self._target.put_nowait(row)

    def _arm_delayed_flush(self) -> None:
        with self._lock:
            if not self._pending_text:
                self._flush_scheduled = False
                return
            self._flush_handle = self._loop.call_later(
                self._TEXT_FLUSH_SECONDS,
                self._flush_text,
            )

    def _flush_then_put(self, item: Any) -> None:
        handle = self._flush_handle
        if handle is not None:
            handle.cancel()
        self._flush_text()
        self._target.put_nowait(item)

    def put(self, item: Any) -> None:
        try:
            is_text = (
                isinstance(item, tuple)
                and len(item) >= 2
                and item[0] in {"reasoning", "content"}
                and isinstance(item[1], str)
            )
            is_tool_delta = (
                isinstance(item, tuple)
                and len(item) >= 2
                and item[0] == "tool_call_delta"
                and isinstance(item[1], dict)
            )
            if not is_text and not is_tool_delta:
                self._loop.call_soon_threadsafe(self._flush_then_put, item)
                return
            tag, payload = item[0], item[1]
            with self._lock:
                previous = self._pending_text[-1] if self._pending_text else None
                if is_text and previous and previous[0] == tag:
                    previous_tag, previous_payload = previous
                    self._pending_text[-1] = (
                        previous_tag,
                        str(previous_payload) + str(payload),
                    )
                elif (
                    is_tool_delta
                    and previous
                    and previous[0] == tag
                    and str((previous[1] or {}).get("index", 0) or 0)
                    == str((payload or {}).get("index", 0) or 0)
                ):
                    previous_tag, previous_payload = previous
                    merged_payload = dict(previous_payload or {})
                    merged_payload["name_delta"] = str(
                        merged_payload.get("name_delta", "") or ""
                    ) + str(payload.get("name_delta", "") or "")
                    merged_payload["arguments_delta"] = str(
                        merged_payload.get("arguments_delta", "") or ""
                    ) + str(payload.get("arguments_delta", "") or "")
                    for key, value in payload.items():
                        if key not in {"name_delta", "arguments_delta"} and value not in (None, ""):
                            merged_payload[key] = value
                    self._pending_text[-1] = (previous_tag, merged_payload)
                else:
                    self._pending_text.append((tag, payload))
                if self._flush_scheduled:
                    return
                self._flush_scheduled = True
                first_text = not self._sent_first_text
                self._sent_first_text = True
            if first_text:
                # Preserve time-to-first-token; only subsequent deltas are
                # coalesced inside the frontend's existing frame budget.
                self._loop.call_soon_threadsafe(self._flush_text)
            else:
                self._loop.call_soon_threadsafe(self._arm_delayed_flush)
        except RuntimeError:
            pass


def _discard_task_result(task: asyncio.Task) -> None:
    try:
        task.result()
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.debug("background task finished after cancellation", exc_info=True)



async def _prune_stream_ephemeral(emit, *args, **kwargs):
    # Pruning is also an ordering boundary: pending main-loop deltas must not
    # recreate a reconnect draft after an interruption or completed message.
    flush = getattr(emit, "flush", None)
    if callable(flush):
        await flush()
    return await prune_session_ephemeral(*args, **kwargs)


async def _run_react_node_off_loop(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
) -> State:
    if emit is None:
        return await background_tools.run_react_worker(lambda: react_node(state, emit=None))
    main_loop = asyncio.get_running_loop()
    event_bridge = StreamEventBridge(main_loop, emit, session_id=state.get("session_id", ""),
                                    run_id=state.get("_runtime_v2_run_id", ""))
    bridge_timings: Dict[int, Dict[str, int]] = {}
    state["_stream_bridge_timings"] = bridge_timings
    state["_stream_event_bridge"] = event_bridge

    async def bridged_emit(ev: Dict[str, Any]) -> None:
        event_type = str(ev.get("type") or "")
        iteration = int(ev.get("react_iter") or state.get("_current_react_iter") or 0)
        started = time.perf_counter()
        try:
            await event_bridge.send(ev)
        finally:
            if event_type in {
                "llm_reasoning_delta", "llm_response_delta", "tool_call_delta", "cache_stats",
            }:
                elapsed_ms = _timing_ms(started)
                timings = bridge_timings.setdefault(iteration, {"total_ms": 0, "max_ms": 0, "calls": 0})
                timings["total_ms"] += elapsed_ms
                timings["max_ms"] = max(timings["max_ms"], elapsed_ms)
                timings["calls"] += 1

    async def run_and_flush() -> State:
        try:
            return await react_node(state, emit=bridged_emit)
        finally:
            await event_bridge.flush()
            for iteration in sorted(bridge_timings):
                delivery = event_bridge.snapshot(iteration)
                if state.get("session_id") and state.get("_runtime_v2_run_id"):
                    execution_metrics.record_phase(
                        str(state["session_id"]), str(state["_runtime_v2_run_id"]), iteration,
                        "llm_stream_delivery", delivery,
                        total_ms=int(delivery.get("main_emit_total_ms") or 0),
                    )
                logger.info(
                    "stream_bridge_delivery_timing session=%s react_iter=%d main_emit_total_ms=%d main_emit_max_ms=%d main_emit_cpu_ms=%d queue_age_max_ms=%d main_emit_calls=%d pending_events=%d",
                    state.get("session_id"), iteration,
                    delivery.get("main_emit_total_ms", 0), delivery.get("main_emit_max_ms", 0),
                    delivery.get("main_emit_cpu_ms", 0), delivery.get("queue_age_max_ms", 0),
                    delivery.get("main_emit_calls", 0), delivery.get("pending_events", 0),
                )
            state.pop("_stream_event_bridge", None)

    bridged_emit.flush = event_bridge.flush
    bridged_emit.tool_batch = event_bridge.send_tool_batch

    return await background_tools.run_react_worker(run_and_flush)


def _steer_control_from_state(state: State) -> Optional[_SteerRunControl]:
    control = state.get("_steer_control") if isinstance(state, dict) else None
    if isinstance(control, _SteerRunControl):
        return control
    return None


def _steer_requested(state: State) -> bool:
    sid = str(state.get("session_id") or "").strip() if isinstance(state, dict) else ""
    if isinstance(state, dict) and state.get("_background_tool"):
        # New steers belong to the successor run, never to background work.
        return False
    control = _steer_control_from_state(state)
    # Append-mode steers are deliberately invisible to interruption polling.
    # They are claimed only at a completed ReAct boundary, after any tool
    # results have been persisted and before the next model request is built.
    return bool(
        (control and control.is_aborted())
        or _has_session_steers(sid, modes={"interrupt"})
    )


class _StreamSteerPoller:
    """Keep durable inbox polling independent of the model's delta rate."""

    def __init__(self, state: State, poll_sec: float = 0.25):
        self.state = state
        self.poll_sec = poll_sec
        self.next_probe_at = 0.0
        self.probes = 0
        self.total_ms = 0
        self.max_ms = 0

    def requested(self, *, force_probe: bool = False) -> bool:
        control = _steer_control_from_state(self.state)
        if control is not None and control.is_aborted():
            return True
        now = time.monotonic()
        if not force_probe and now < self.next_probe_at:
            return False
        started = time.perf_counter()
        requested = _steer_requested(self.state)
        elapsed_ms = _timing_ms(started)
        self.probes += 1
        self.total_ms += elapsed_ms
        self.max_ms = max(self.max_ms, elapsed_ms)
        self.next_probe_at = time.monotonic() + self.poll_sec
        return requested


def _reset_steer_control(state: State) -> None:
    control = _steer_control_from_state(state)
    if control:
        control.reset()
    if isinstance(state, dict):
        state.pop("_steer_abort_event_emitted", None)
        state.pop("_steer_job_ids", None)


async def _emit_steer_abort_event(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    stage: str,
    *,
    checkpoint_ok: bool = True,
    cleanup_scope: str = "drafts_only",
) -> None:
    if not isinstance(state, dict):
        return
    if state.get("_defer_steer_abort_event"):
        return
    if state.get("_steer_abort_event_emitted"):
        return
    state["_steer_abort_event_emitted"] = True
    event: Dict[str, Any] = {
        "type": "llm_stream_aborted",
        "reason": "user_steer",
        "stage": str(stage or "react"),
        "checkpoint_ok": bool(checkpoint_ok),
        "cleanup_scope": (
            "drafts_only" if str(cleanup_scope or "") == "drafts_only" else "none"
        ),
        "ephemeral": True,
    }
    moved = background_tools.background_ids(str(state.get("session_id") or ""))
    if state.get("_steer_job_ids"):
        event["background_job_ids"] = dict(state["_steer_job_ids"])
        moved.update(event["background_job_ids"])
    if moved:
        # Close promoted calls with their job receipts. Legacy background
        # calls still own their final completion event.
        event["preserve_tool_call_ids"] = sorted(moved)
    react_iter = state.get("_current_react_iter")
    try:
        if react_iter is not None:
            event["react_iter"] = int(react_iter)
    except Exception:
        pass
    try:
        await _prune_stream_ephemeral(emit,
            str(state.get("session_id") or ""),
            types={
                "tool_pending",
                "tool_call_delta",
                "tool_command_delta",
                "llm_reasoning_delta",
                "llm_response_delta",
                "context_trim_delta",
                "context_summary_delta",
                "context_summary_reasoning_delta",
                "key_context_delta",
            },
            run_id=state.get("_runtime_v2_run_id"),
        )
    except Exception:
        logger.debug("failed to prune aborted tool stream ephemerals", exc_info=True)
    await _push_stream_event(
        state,
        event,
        emit=emit,
    )


async def _raise_if_steer_requested(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    stage: str,
) -> None:
    if not _steer_requested(state):
        return
    await _emit_steer_abort_event(state, emit, stage)
    raise _SteerRestartRequested()


async def _await_steerable(
    state: State,
    awaitable,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    stage: str,
    poll_sec: float = 0.05,
    defer_steer: bool = False,
    cancel_on_parent: bool = False,
    background: Optional[Any] = None,
    cancel_on_steer: bool = True,
    emit_abort: bool = True,
):
    scope = background if isinstance(background, background_tools.ExecutionScope) else None
    passthrough = background if isinstance(background, dict) else None
    if passthrough is None:
        try:
            if emit_abort:
                await _raise_if_steer_requested(state, emit, stage)
            elif _steer_requested(state):
                raise _SteerRestartRequested()
        except (asyncio.CancelledError, _SteerRestartRequested):
            close_fn = getattr(awaitable, "close", None)
            if callable(close_fn):
                close_fn()
            raise
    task = asyncio.ensure_future(awaitable)
    if scope is not None:
        scope.task = task
    if defer_steer:
        # Serialized write tools may have irreversible side effects. Once they
        # have started, preserve their real result and apply the steer at the
        # next checkpoint instead of pretending cancellation rolled them back.
        sid = str(state.get("session_id") or "").strip() if isinstance(state, dict) else ""
        deferred_seen = False
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=poll_sec)
                if task in done:
                    return task.result()
                if _has_session_steers(sid, modes={"interrupt"}):
                    deferred_seen = True
                    _set_session_steers_deferred(sid, True, run_state=state)
        finally:
            if deferred_seen:
                _set_session_steers_deferred(sid, False, run_state=state)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=poll_sec)
            if task in done:
                return task.result()
            if passthrough is not None:
                # The inner invocation never aborts itself: it only reports the
                # request so the dispatching scope can hand the call over.
                if _steer_requested(state):
                    passthrough["marker"]["detach_requested"] = True
                continue
            if scope is not None and _steer_requested(state):
                if await _handoff_background_scope(state, emit, scope, task):
                    if emit_abort:
                        await _emit_steer_abort_event(state, emit, stage)
                    raise _SteerRestartRequested()
                if task.done():
                    return task.result()
            if emit_abort:
                await _raise_if_steer_requested(state, emit, stage)
            elif _steer_requested(state):
                raise _SteerRestartRequested()
    except (asyncio.CancelledError, _SteerRestartRequested) as exc:
        if (isinstance(exc, asyncio.CancelledError) and not cancel_on_parent
                and not (passthrough is not None and state.get("_background_tool"))):
            if scope is not None and scope.detached and not task.done():
                task.add_done_callback(_discard_task_result)
            raise
        if scope is not None and scope.detached:
            # The call was already handed over (e.g. by the stream loop);
            # leave the detached task running.
            if not task.done():
                task.add_done_callback(_discard_task_result)
            raise
        if isinstance(exc, _SteerRestartRequested) and not cancel_on_steer:
            if not task.done():
                task.add_done_callback(_discard_task_result)
            raise
        if not task.done():
            task.add_done_callback(_discard_task_result)
            task.cancel()
            # Let cooperative cancellation flush pipe output and confirm its
            # process state. A cancellation-resistant tool stays unknown.
            await asyncio.wait({task}, timeout=5)
        raise


def _register_background_tool(state: State, scope: Any, task: Any) -> bool:
    """Own a started tool call that the foreground run is leaving behind."""
    sid = str(state.get("session_id") or "").strip()
    if not sid:
        return False
    tool_id = str((scope.tool_call or {}).get("id") or "")
    run_id = str(state.get("_runtime_v2_run_id") or "")
    anchor: Dict[str, Any] = {}
    try:
        from runtime_v2.execution_journal import ExecutionJournal

        anchor = ExecutionJournal(
            session_manager.sessions_dir,
            getattr(session_manager, "_resolve_session_path", None),
        ).anchor(sid, tool_id, run_id)
    except Exception:
        anchor = {}
    try:
        return background_tools.register(
            session_id=sid,
            run_id=run_id,
            session_dir=_active_session_path(sid),
            scope=scope,
            task=task,
            build_event=_tool_result_sse_event,
            anchor=anchor,
        )
    except Exception:
        logger.warning("tool could not be moved to background session=%s", sid,
                       exc_info=True)
        return False


async def _announce_background_tool(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    scope: Any,
) -> None:
    name = str((scope.tool_call or {}).get("name") or "工具")
    job_id = scope.marker.get("job_id")
    try:
        await _push_stream_event(
            state,
            {
                "type": "status",
                "content": (f"{name} 已转为后台任务 {job_id}" if job_id else
                            f"{name} 已转入后台继续执行，完成后补发结果。"),
                **({"background_job_id": job_id} if job_id else {}),
                "tool_call_id": str((scope.tool_call or {}).get("id") or ""),
                "background_execution": True,
            },
            emit=emit,
        )
    except Exception:
        logger.debug("background tool announcement failed", exc_info=True)


async def _handoff_background_scope(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    scope: Any,
    task: Any = None,
) -> bool:
    """The stream and the tool batch may both observe the same steer."""
    if scope is None or not scope.marker.get("executing"):
        return False
    async with scope.handoff_lock:
        if scope.detached:
            return True
        target_task = task if task is not None else getattr(scope, "task", None)
        if target_task is None or target_task.done():
            return False
        sid = str(state.get("session_id") or "").strip()
        tool_id = str((scope.tool_call or {}).get("id") or "")
        if not sid or not tool_id:
            return False
        try:
            job_id = await background_tools.transfer_to_job(sid, scope, target_task)
        except Exception:
            logger.warning("Could not promote tool %s for session %s", tool_id, sid, exc_info=True)
            # Respect service quotas, permissions and shutdown. Keep the
            # started call in the foreground until it reaches a safe point.
            if not target_task.done():
                _set_session_steers_deferred(sid, True, run_state=state)
                try:
                    await asyncio.wait({target_task})
                finally:
                    _set_session_steers_deferred(sid, False, run_state=state)
            return False
        if job_id:
            scope.marker["job_id"] = job_id
            state.setdefault("_steer_job_ids", {})[tool_id] = job_id
        else:
            if target_task.done():
                return False
            owned = _register_background_tool(state, scope, target_task)
            if not (owned or background_tools.is_backgrounded(sid, tool_id)):
                return False
            scope.detach()
        await _announce_background_tool(state, emit, scope)
        return True


def _model_tool_definition_name(definition: Any) -> str:
    if not isinstance(definition, dict):
        return ""
    function = definition.get("function")
    if not isinstance(function, dict):
        return ""
    return str(function.get("name") or "").strip()


@local_operation("registry_revision", slow_ms=50)
async def _catalog_worker(session_id, stage, func, *args, **kwargs):
    """Distinguish executor pressure, catalog work and delayed loop resumption."""
    submitted = time.perf_counter()

    def work():
        entered = time.perf_counter()
        cpu_started = time.thread_time()
        result = func(*args, **kwargs)
        return result, entered, time.perf_counter(), time.thread_time() - cpu_started

    result, entered, finished, cpu = await asyncio.to_thread(work)
    resumed = time.perf_counter()
    if resumed - submitted >= 0.050:
        logger.info(
            "catalog_worker session=%s stage=%s queue_ms=%.1f work_ms=%.1f resume_ms=%.1f thread_cpu_ms=%.1f",
            session_id, stage, (entered - submitted) * 1000, (finished - entered) * 1000,
            (resumed - finished) * 1000, cpu * 1000,
        )
    return result


async def _combined_tool_registry_revision(
    session_meta: Mapping[str, Any],
    session_id: str = "",
) -> tuple[Any, ...]:
    """Return cheap generations for every source that shapes the catalog."""
    from agent_extensions import extension_catalog_generation

    _revision_started = time.perf_counter()
    _stage_started = _revision_started
    mcp_revision = await agent_mcp.get_tool_catalog_revision()
    _mcp_ms = _timing_ms(_stage_started)
    _stage_started = time.perf_counter()
    session_shape = json.dumps(
        {
            "is_subagent": bool(session_meta.get("is_subagent")),
            "agent_team_member_id": session_meta.get("agent_team_member_id"),
            "subagent_depth": session_meta.get("subagent_depth"),
            "subagent_type": session_meta.get("subagent_type"),
            "readonly_strict": session_meta.get("readonly_strict"),
            "model_profile_id": session_meta.get("model_profile_id"),
            "fork_runtime_config": session_meta.get("fork_runtime_config"),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    _shape_ms = _timing_ms(_stage_started)
    _stage_started = time.perf_counter()
    extension_revision = extension_catalog_generation()
    _extension_ms = _timing_ms(_stage_started)
    _stage_started = time.perf_counter()
    host_revision = await _catalog_worker(session_id, "host_revision", host_tool_invokers.catalog_revision)
    _host_ms = _timing_ms(_stage_started)
    _stage_started = time.perf_counter()
    executor_revision = executor_config_generation()
    _executor_ms = _timing_ms(_stage_started)
    _revision_ms = _timing_ms(_revision_started)
    if _revision_ms >= 50:
        logger.info(
            "tool_registry_revision_detail total_ms=%d mcp_ms=%d session_shape_ms=%d extension_ms=%d host_ms=%d executor_ms=%d",
            _revision_ms, _mcp_ms, _shape_ms, _extension_ms, _host_ms, _executor_ms,
        )
    model_shape = None
    if session_id and tool_search.load_config().enabled != "off":
        try:
            _, model, _, context_window = resolve_executor_config_for_session(session_id)
            model_shape = (model, context_window)
        except Exception:
            pass
    return (mcp_revision, extension_revision, host_revision, executor_revision, session_shape,
            tool_search.config_revision(), model_shape)


def _short_registry_revision(revision: Any) -> str:
    """Compact repr of a combined registry revision for drift diagnostics."""
    try:
        parts = [str(item) for item in tuple(revision)]
    except Exception:
        return repr(revision)[:120]
    return "|".join(part[:48] for part in parts)


def _schedule_tool_registry_revalidate(
    state: State,
    session_meta: Mapping[str, Any],
    target_revision: tuple[Any, ...],
) -> bool:
    """Rebuild the combined tool registry off the critical path.

    Called when the cached registry's revision no longer matches.  Returns
    True so the caller may serve the stale catalog for the current request;
    the rebuild lands in ``_combined_tool_registry_cache`` for the next one.
    Only one rebuild per session state is in flight at a time.
    """
    sid = str(state.get("session_id") or "").strip()
    if not sid or state.get("_tool_registry_revalidating"):
        return True
    state["_tool_registry_revalidating"] = True
    rebuild_meta = dict(session_meta) if isinstance(session_meta, Mapping) else None

    async def _rebuild() -> None:
        started = time.perf_counter()
        try:
            registry = await build_combined_tool_registry_for_session(
                sid,
                session_meta=rebuild_meta,
            )
            state["_combined_tool_registry_cache"] = {
                "revision": target_revision,
                "registry": registry,
                "definitions": registry.definitions(),
            }
            logger.info(
                "background tool registry rebuilt: session=%s ms=%d",
                sid,
                int((time.perf_counter() - started) * 1000),
            )
        except Exception as exc:
            logger.warning(
                "background tool registry rebuild failed: session=%s error=%s",
                sid,
                exc,
            )
        finally:
            state.pop("_tool_registry_revalidating", None)

    task = asyncio.create_task(_rebuild())
    state["_tool_registry_revalidate_task"] = task
    return True


def _build_host_tool_catalog(session_meta, loaded_plugins=None):
    """Read live bundled enablement once in this synchronous catalog pass."""
    from plugins.host import bundled_host_availability_scope

    with bundled_host_availability_scope():
        from session_workspace import workspace_tool_definitions
        combined_tools = [*OPENAI_TOOL_DEFINITIONS, *workspace_tool_definitions()]
        source_by_name = {}
        for definition in combined_tools:
            name = _model_tool_definition_name(definition)
            if not name:
                continue
            if host_tool_invokers.has(name):
                source_by_name[name] = (ToolInvocationKind.HOST_SERVICE, host_tool_invokers.owner(name))
            elif name in tools_dict:
                source_by_name[name] = (ToolInvocationKind.HOST, "core.tools")
            else:
                source_by_name[name] = (ToolInvocationKind.HOST_SERVICE, "core.services")
        combined_tools = [
            item for item in combined_tools
            if not (host_tool_invokers.has(_model_tool_definition_name(item))
                    and not host_tool_invokers.is_enabled(_model_tool_definition_name(item)))
        ]
        try:
            from agent_extensions import bundled_host_tool_definitions

            bundled_tools = bundled_host_tool_definitions(session_meta=session_meta, loaded_plugins=loaded_plugins)
            combined_tools.extend(bundled_tools)
            for definition in bundled_tools:
                name = _model_tool_definition_name(definition)
                if name and host_tool_invokers.has(name) and host_tool_invokers.is_enabled(name):
                    source_by_name[name] = (ToolInvocationKind.HOST_SERVICE, host_tool_invokers.owner(name))
        except Exception as exc:
            logger.warning("bundled host tool definitions failed and were skipped: %s", exc)
        return combined_tools, source_by_name


def _simplify_external_tool_names(
    registry: ToolRegistry,
    plugin_contracts: Mapping[str, Mapping[str, Any]],
    inherited_sources: Optional[Mapping[str, str]] = None,
) -> None:
    from tool_naming import ToolNameSource, allocate_tool_names

    sources = []
    for descriptor in registry.descriptors():
        name = descriptor.name
        if descriptor.invocation_kind is ToolInvocationKind.MCP:
            identity = agent_mcp.get_tool_identity(name)
            if identity is not None:
                alias, local_name = identity
                plugin_id, separator, server_name = alias.partition("/")
                sources.append(ToolNameSource(
                    name, local_name, plugin_id if separator else "",
                    server_name if separator else alias,
                ))
        elif descriptor.invocation_kind is ToolInvocationKind.PLUGIN:
            contract = plugin_contracts.get(name) or {}
            if contract.get("local_name"):
                sources.append(ToolNameSource(
                    name, contract["local_name"], str(contract.get("plugin_id") or ""),
                ))
    source_names = {source.source_name for source in sources}
    source_names.update(source_name for source_name in (inherited_sources or {}).values()
                        if (descriptor := registry.resolve(source_name)) is not None
                        and descriptor.invocation_kind is ToolInvocationKind.UNAVAILABLE)
    reserved = (registry.names() - source_names) | tool_search.BRIDGE_NAMES | REMOVED_TOOL_ERRORS.keys()
    # Forks retain the exact names in their parent snapshot, with source IDs
    # carried separately so profile filtering and dispatch remain unambiguous.
    inherited_names = {}
    for model_name, source_name in (inherited_sources or {}).items():
        if source_name in source_names and model_name not in reserved:
            inherited_names[source_name] = model_name
    names = allocate_tool_names(
        [source for source in sources if source.source_name not in inherited_names],
        reserved=reserved | frozenset(inherited_names.values()),
    )
    registry.rename_tools(names | inherited_names)


_RUN_TOOL_SCOPE: ContextVar = ContextVar("run_tool_scope", default=None)


def run_tool_scope_for(session_id: str) -> Dict[str, Any]:
    """当前这一轮该会话的工具范围覆盖（没有就返回空 dict）。"""
    scope = (_RUN_TOOL_SCOPE.get() or {}).get(str(session_id or "").strip())
    return {k: v for k, v in scope.items() if k != "previous"} if isinstance(scope, dict) else {}


def set_run_tool_scope(
    session_id: str,
    *,
    allow: Optional[Iterable[str]] = None,
    deny: Optional[Iterable[str]] = None,
    run_id: str = "",
    context: Optional[Dict[str, Any]] = None,
) -> str:
    """给**这一次 run** 收窄工具（不写会话 metadata）。

    返回 token，跑完用 `clear_run_tool_scope(session_id, token)` 还原。
    只影响 `build_combined_tool_registry_for_session` 组装出的目录，
    也就是"模型看得到哪些工具"；没有该会话的其它轮次不受影响。
    """
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    token = uuid.uuid4().hex
    scopes = dict(_RUN_TOOL_SCOPE.get() or {})
    scope = {
        "token": token,
        "run_id": str(run_id or ""),
        "deny": [str(x).strip() for x in (deny or []) if str(x).strip()],
        "context": dict(context or {}),
        "previous": scopes.get(sid),
    }
    if allow is not None:
        scope["allow"] = [str(x).strip() for x in allow if str(x).strip()]
    scopes[sid] = scope
    _RUN_TOOL_SCOPE.set(scopes)
    return token


def clear_run_tool_scope(session_id: str, token: str = "") -> None:
    """撤掉覆盖；token 对不上就不动（避免清掉别人设的那一层）。"""
    sid = str(session_id or "").strip()
    scopes = dict(_RUN_TOOL_SCOPE.get() or {})
    current = scopes.get(sid)
    if not isinstance(current, dict):
        return
    if token and str(current.get("token") or "") != str(token):
        return
    previous = current.get("previous")
    if previous:
        scopes[sid] = previous
    else:
        scopes.pop(sid, None)
    _RUN_TOOL_SCOPE.set(scopes)


async def build_combined_tool_registry_for_session(
    session_id: str,
    *,
    session_meta: Optional[Dict[str, Any]] = None,
    awaiter: Optional[Callable[[Any, str], Any]] = None,
    timing_callback: Optional[Callable[[str, float], None]] = None,
    include_mcp: bool = True,
) -> ToolRegistry:
    """Build the exact source-aware tool catalog for a main-model request.

    The context-token preview and the live ReAct request share this builder so
    tool schemas cannot silently disappear from the pre-send estimate.  Tool
    ownership is recorded at registration time; execution must not infer it
    from a model-visible function-name prefix.  ``include_mcp=False`` skips
    the MCP section entirely: on a cold process start the stdio servers may
    take tens of seconds to start, and the request must not block on them —
    a background rebuild picks the MCP tools up once they are registered.
    """
    sid = str(session_id or "").strip()
    if session_meta is None:
        try:
            session_meta = session_manager._load_metadata(sid) or {}
        except Exception:
            session_meta = {}
    if not isinstance(session_meta, dict):
        session_meta = {}
    # ⭐ 单轮工具范围覆盖（run-scoped）：插件可以在这一轮跑之前调
    #    `set_run_tool_scope(sid, allow=[...])`，只影响这一次工具目录组装，
    #    不写会话 metadata —— 同一条会话的其它轮仍是全量工具。
    #    用例：B站插件借值班会话回私信，但那一轮只准用 bili_*，碰不到 shell/文件。
    _scope = run_tool_scope_for(sid)
    if _scope:
        session_meta = dict(session_meta)
        if "allow" in _scope:
            session_meta["tool_allowlist"] = list(_scope["allow"])
            session_meta["tool_allowlist_active"] = True
        if _scope.get("deny"):
            session_meta["tool_deny"] = list(_scope["deny"])
        session_meta["_plugin_run_policy"] = dict(_scope.get("context") or {})

    started = time.perf_counter()
    try:
        # load_plugins schedules its stale refresh on the current loop. Obtain
        # that immutable catalog here; calling it from a plain worker would
        # turn a stale hit into a synchronous directory rescan.
        try:
            from agent_extensions import load_plugins
            loaded_plugins = tuple(load_plugins().plugins)
        except Exception as exc:
            logger.warning("bundled host plugin catalog failed and was skipped: %s", exc)
            loaded_plugins = ()
        combined_tools, source_by_name = await _catalog_worker(
            sid, "host_definitions", _build_host_tool_catalog, session_meta, loaded_plugins)
    finally:
        if timing_callback is not None:
            timing_callback("host_tool_definitions", started)
    plugin_contracts_by_name: Dict[str, Dict[str, Any]] = {}

    def _remember_sources(
        definitions: List[Dict[str, Any]],
        invocation_kind: ToolInvocationKind,
        owner: str,
    ) -> None:
        for definition in definitions:
            name = _model_tool_definition_name(definition)
            if name:
                source_by_name.setdefault(name, (invocation_kind, owner))

    async def _load_optional_tools(
        timing_stage: str,
        factory,
        *,
        await_stage: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        started = time.perf_counter()
        try:
            pending = factory()
            rows = (
                await awaiter(pending, await_stage or timing_stage)
                if awaiter is not None
                else await pending
            )
            return [dict(item) for item in (rows or []) if isinstance(item, dict)]
        except _SteerRestartRequested:
            raise
        except Exception as exc:
            logger.warning(
                "%s tool definitions failed and were skipped: %s",
                timing_stage,
                exc,
            )
            return []
        finally:
            if timing_callback is not None:
                timing_callback(timing_stage, started)

    mcp_tools: List[Dict[str, Any]] = []
    if include_mcp:
        mcp_tools = await _load_optional_tools(
            "mcp_tool_definitions",
            agent_mcp.get_published_tool_definitions,
            await_stage="tool_definitions",
        )
    _remember_sources(mcp_tools, ToolInvocationKind.MCP, "mcp")
    combined_tools.extend(mcp_tools)
    try:
        from agent_extensions import plugin_tool_definitions

        plugin_tools = await _load_optional_tools(
            "plugin_tool_definitions", plugin_tool_definitions
        )
        from agent_extensions import plugin_tool_contracts

        try:
            plugin_contracts_by_name = await plugin_tool_contracts()
        except Exception as exc:
            logger.warning("plugin tool contracts failed and were skipped: %s", exc)
        _remember_sources(plugin_tools, ToolInvocationKind.PLUGIN, "plugins")
        combined_tools.extend(plugin_tools)
    except _SteerRestartRequested:
        raise
    except Exception as exc:
        logger.warning("plugin_tool_definitions tool definitions failed and were skipped: %s", exc)

    started = time.perf_counter()
    try:
        from agent_subagent import filter_tools_for_session, inject_task_model_profiles

        combined_tools = filter_tools_for_session(combined_tools, session_meta)
        combined_tools = inject_task_model_profiles(combined_tools)
    except Exception as exc:
        if session_meta.get("tool_allowlist_active") or session_meta.get("tool_allowlist") or session_meta.get("tool_deny") or tool_search.load_config().enabled != "off":
            raise RuntimeError("Cannot assemble deferred tools without session profile filtering") from exc
        logger.warning("subagent tool filtering failed and was skipped: %s", exc)
    finally:
        if timing_callback is not None:
            timing_callback("subagent_tool_filter", started)

    fork_runtime_config = session_meta.get("fork_runtime_config")
    inherited_tools = (
        fork_runtime_config.get("authorized_tools", fork_runtime_config.get("tools"))
        if isinstance(fork_runtime_config, dict)
        else None
    )
    inherited_sources = (
        fork_runtime_config.get("tool_sources", {})
        if isinstance(fork_runtime_config, dict) else {}
    )
    if not isinstance(inherited_sources, dict):
        inherited_sources = {}
    inherited_sources = {name: source for name, source in inherited_sources.items()
                         if isinstance(name, str) and isinstance(source, str)}
    if isinstance(inherited_tools, list) and inherited_tools:
        try:
            combined_tools = json.loads(json.dumps(inherited_tools, ensure_ascii=False))
            for definition in combined_tools:
                name = _model_tool_definition_name(definition)
                if name in inherited_sources:
                    definition["function"]["name"] = inherited_sources[name]
        except (TypeError, ValueError):
            logger.warning(
                "Ignoring invalid inherited fork tool definitions for session=%s",
                sid,
            )

    # Fork snapshots may predate a child's profile. Disclosure can only expose
    # the catalog left after that profile has been applied.
    if isinstance(inherited_tools, list) and inherited_tools:
        from agent_subagent import filter_tools_for_session
        combined_tools = filter_tools_for_session(combined_tools, session_meta)

    registration_started = time.perf_counter()
    registry = ToolRegistry()
    for definition in combined_tools:
        name = _model_tool_definition_name(definition)
        invocation_kind, owner = source_by_name.get(
            name,
            (ToolInvocationKind.UNAVAILABLE, "inherited"),
        )
        policy = ToolExecutionPolicy()
        if invocation_kind is ToolInvocationKind.HOST_SERVICE and host_tool_invokers.has(name):
            policy = host_tool_invokers.policy(name)
        elif invocation_kind is ToolInvocationKind.HOST:
            policy = builtin_tool_policy(name)
        elif invocation_kind is ToolInvocationKind.PLUGIN:
            plugin_id = (plugin_contracts_by_name.get(name) or {}).get("plugin_id")
            if plugin_id:
                owner = f"plugin:{plugin_id}"
            policy = plugin_tool_policy(
                (plugin_contracts_by_name.get(name) or {}).get("effect", "")
            )
        elif invocation_kind is ToolInvocationKind.MCP:
            identity = agent_mcp.get_tool_identity(name)
            if identity is not None:
                owner = f"mcp:{identity[0]}"
        try:
            registry.register_definition(
                definition,
                invocation_kind=invocation_kind,
                owner=owner,
                invoker_id=(
                    name
                    if invocation_kind is ToolInvocationKind.HOST_SERVICE
                    and host_tool_invokers.has(name)
                    else ""
                ),
                emit_pending=(
                    host_tool_invokers.emits_pending(name)
                    if invocation_kind is ToolInvocationKind.HOST_SERVICE
                    and host_tool_invokers.has(name)
                    else True
                ),
                effect=(
                    policy.effect
                ),
                parallel_safe=policy.parallel_safe,
                pressure_limited=policy.pressure_limited,
                interactive=policy.interactive,
                early_stream_safe=policy.early_stream_safe,
                interruptibility=policy.interruptibility,
            )
        except DuplicateToolError as exc:
            # A later optional source must never shadow an already registered
            # capability.  Keep the first registration and fail the conflict
            # closed without breaking the rest of the Agent request.
            logger.warning("Duplicate tool registration was skipped: %s", exc)
        except ToolRegistryError as exc:
            logger.warning("Invalid tool registration was skipped: %s", exc)
    if timing_callback is not None:
        timing_callback("tool_registry_register", registration_started)
    policy_started = time.perf_counter()
    _simplify_external_tool_names(registry, plugin_contracts_by_name, inherited_sources)
    from session_control.configuration import active_config, filter_registry
    filter_registry(registry, active_config(sid, session_meta))
    from host_tool_contracts import filter_preferred_mcp_tools
    filter_preferred_mcp_tools(registry, agent_mcp.get_tool_identity)
    try:
        _, _, _, tool_context_window = resolve_executor_config_for_session(sid)
    except Exception:
        tool_context_window = None
    if timing_callback is not None:
        timing_callback("tool_registry_policy", policy_started)
    disclosure_started = time.perf_counter()
    await _catalog_worker(
        sid, "disclosure", tool_search.assemble, registry,
        context_window=tool_context_window,
        pinned_names=agent_mcp.get_pinned_tool_names(),
    )
    if timing_callback is not None:
        timing_callback("tool_registry_disclosure", disclosure_started)
    return registry


async def build_combined_tool_definitions_for_session(
    session_id: str,
    *,
    session_meta: Optional[Dict[str, Any]] = None,
    awaiter: Optional[Callable[[Any, str], Any]] = None,
    timing_callback: Optional[Callable[[str, float], None]] = None,
) -> List[Dict[str, Any]]:
    """Compatibility wrapper returning only model-facing JSON definitions."""

    registry = await build_combined_tool_registry_for_session(
        session_id,
        session_meta=session_meta,
        awaiter=awaiter,
        timing_callback=timing_callback,
        # Callers of this wrapper sit on user-facing paths (token preview);
        # never block them on stdio MCP startup — the background rebuild adds
        # the MCP tools once servers register.
        include_mcp=agent_mcp.mcp_started(),
    )
    return registry.definitions()


async def _await_retry_delay_or_interrupt(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    delay_sec: float,
) -> bool:
    """Return False when the current run should stop instead of retrying."""
    sid = str(state.get("session_id") or "").strip()
    deadline = time.monotonic() + max(0.0, float(delay_sec or 0.0))
    while time.monotonic() < deadline:
        await _raise_if_steer_requested(state, emit, "network_reconnect")
        if sid and _state_interrupt_requested(state):
            return False
        await asyncio.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    return True


async def _wait_for_local_network_recovery(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    poll_seconds: float = 15.0,
    require_dns: bool = False,
) -> bool:
    """Sleep without model retries only while the local machine is offline.

    ``require_dns`` is set when the failure was a resolver fault: the OS and
    TCP probes can recover several seconds before name resolution does, and
    resuming early would just burn another candidate chain on a dead resolver.
    """
    sid = str(state.get("session_id") or "").strip()
    state["_runtime_stage"] = "network_waiting"
    announced_at = 0.0
    while True:
        await _raise_if_steer_requested(state, emit, "network_waiting")
        if sid and _state_interrupt_requested(state):
            return False
        recovered = await asyncio.to_thread(machine_network_available)
        if recovered and require_dns:
            recovered = await asyncio.to_thread(local_dns_available)
        if recovered:
            state["_runtime_stage"] = "react"
            if emit:
                await _push_stream_event(
                    state,
                    {
                        "type": "status",
                        "content": "本机网络已恢复，正在继续任务…",
                        "network_recovered": True,
                        "dns_unavailable": False,
                        "ephemeral": True,
                    },
                    emit=emit,
                )
            return True
        now = time.monotonic()
        if emit and (not announced_at or now - announced_at >= 60.0):
            announced_at = now
            await _push_stream_event(
                state,
                {
                    "type": "status",
                    "content": "本机仍处于离线状态，Agent 正在沉睡并等待网络恢复…",
                    "network_waiting": True,
                    "local_network_offline": True,
                    "ephemeral": True,
                },
                emit=emit,
            )
        if not await _await_retry_delay_or_interrupt(state, emit, poll_seconds):
            return False


def _rollback_steer_partial_turn(state: State) -> None:
    marker = state.pop("_steer_rollback_marker", None) if isinstance(state, dict) else None
    if not isinstance(marker, dict):
        return
    llm_history = list(state.get("llm_history", []))
    work_messages = list(state.get("work_messages", []))
    from runtime_v2.execution_journal import close_unfinished_calls
    records = _execution_recovery_snapshot(state["session_id"])["execution_records"]
    sid = str(state["session_id"] or "")
    moved_ids = background_tools.background_ids(sid)
    jobs = state.get("_steer_job_ids") or {}
    llm_history, llm_added = close_unfinished_calls(
        llm_history, records, background_ids=moved_ids, background_jobs=jobs)
    work_messages, work_added = close_unfinished_calls(
        work_messages, records, background_ids=moved_ids, background_jobs=jobs)
    if not llm_added and not work_added:
        return
    state["llm_history"] = llm_history
    state["work_messages"] = work_messages
    state["dialogue"] = derive_dialogue_from_assistant_history(llm_history)
    _persist_state_with_model_replace(state, llm_history, "steer_close_interrupted_tools")
    by_id = {r.get("tool_call_id"): r for r in records}
    state["_interrupted_tool_events"] = [{
        "type": "tool_call", "tool_call_id": result.tool_call_id,
        "tool": by_id.get(result.tool_call_id, {}).get("tool", "tool"),
        "args": by_id.get(result.tool_call_id, {}).get("args", {}),
        "result": result.content,
        "execution_status": ("completed" if result.tool_call_id in jobs else
                             "background" if result.tool_call_id in moved_ids else "interrupted"),
        "background_execution": result.tool_call_id in moved_ids,
        **({"background_job_id": jobs[result.tool_call_id]} if result.tool_call_id in jobs else {}),
        "react_iter": by_id.get(result.tool_call_id, {}).get("react_iter"),
        "execution_id": by_id.get(result.tool_call_id, {}).get("execution_id"),
        "stream_seq": by_id.get(result.tool_call_id, {}).get("stream_seq"),
    } for result in llm_added]


def _execution_recovery_snapshot(session_id: str) -> dict:
    from runtime_v2.execution_journal import ExecutionJournal
    if not _runtime_v2_is_primary():
        return {"execution_records": [], "last_final_seq": 0}
    return ExecutionJournal(session_manager.sessions_dir,
                            getattr(session_manager, "_resolve_session_path", None)).read(session_id)


def _restore_execution_context(state: State) -> None:
    """Close interrupted calls and expose saved progress before API sanitizing."""
    from runtime_v2.execution_journal import close_unfinished_calls
    recovery = _execution_recovery_snapshot(state["session_id"])
    records = recovery["execution_records"]
    continuation = next((row for row in reversed(records) if row.get("kind") == "continuation"
                         and row.get("process_group_id") == recovery.get("process_group_id")
                         and row.get("status") == "generating"), None)
    if continuation and not state.get("_execution_context_restored"):
        state["_output_length_retries"] = int(continuation.get("extra_requests") or 0)
        state["_output_continuation"] = str(continuation.get("content") or "")
    llm, added = close_unfinished_calls(list(state.get("llm_history") or []), records, reason="runtime_recovery")
    work, _ = close_unfinished_calls(list(state.get("work_messages") or []), records, reason="runtime_recovery")
    if not state.get("_execution_context_restored"):
        state["_execution_context_restored"] = True
        fragments = []
        known_calls = {str(call.get("id") or "") for message in llm
                       if isinstance(message, AssistantMessage) for call in (message.tool_calls or [])}
        for row in records:
            if row.get("kind") == "continuation":
                continue
            orphan_result = row.get("kind") == "tool" and row.get("tool_call_id") not in known_calls
            interrupted_reasoning = row.get("kind") == "reasoning" and row.get("status") != "completed"
            if ((row.get("ui_committed") and not orphan_result and not interrupted_reasoning)
                    or row.get("run_id") == state.get("_runtime_v2_run_id")
                    or int(row.get("last_runtime_seq") or 0) <= recovery.get("last_final_seq", 0)):
                continue
            text = row.get("result") or row.get("content") or row.get("output") or row.get("arguments_raw")
            if text:
                purpose = str(row.get("args") or row.get("arguments_raw") or "") if orphan_result else ""
                fragments.append(f"{row.get('kind')} / {row.get('tool', '')} / {row.get('status')} / {purpose}: {text}")
        if fragments:
            note = SystemMessage(content="[恢复进度：以下是上次运行已收到的记录。参数草稿未执行；已完成的工具不要重复执行，外部操作状态未知时先核实。]\n" + "\n".join(fragments))
            llm.append(note)
            work.append(note)
            added.append(note)
    state["llm_history"], state["work_messages"] = llm, work
    if added:
        state["dialogue"] = derive_dialogue_from_assistant_history(llm)
        _persist_state_with_model_replace(state, llm, "restore_execution_progress")


def _append_execution_progress_note(state: State, reason: str) -> None:
    from runtime_v2.execution_journal import execution_progress_note
    records = _execution_recovery_snapshot(state["session_id"])["execution_records"]
    records = [row for row in records if row.get("run_id") == state.get("_runtime_v2_run_id")
               and row.get("stream_seq") == state.get("_active_stream_seq")]
    content = execution_progress_note(records, reason=reason)
    if content:
        message = SystemMessage(content=content)
        state["llm_history"].append(message)
        state["work_messages"].append(message)
        _persist_state_with_model_append(state, message)


def _checkpoint_output_continuation(state: State, *, status="generating") -> None:
    if _runtime_v2_is_primary():
        from runtime_v2.execution_journal import ExecutionJournal
        ExecutionJournal(session_manager.sessions_dir,
                         getattr(session_manager, "_resolve_session_path", None)).checkpoint_continuation(
                             state["session_id"], str(state.get("_runtime_v2_run_id") or ""), state, status=status)


def _runtime_v2_latest_seq(session_id: str) -> int:
    sid = str(session_id or "").strip()
    if not sid or not _runtime_v2_is_primary():
        return 0
    try:
        from runtime_v2.event_log import SessionEventLog

        log = SessionEventLog(
            session_manager.sessions_dir,
            path_resolver=getattr(session_manager, "_resolve_session_path", None),
        )
        return max(0, int(log.next_seq(sid)) - 1)
    except Exception:
        return 0


async def _consume_steer_messages(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
    *,
    modes: Optional[set[str]] = None,
    after_turn: bool = False,
) -> bool:
    sid = str(state.get("session_id") or "").strip()
    run_id = str(state.get("_runtime_v2_run_id") or "").strip()
    items = _claim_session_steers(sid, run_id, modes=modes, after_turn=after_turn, run_state=state)
    if not items:
        return False
    work_messages = list(state.get("work_messages", []))
    llm_history = list(state.get("llm_history", []))
    changed = False
    for item in items:
        text = str((item or {}).get("content") or "").strip()
        ui_text = str((item or {}).get("ui_content") or text).strip()
        if not text:
            continue
        steer_id = str((item or {}).get("id") or "")
        steer_mode = str((item or {}).get("mode") or "interrupt")
        metadata = {"steer_id": steer_id, "client_id": str(item.get("client_id") or ""),
                    "steer_mode": steer_mode}
        if item.get('ui_attachments'):metadata['attachments']=item['ui_attachments']
        content = item.get("user_content") or text
        if after_turn:
            state["_pending_queued_turn_id"] = steer_id
            state["_queued_turn_committed"] = False
            state["_runtime_v2_turn_id"] = steer_id
            state["_change_review_turn_id"] = steer_id
            state["_submitted_user_input"] = text
            state["_tool_review_assistant_context"] = []
            state["_tool_review_user_followups"] = []
            queued_source = _normalize_run_source(item.get("source"))
            if queued_source:
                state["_run_source"] = queued_source
                metadata["source"] = queued_source
            metadata.update(queued_followup=True, turn_id=steer_id, preserve_unread_result=True)
            prompt_hook = await _dispatch_state_hook(
                "UserPromptSubmit", state,
                {"matcher_value": text, "input": {"prompt": text}}, emit,
            )
            if prompt_hook.blocked or prompt_hook.should_pause or prompt_hook.requires_approval:
                reason = _hook_decision_reason(prompt_hook, "UserPromptSubmit Hook rejected this prompt.")
                transition_session_steer(sid, steer_id, {"claimed"}, "failed",
                                         expected_claimant=run_id, error=reason)
                raise RuntimeError(reason)
            if prompt_hook.updated_input is not None:
                text = str(prompt_hook.updated_input.get("prompt", prompt_hook.updated_input.get("user_input", text)))
            content = item.get("user_content") or text
            if isinstance(content, list) and prompt_hook.updated_input is not None:
                content = [{"type": "text", "text": text}, *[x for x in content if x.get("type") != "text"]]
            elif prompt_hook.updated_input is not None:
                content = text
        if _normalize_run_source(item.get("source")) == "im":
            from attachments import get_attachment_store
            from attachments.admission import AdmissionContext, admit_content_async
            from attachments.im import inline_enabled, prepare_im_input
            text, blocks = prepare_im_input(text, content)
            ui_text, _ = prepare_im_input(ui_text)
            content = await admit_content_async(
                blocks if isinstance(blocks, list) else text,
                AdmissionContext(get_attachment_store(WORK_DIR), inline_local=inline_enabled()),
                scan_paths=True, scan_remote=True,
            )
        if not after_turn and _should_tag_user_steer(
            item.get("source"),
            client_id=item.get("client_id"),
            operation_id=steer_id,
        ):
            content = _prepend_user_steer_tag(content)
        msg = UserMessage(content=content)
        try:
            if not _state_run_has_write_fence(state):
                raise asyncio.CancelledError()
            committed = _runtime_v2_commit_user_turn(
                state,
                msg,
                ui_content=ui_text,
                ui_type="user" if after_turn else "user_steer",
                operation_id=steer_id or str((item or {}).get("client_id") or ""),
                ui_metadata=metadata,
            )
            if not committed:
                _persist_state_with_model_append(state, msg)
            if after_turn:
                state["_queued_turn_committed"] = True
                from session_lifecycle import mark_run_running
                mark_run_running(sid, run_id, phase_seq=int(state.get("_runtime_v2_user_turn_seq") or 0))
        except asyncio.CancelledError:
            # The successor can take all uncommitted rows without waiting for
            # the stale-claim timeout. Never release another owner's claim.
            for pending in items:
                transition_session_steer(
                    sid, pending["id"], {"claimed"}, "queued",
                    expected_claimant=run_id, claimed_by="", claimed_at=0,
                )
            raise
        except Exception:
            transition_session_steer(sid, steer_id, {"claimed"}, "failed",
                                     expected_claimant=run_id, error="user turn commit failed")
            raise
        deduplicated_commit = bool(state.pop("_last_user_turn_was_deduplicated", False))
        if deduplicated_commit and _runtime_v2_is_primary():
            llm_history = [_dict_to_message(m) for m in visible_history(
                _load_runtime_v2_model_history_dicts(sid), sid, state=state)]
            work_messages = list(llm_history)
        else:
            work_messages.append(msg)
            llm_history.append(msg)
        state["user_input"] = text
        if after_turn and prompt_hook.additional_context:
            hook_msg = SystemMessage(content=f"[Hook additional context · UserPromptSubmit]\n{prompt_hook.additional_context}")
            work_messages.append(hook_msg)
            llm_history.append(hook_msg)
            state["work_messages"] = work_messages
            state["llm_history"] = llm_history
            _persist_state_with_model_append(state, hook_msg)
        _workflow_callbacks().call("capture_dialogue",
            state,
            "user",
            ui_text,
            kind="question" if after_turn else "followup",
        )
        if not after_turn:
            _capture_tool_review_user_followup(state, ui_text)
        state["dialogue"] = derive_dialogue_from_assistant_history(llm_history)
        state["work_messages"] = work_messages
        state["llm_history"] = llm_history
        if not deduplicated_commit:
            await _push_stream_event(
                state,
                {
                    "type": "user" if after_turn else "user_steer",
                    "content": ui_text,
                    "steer": not after_turn,
                    **metadata,
                    "attachments": item.get("ui_attachments") or [],
                    "_runtime_v2_committed": committed,
                },
                emit=emit,
            )
        transition_session_steer(
            sid,
            steer_id,
            {"claimed"},
            "consumed",
            expected_claimant=run_id,
            consumed_by=run_id,
            consumed_at=time.time(),
        )
        if after_turn:
            state.pop("_pending_queued_turn_id", None)
            state.pop("_queued_turn_committed", None)
        changed = True
    return changed


def _progress_hint_to_stream_event(item: Any) -> Dict[str, Any]:
    """将 agent_memory 进度回调转为 SSE 事件（裁剪 / 压缩摘要 / 要点分轨）。"""
    if isinstance(item, dict) and item.get("type"):
        return item
    if isinstance(item, str):
        item = {"content": item, "progress_kind": "trim"}
    kind = str((item or {}).get("progress_kind") or "trim")
    if item.get("persist_body") is not None:
        body_map = {
            "trim": "context_trim_body",
            "summary": "context_summary_body",
            "key": "key_context_body",
        }
        return {
            "type": body_map.get(kind, "context_summary_body"),
            "content": str(item.get("persist_body") or ""),
        }
    if item.get("stream_delta") is not None:
        delta_map = {
            "trim": "context_trim_delta",
            "summary": "context_summary_delta",
            "key": "key_context_delta",
        }
        return {
            "type": delta_map.get(kind, "context_summary_delta"),
            "delta": str(item.get("stream_delta") or ""),
            "ephemeral": True,
        }
    type_map = {
        "trim": "context_trim_progress",
        "summary": "context_summary_progress",
        "key": "key_context_progress",
    }
    return {
        "type": type_map.get(kind, "context_trim_progress"),
        "content": str((item or {}).get("content") or ""),
    }


async def _await_thread_with_sse_keepalive(
    factory,
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
    interval_sec: float = 12.0,
    *,
    thread_hint_queue: Optional[queue.Queue] = None,
    keepalive_event: Optional[Dict[str, Any]] = None,
    defer_steer: bool = False,
):
    """
    在线程中运行无参 factory()；等待期间周期性推送 ephemeral keepalive，
    避免上下文压缩等长时间同步调用期间 SSE 无字节，被反向代理/浏览器判定掉线。
    若提供 thread_hint_queue，则在等待循环中即时 drain 并推送 status（压缩阶段进度）。
    当 defer_steer=True 时，不因用户 steer 强行中断该线程（仍响应显式中断/写围栏失效），
    而是将挂起的 interrupt steer 标记为 deferred，待本次操作完成后再由外层消费。
    """
    loop = asyncio.get_running_loop()
    sid = str(state.get("session_id") or "").strip() if isinstance(state, dict) else ""
    deferred_seen = False
    task = asyncio.create_task(asyncio.to_thread(factory))
    last_keep = loop.time()
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=0.05)
            if defer_steer:
                if _has_session_steers(sid, modes={"interrupt"}):
                    deferred_seen = True
                    _set_session_steers_deferred(sid, True, run_state=state)
            else:
                await _raise_if_steer_requested(state, emit, "thread_wait")
            if (
                not _state_run_has_write_fence(state)
                or _state_interrupt_requested(state)
            ):
                raise asyncio.CancelledError()
            if thread_hint_queue is not None and emit:
                while True:
                    try:
                        item = thread_hint_queue.get_nowait()
                    except queue.Empty:
                        break
                    ev = _progress_hint_to_stream_event(item)
                    await _push_stream_event(state, ev, emit=emit)
                    await asyncio.sleep(0)
            if task in done:
                if thread_hint_queue is not None and emit:
                    while True:
                        try:
                            item = thread_hint_queue.get_nowait()
                        except queue.Empty:
                            break
                        ev = _progress_hint_to_stream_event(item)
                        await _push_stream_event(state, ev, emit=emit)
                        await asyncio.sleep(0)
                return task.result()
            now = loop.time()
            if emit and now - last_keep >= interval_sec:
                ev = dict(keepalive_event or {"type": "sse_keepalive", "ephemeral": True})
                if not ev.get("type"):
                    ev["type"] = "sse_keepalive"
                if "ephemeral" not in ev:
                    ev["ephemeral"] = True
                await _push_stream_event(state, ev, emit=emit)
                last_keep = now
    finally:
        if deferred_seen:
            _set_session_steers_deferred(sid, False, run_state=state)
        if not task.done():
            task.add_done_callback(_discard_task_result)
            task.cancel()


async def _await_context_policy_idle_for_session(
    state: State,
    emit: Optional[Callable[[Dict[str, Any]], Any]],
) -> None:
    sid = str(state.get("session_id") or "").strip()
    if not sid:
        return
    lock = _context_policy_lock_for_session(sid)
    if lock.acquire(blocking=False):
        lock.release()
        return
    await _push_stream_event(
        state,
        {
            "type": "status",
            "ephemeral": True,
            "content": "检测到同会话仍有未结束的上下文压缩，等待其完成后再继续 ReAct。",
        },
        emit=emit,
    )
    became_idle = await _await_thread_with_sse_keepalive(
        lambda: _wait_context_policy_idle(sid, CONTEXT_POLICY_IDLE_TIMEOUT_SEC),
        state,
        emit,
        interval_sec=5.0,
    )
    if not became_idle:
        raise RuntimeError(
            "context compression worker did not stop within "
            f"{CONTEXT_POLICY_IDLE_TIMEOUT_SEC:g}s; this run was terminated "
            "instead of waiting indefinitely"
        )


async def _emit_tool_pending_sse(
    emit: Optional[Callable],
    tool_name: str,
    tool_args: Any,
    tool_call_id: str,
    react_iter: int,
    tool_call_index: Optional[int] = None,
) -> None:
    """工具实际执行前推送占位（不落 ui_events），前端显示「xxx 工具执行中」。"""
    if not emit:
        return
    try:
        payload = {
            "type": "tool_pending",
            "ephemeral": True,
            "tool": redact_sensitive_tool_text(tool_name),
            "args": redact_sensitive_tool_obj(tool_args),
            "command_preview": _tool_command_preview(tool_name, tool_args),
            "tool_call_id": tool_call_id or "",
            "tool_call_index": tool_call_index,
            "react_iter": int(react_iter),
        }
        r = emit(payload)
        if inspect.isawaitable(r):
            await r
        await asyncio.sleep(0)
    except Exception:
        pass


async def _emit_tool_approval_required_sse(
    emit: Optional[Callable],
    session_id: str,
    approval_id: str,
    tool_name: str,
    title: str,
    message: str,
    subtitle: str = "",
    tool_call_id: str = "",
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    """Emit the already-persisted approval request to connected clients."""
    if not emit:
        return
    try:
        payload = {
            "type": "approval_requested",
            "status": "pending",
            "kind": "approval",
            "_runtime_v2_committed": True,
            "approval_id": approval_id,
            "session_id": session_id,
            "tool": redact_sensitive_tool_text(tool_name),
            "title": redact_sensitive_tool_text(title),
            "message": redact_sensitive_tool_text(message),
            "subtitle": redact_sensitive_tool_text(subtitle or ""),
            "tool_call_id": str(tool_call_id or ""),
        }
        if extra:
            for key, value in dict(extra).items():
                payload[str(key)] = (
                    redact_sensitive_tool_text(value)
                    if isinstance(value, str)
                    else value
                )
        r = emit(payload)
        if inspect.isawaitable(r):
            await r
        await asyncio.sleep(0)
    except Exception:
        pass



_DANGER_APPROVAL_CONSEQUENCES = {
    "process.destructive": (
        "后果：这是破坏性命令（如强制删除、格式化、磁盘写入、关机/重启等），"
        "执行后可能导致文件永久丢失或系统不可用，且无法撤销。"
        "请再次核对目标路径与影响范围后决定。"
    ),
}


def _security_approval_spec(
    tool_name: str,
    tool_args: Dict[str, Any],
    decision: SecurityDecision,
    request: Any,
    workspace: Path,
) -> Dict[str, Any]:
    preview = _tool_command_preview(tool_name, tool_args)
    workspace_switch = request.action == "session.switch_work_dir"
    runtime_restart = request.action == "runtime.restart"
    danger = forced_approval_for(decision) and not workspace_switch and not runtime_restart
    force_ask = always_ask_for(decision)
    metadata = dict(getattr(request, "metadata", {}) or {})
    egress_intent = str(metadata.get("egress_intent") or "none")
    one_time_only = bool(decision.constraints.get("one_time_only"))
    # Only forced-approval operations (destructive/dynamic commands) reject a
    # persistent rule. Everything else may be granted "same kind" (删除、网络、
    # 外部路径、MCP/插件均按普通审批处理，与 Claude Code 的规则层一致)。
    unsafe_persistent = danger or force_ask
    rule_info: Dict[str, str] = {}
    if not unsafe_persistent:
        try:
            from security.policy import suggest_rule_pattern

            suggested = suggest_rule_pattern(request, workspace)
            if suggested:
                rule_info = suggested
        except Exception:
            rule_info = {}
    required_dirs = list(decision.constraints.get("required_dirs") or metadata.get("required_dirs") or [])
    # Which red line actually matched (e.g. "递归强制删除 Remove-Item -Recurse
    # -Force"). Recorded so the card and the durable approval both explain the
    # block instead of repeating the generic "Destructive command" line.
    destructive_labels = [str(item) for item in (metadata.get("destructive_labels") or []) if str(item)]
    destructive_kinds = [str(item) for item in (metadata.get("destructive_kinds") or []) if str(item)]
    destructive_summary = "、".join(destructive_labels)
    external_grantable = (
        decision.rule_id in {"external.write", "delete.review", "process.external"}
        and not danger
        and not force_ask
        and bool(required_dirs)
    )
    if workspace_switch:
        approval_title = "切换会话工作目录"
        preview = (f"当前目录：{metadata.get('previous_root', workspace)}\n"
                   f"目标目录：{request.resource}\n原因：{tool_args.get('reason', '')}")
    elif runtime_restart:
        approval_title = "重启后端服务"
        impact = metadata.get("impact") if isinstance(metadata.get("impact"), dict) else {}
        parts = [f"重启原因：{str(tool_args.get('reason') or '').strip()}"]
        change_summary = str(tool_args.get("change_summary") or "").strip()
        if change_summary:
            parts.append(f"改动与验证：{change_summary}")
        resume_hint = str(tool_args.get("resume_hint") or "").strip()
        if resume_hint:
            parts.append(f"重启后计划：{resume_hint}")
        if impact:
            parts.append(
                f"当前影响：{int(impact.get('running_tasks') or 0)} 个运行任务、"
                f"{int(impact.get('background_jobs') or 0)} 个后台命令、"
                f"{int(impact.get('terminals') or 0)} 个终端"
                "（运行任务将保存进度后按策略恢复；后台命令和终端会中断）"
            )
        preview = "\n".join(parts)
    elif tool_name == "web_download":
        url = redact_sensitive_tool_text(str(tool_args.get("url") or "").strip())
        fp = redact_sensitive_tool_text(
            str(
                tool_args.get("path")
                or tool_args.get("target_directory")
                or tool_args.get("file_path")
                or ""
            ).strip()
        )
        approval_title = "确认网络下载"
        preview = "URL：\n" + url + "\n\n保存为（工作区内）：\n" + (fp or "（未指定）")
    elif danger:
        approval_title = "危险命令，需要确认"
    elif egress_intent == "upload":
        approval_title = "数据发送需要确认"
    elif egress_intent == "read":
        approval_title = "网络读取需要确认"
    elif egress_intent in {"unknown", "interactive"}:
        approval_title = "未知网络操作需要确认"
    else:
        approval_title = "安全权限请求"
    try:
        from security import sandbox_health

        guard = sandbox_health()
        enforcement_level = guard.level
        enforcement_reason = guard.reason
    except Exception:
        enforcement_level = "degraded"
        enforcement_reason = "Native egress helper health is unavailable."
    def _format_dirs(dirs: list[str]) -> str:
        return ", ".join(dirs[:3]) + (f" 等{len(dirs)}个目录" if len(dirs) > 3 else "")
    dir_hint = _format_dirs(required_dirs) if external_grantable and required_dirs else ""
    consequence = _DANGER_APPROVAL_CONSEQUENCES.get(decision.rule_id, "") if danger else ""
    if danger and destructive_summary:
        consequence = f"命中规则：{destructive_summary}。" + consequence
    return {
        "title": (
            f"是否授权目录 {dir_hint}？"
            if external_grantable
            else approval_title
        ),
        "subtitle": (
            f"该操作需访问未授权目录 {dir_hint}。本次允许仅对当前工具调用有效；会话授权可由分支/子Agent继承。授权目录及子目录的普通读写和 Shell 可自动放行，删除、联网等操作仍按权限策略审批；同级或上层目录仍需单独授权。"
            if external_grantable
            else (
                f"拦截原因：{destructive_summary}（{decision.reason}）"
                if danger and destructive_summary
                else decision.reason
            )
        ),
        "message": preview,
        "consequence": consequence,
        "brief": preview[:180],
        "request_digest": decision.request_digest,
        "rule_id": decision.rule_id,
        "destructive_summary": destructive_summary,
        "destructive_kinds": destructive_kinds,
        # "始终允许同类操作" is only offered when a durable rule pattern can
        # actually be generated (Claude Code alignment: no suggestion, no
        # "don't ask again" button).
        "allow_always_available": bool(rule_info) and not unsafe_persistent,
        "allow_session_available": not force_ask and not one_time_only,
        "force_approval": force_ask,
        # External write/delete/shell approvals may offer the one-time
        # "workspace-outside handling permission" instead of asking every time.
        "external_workspace_grantable": external_grantable,
        "approval_level": "danger" if danger else "warning",
        "rule_action": rule_info.get("action", ""),
        "rule_pattern": rule_info.get("pattern", ""),
        "security_grant_digest": str(metadata.get("session_grant_digest") or ""),
        "egress_intent": egress_intent,
        "destinations": list(metadata.get("destinations") or []),
        "data_sources": list(metadata.get("data_sources") or []),
        "analysis_confidence": str(metadata.get("analysis_confidence") or ""),
        "enforcement_level": enforcement_level,
        "enforcement_reason": enforcement_reason,
        "grant_scope": "once" if one_time_only else ("task" if egress_intent == "upload" else "durable"),
        "required_dirs": required_dirs,
        "required_dirs_hint": dir_hint if external_grantable else "",
    }


def _tool_command_preview(tool_name: str, tool_args: Any) -> str:
    def _j(v: Any) -> str:
        return json.dumps(v, ensure_ascii=False)

    def _fmt_pair(k: str, v: Any) -> str:
        if k in ("content", "contents", "patch") and isinstance(v, str) and len(v) > 240:
            v = f"<{len(v)} chars>"
        return f"{_j(k)}: {_j(v)}"

    def _ordered_pairs(args: Dict[str, Any]) -> List[str]:
        preferred = [
            "path", "target_directory", "file_path", "command", "args", "url",
            "start_line", "end_line", "pattern", "query", "search", "replace",
            "old_string", "new_string", "workdir", "timeout_ms", "login",
            "working_dir", "timeout", "temporary", "patch", "content", "contents",
        ]
        keys: List[str] = []
        for k in preferred:
            if k in args:
                keys.append(k)
        for k in sorted(args.keys()):
            if k not in keys:
                keys.append(k)
        return [_fmt_pair(k, args.get(k)) for k in keys]

    if tool_name == "run_shell":
        try:
            args = dict(tool_args or {})
            args["command"] = _compose_shell_command(
                str(args.get("command") or ""),
                args.get("args"),
            ).strip()
            args.pop("args", None)
            return redact_sensitive_tool_text(f"{tool_name}({', '.join(_ordered_pairs(args))})")
        except Exception:
            pass
    if isinstance(tool_args, dict):
        return redact_sensitive_tool_text(f"{tool_name}({', '.join(_ordered_pairs(tool_args))})")
    try:
        arg_text = _j(tool_args if tool_args is not None else {})
    except Exception:
        arg_text = str(tool_args)
    return redact_sensitive_tool_text(f"{tool_name}({arg_text})")


def _record_temporary_write_file(state: Dict[str, Any], tool_name: str, tool_args: Any, failed: bool, resolved_path: str = "") -> None:
    if failed or tool_name != "write_file" or not isinstance(tool_args, dict):
        return
    if not bool(tool_args.get("temporary")):
        return
    raw = (
        tool_args.get("path")
        or tool_args.get("target_directory")
        or tool_args.get("file_path")
        or ""
    )
    try:
        if resolved_path:
            p = Path(resolved_path).resolve()
        else:
            p = runtime_files.current_run(WORK_DIR, str(state.get("session_id") or "")).temporary_path(str(raw) or AGENT_DEFAULT_WRITE_FILENAME)
    except Exception as e:
        logger.warning("temporary write_file path cannot be registered: %s", e)
        return
    bucket = list(state.get("_temporary_write_files") or [])
    sp = str(p)
    if sp not in bucket:
        bucket.append(sp)
    state["_temporary_write_files"] = bucket


def _save_result_to_tempfile(
    result_str: str,
    tool_name: str,
    state: Dict[str, Any],
    preview_chars: Optional[int] = None,
    call_id: str = "",
) -> str:
    """
    工具结果超过 LLM 上下文阈值时：
    1. 完整内容写入全局 TempOutput/tool-results/<session>/<call>/result.txt
    2. 保留历史引用，不加入 scratch 清理列表
    3. 返回替换后的 result_for_llm（预览 + 路径 + 提示）
    """
    try:
        temp_path = runtime_files.save_tool_result(
            WORK_DIR, str(state.get("session_id") or ""), call_id, result_str,
        )

        # Shared tool output storage is independent of the session's work root.
        virtual_path = str(temp_path.resolve())
        if preview_chars is None:
            preview_chars = max(0, int(LLM_CONTEXT_TRUNCATE_KEEP_CHARS)) // 2
        preview_chars = max(0, int(preview_chars))
        preview = result_str[:preview_chars]
        total_chars = len(result_str)
        hint = (
            f"[系统提示：返回结果已被截断；原始长度 {total_chars} 字符，"
            f"仅保留开头 {preview_chars} 字符。完整结果已落盘保存在 {virtual_path}，"
            "请使用 read_file 分块阅读。]"
        )
        if tool_name == "read_file":
            hint = (
                f"[系统提示：read_file 返回结果已被截断；原始长度 {total_chars} 字符，"
                f"仅保留开头 {preview_chars} 字符。完整结果已落盘保存在 {virtual_path}，"
                "请缩小 start_line/end_line 或使用 read_file 分块阅读该文件。]"
            )
        return f"{hint}\n\n{preview}\n\n{hint}"
    except Exception as e:
        logger.warning("save_result_to_tempfile failed, falling back to head-only truncation: %s", e)
        return truncate_tool_result_for_llm(result_str, LLM_CONTEXT_TRUNCATE_KEEP_CHARS)


def _tool_result_details_for_views(
    result_str: str,
    tool_name: str,
    state: Dict[str, Any],
    call_id: str = "",
) -> Tuple[str, str, str]:
    """Return (log, llm, ui) views for a tool result with one shared UI/LLM cap."""
    if isinstance(result_str, list):
        from attachments.content import durable_content
        from agent_openai import normalize_content_text
        blocks = durable_content(result_str)
        projected = []
        for block in blocks:
            if block.get("type") == "text":
                _, text, _ = _tool_result_details_for_views(redact_sensitive_tool_text(block.get("text") or ""), tool_name, state, call_id)
                projected.append({**block, "text": text})
            else:
                projected.append(block)
        return truncate_head_tail(normalize_content_text(blocks), LOG_TRUNCATE_KEEP_CHARS), projected, projected
    result_for_log = truncate_head_tail(result_str, LOG_TRUNCATE_KEEP_CHARS)
    limit = max(0, int(LLM_CONTEXT_TRUNCATE_KEEP_CHARS))
    preview_chars = limit // 2
    if len(result_str) > limit:
        result_for_display = _save_result_to_tempfile(
            result_str,
            tool_name,
            state,
            preview_chars=preview_chars,
            call_id=call_id,
        )
    else:
        result_for_display = result_str
    return result_for_log, result_for_display, result_for_display


def _cleanup_temporary_write_files(state: Dict[str, Any]) -> List[str]:
    files = list(state.get("_temporary_write_files") or [])
    if not files:
        return []
    cleaned: List[str] = []
    remaining: List[str] = []
    # 根因：普通软删除改变历史结果路径并把临时垃圾留在 .trash；仅由分配者回收 scratch。
    owner = runtime_files.current_run(WORK_DIR, str(state.get("session_id") or ""))
    owner.finish()
    for p in files:
        if Path(p).exists():
            remaining.append(p)
        else:
            cleaned.append(p)
    state["_temporary_write_files"] = remaining
    return cleaned


def _tool_result_user_denied_ui(
    tool_name: str,
    tool_args: Any,
    tool_id: str,
    rejection_reason: str = "",
) -> Dict[str, Any]:
    result_str = "Error: User denied tool execution in UI (web confirmation)."
    reason = str(rejection_reason or "").strip()
    if reason:
        result_str += " User-provided rejection reason: " + reason
    result_for_log, result_for_llm, result_for_ui = _tool_result_details_for_views(
        result_str,
        tool_name,
        {},
    )
    return {
        "type": "tool",
        "tool_name": redact_sensitive_tool_text(tool_name),
        "tool_args": redact_sensitive_tool_obj(tool_args),
        "tool_id": tool_id,
        "result": result_str,
        "tool_detail_log": result_for_log,
        "tool_detail_llm": result_for_llm,
        "tool_detail_ui": result_for_ui,
        "result_for_log": result_for_log,
        "tool_failed": True,
    }


def _tool_result_sse_event(res: Dict[str, Any], react_iter: int) -> Dict[str, Any]:
    ui_result = res.get("tool_detail_ui", res.get("result", ""))
    if isinstance(ui_result, list):
        from agent_openai import normalize_content_text
        ui_result = normalize_content_text(ui_result)
    elif not isinstance(ui_result, str):
        ui_result = str(ui_result or "")
    blocks = res.get("tool_detail_ui")
    return {
        "type": "tool_call", "tool": redact_sensitive_tool_text(res["tool_name"]),
        "args": redact_sensitive_tool_obj(res["tool_args"]),
        "command_preview": _tool_command_preview(res["tool_name"], res["tool_args"]),
        "result": redact_sensitive_tool_text(ui_result),
        "attachments": [block["attachment"] for block in blocks
                        if isinstance(block, dict) and block.get("type") == "image" and block.get("attachment")]
                       if isinstance(blocks, list) else [],
        "status": redact_sensitive_tool_obj(res.get("tool_status") or {}),
        "execution_status": res.get("execution_status"), "tool_call_id": res.get("tool_id") or "",
        "tool_call_index": res.get("tool_call_index"),
        "react_iter": int(res.get("execution_react_iter", react_iter)),
        **({"stream_seq": res["execution_stream_seq"]} if "execution_stream_seq" in res else {}),
        **({"background_execution": True} if res.get("background_execution") else {}),
        **({"background_job_id": res["background_job_id"]} if res.get("background_job_id") else {}),
        "ui": redact_sensitive_tool_obj(res.get("ui") or {}),
    }


async def _emit_tool_call_sse_batch(emit, results, react_iter, state):
    ready = [result for result in results if not result.get("_sse_emitted")]
    batch = getattr(emit, "tool_batch", None)
    if len(ready) < 2 or not callable(batch):
        for result in ready:
            await _emit_tool_call_sse(emit, result, react_iter, state)
        return
    await batch([_tool_result_sse_event(result, react_iter) for result in ready])
    state["_react_ui_tool_count"] = int(state.get("_react_ui_tool_count", 0) or 0) + len(ready)
    await _emit_live_metrics(state, emit)
    await asyncio.sleep(0)


def _attach_tool_batch_emitter(emit, state, session_id, run_id, lifecycle, queue, attached, timing=None):
    async def emit_batch(events):
        from runtime_v2 import runtime_v2_primary, runtime_v2_strict
        combined = getattr(session_manager, "commit_execution_ui_events", None)
        if (not runtime_v2_primary() or not runtime_v2_strict() or not callable(combined)
                or any(event.get("type") != "tool_call" or event.get("_subagent_forward")
                       or not should_persist_ui_event(event) for event in events)):
            for event in events:
                await emit(event)
            return
        if not lifecycle.allows_stream_event("tool_call"):
            return
        rows = [dict(event) for event in events]
        run_source = _normalize_run_source(state.get("_run_source"))
        for row in rows:
            row.setdefault("run_id", run_id)
            row.setdefault("stream_seq", state.get("_active_stream_seq"))
            if run_source:
                row.setdefault("source", run_source)
            if timing is not None:
                timing.annotate(row)
        cancelled = threading.Event()
        with _runtime_session_path_scope():
            try:
                committed = await asyncio.to_thread(combined, session_id, rows, cancel_event=cancelled)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            for row in committed:
                public = {key: value for key, value in row.items() if key != "_runtime_v2_committed"}
                await publish_session_event(session_id, public)
                if attached():
                    await queue.put(public)
    emit.tool_batch = emit_batch


async def _emit_tool_call_sse(
    emit: Optional[Callable],
    res: Dict[str, Any],
    react_iter: int,
    state: Optional[Dict[str, Any]] = None,
) -> None:
    """
    将单个 tool 结果推入 SSE 队列。并行工具在各自完成时立即调用，不等到整批 gather 结束。
    调用方应在 res 上置 _sse_emitted = True 以免在后续统一处理里重复发。
    """
    if not emit or not isinstance(res, dict) or res.get("type") != "tool":
        return
    try:
        r = emit(_tool_result_sse_event(res, react_iter))
        if inspect.isawaitable(r):
            await r
        if state is not None:
            state["_react_ui_tool_count"] = int(state.get("_react_ui_tool_count", 0) or 0) + 1
            if emit:
                await _emit_live_metrics(state, emit)
        # 让事件循环把 chunk 刷到 ASGI/uvicorn，再跑后续工具
        await asyncio.sleep(0)
    except Exception:
        pass

async def _emit_live_metrics(state, emit):
    """Push live tool counts to frontend in real-time."""
    if not emit:
        return
    await _push_stream_event(
        state,
        {
            "type": "process_metrics",
            "ephemeral": True,
            "tool_calls": int(state.get("_react_ui_tool_count", 0) or 0),
            "tool_failures": int(state.get("_react_ui_tool_fail_count", 0) or 0),
        },
        emit=emit,
    )


# ==================== 节点函数 ====================
_CONTEXT_LIMIT_ERROR_MARKERS = (
    "context_length_exceeded",
    "context_window_exceeded",
    "context limit exceeded",
    "context length exceeded",
    "context window exceeded",
    "context window exceeds limit",
    "maximum context length",
    "maximum context window",
    "max context length",
    "max context window",
    "prompt is too long",
    "prompt too long",
    "input is too long",
    "input too long",
    "too many input tokens",
    "request too large for model",
)


def _api_error_search_text(exc: BaseException) -> str:
    """Collect provider error details across common OpenAI-compatible SDK shapes."""
    values: List[Any] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    for _ in range(3):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        values.extend(
            [
                current,
                getattr(current, "message", None),
                getattr(current, "body", None),
                getattr(current, "code", None),
            ]
        )
        response = getattr(current, "response", None)
        if response is not None:
            values.extend(
                [
                    safe_response_text(response) or None,
                    getattr(response, "reason_phrase", None),
                ]
            )
            response_json = getattr(response, "json", None)
            if callable(response_json):
                try:
                    values.append(response_json())
                except Exception:
                    pass
        cause = getattr(current, "__cause__", None)
        current = cause or (
            None
            if getattr(current, "__suppress_context__", False)
            else getattr(current, "__context__", None)
        )

    parts: List[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (dict, list, tuple)):
            try:
                text = json.dumps(value, ensure_ascii=False)
            except Exception:
                text = str(value)
        else:
            text = str(value)
        if text and text not in parts:
            parts.append(text)
    return " ".join(parts)


def _context_limit_error_info(exc: BaseException) -> Dict[str, Any]:
    """Return normalized context-overflow metadata for a provider exception."""
    text = _api_error_search_text(exc)
    lowered = text.lower()
    context_window = extract_context_window_from_error(text)
    matched = context_window > 0 or any(
        marker in lowered for marker in _CONTEXT_LIMIT_ERROR_MARKERS
    )
    if not matched:
        matched = bool(
            re.search(
                r"(?:requested|resulted in|has)\s+[\d,._ ]+\s+tokens?.{0,120}"
                r"(?:maximum|max(?:imum)? allowed|context limit)",
                lowered,
            )
        )
    return {
        "matched": bool(matched),
        "context_window": max(0, int(context_window or 0)),
    }


def _context_limit_recovery_window(configured: int, reported: int) -> int:
    """Use a provider-reported limit for one recovery without mutating its profile."""
    configured_window = max(1, int(configured))
    reported_window = max(0, int(reported or 0))
    if reported_window <= 0:
        return configured_window
    return min(configured_window, reported_window)


def _iter_exception_chain(exc: BaseException):
    """沿 __cause__ / __context__ 遍历异常链（外层 -> 根因），防循环。"""
    seen = set()
    current = exc
    while current is not None:
        key = id(current)
        if key in seen:
            return
        seen.add(key)
        yield current
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )


def _format_exception_chain(
    exc: BaseException,
    *,
    max_depth: int = 6,
    per_part: int = 200,
    total: int = 900,
) -> str:
    """把异常链压成单行可读文本，供错误卡 detail / 日志使用。"""
    parts = []
    for index, item in enumerate(_iter_exception_chain(exc)):
        if index >= max_depth:
            parts.append("...")
            break
        text = _redact_runtime_log_text(f"{type(item).__name__}: {item}")
        if len(text) > per_part:
            text = text[: per_part - 1] + "…"
        parts.append(text)
        candidate_failures = getattr(item, "candidate_failures", ())
        if candidate_failures:
            summaries = []
            for failure in candidate_failures:
                summary = getattr(failure, "summary", None)
                value = summary() if callable(summary) else str(failure)
                summaries.append(value)
            aggregate = _redact_runtime_log_text(
                "candidate failures: " + " | ".join(summaries)
            )
            if len(aggregate) > per_part * 3:
                aggregate = aggregate[: per_part * 3 - 1] + "…"
            parts.append(aggregate)
    joined = " <- ".join(parts) or f"{type(exc).__name__}: {exc}"
    if len(joined) > total:
        joined = joined[: total - 1] + "…"
    return joined


def _classify_api_error_leaf(exc: BaseException) -> dict:
    """将 LLM API 异常分类为结构化错误信息（错误码 + 中文描述 + 解决方案）。"""
    try:
        from openai import APIConnectionError, APITimeoutError, AuthenticationError, BadRequestError, InternalServerError, NotFoundError, PermissionDeniedError, RateLimitError, UnprocessableEntityError
    except ImportError:
        AuthenticationError = BadRequestError = InternalServerError = NotFoundError = PermissionDeniedError = RateLimitError = UnprocessableEntityError = type(None)

    msg = str(exc).lower()
    context_limit = _context_limit_error_info(exc)
    status_code = response_status_code(exc)

    if context_limit["matched"]:
        return {
            "code": "CTX",
            "title": "模型上下文窗口已满",
            "msg": "模型拒绝了超过其最大上下文窗口的请求。",
            "solution": "系统将尝试压缩当前上下文；若仍失败，请新建会话或检查模型上下文窗口配置。",
            "retry": 0,
            "context_window": int(context_limit["context_window"]),
        }

    if _is_network_connectivity_error(exc):
        return {"code": "NET", "title": "网络连接失败",
                "msg": "无法连接到 API 服务器。",
                "solution": "请检查网络连接与 DNS 解析、当前 model profile 的 API Base URL、VPN/代理设置。",
                "retry": 0}
    if isinstance(exc, AuthenticationError) or status_code == 401:
        return {"code": "401", "title": "API 认证失败",
                "msg": "API Key 无效或已过期。",
                "solution": "请检查当前 model profile 中的 API Key 是否正确。",
                "retry": 0}
    if isinstance(exc, PermissionDeniedError) or status_code == 403:
        # A 403 is not always region/risk-control: providers also use it for
        # "this key's plan does not include this model" (CommandCode returns
        # ``MODEL_NOT_IN_PLAN``). Say so, otherwise the user keeps checking
        # the key and the proxy for a billing problem.
        if any(
            marker in msg
            for marker in (
                "model_not_in_plan",
                "not in plan",
                "not included in your plan",
                "not available in your plan",
                "upgrade your plan",
                "plan does not",
                "subscription",
                "insufficient_quota",
                "quota exceeded",
                "套餐",
            )
        ):
            return {"code": "403", "title": "当前套餐不含该模型",
                    "msg": "API Key 有效，但所属套餐未开通这个模型。",
                    "solution": "请在服务商后台升级套餐或开通按量付费，或切换到套餐内的模型。",
                    "retry": 0}
        return {"code": "403", "title": "访问被拒绝",
                "msg": "当前地区不支持或 API Key 被风控。",
                "solution": "请新建 API Key，或检查服务地区限制。",
                "retry": 0}
    if isinstance(exc, NotFoundError) or status_code == 404:
        return {"code": "404", "title": "模型或接口不可用",
                "msg": "请求的模型不支持当前能力（如图像输入）。",
                "solution": "请检查模型名称是否正确，或换一个支持该能力的模型。",
                "retry": 0}
    if (
        isinstance(exc, RateLimitError)
        or status_code == 429
        or ("rate" in msg and "limit" in msg)
    ):
        return {"code": "429", "title": "请求频率超限",
                "msg": "已重试 3 次，均因速率限制失败。",
                "solution": "请稍等片刻再试，或降低请求频率；Token Plan 用户可考虑升级套餐。",
                "retry": 3}
    if isinstance(exc, (BadRequestError, UnprocessableEntityError)) or status_code in {
        400,
        422,
    }:
        return {"code": "400", "title": "请求参数错误",
                "msg": "请求体格式不符合 API 要求。",
                "solution": "请检查消息格式、必填字段、模型名称是否正确。",
                "retry": 0}
    if '421' in msg or 'content' in msg and ('moderation' in msg or 'flag' in msg or 'block' in msg):
        return {"code": "421", "title": "内容被拦截",
                "msg": "输入内容触发了安全审核。",
                "solution": "请避免敏感或违规内容，修改后重试。",
                "retry": 0}
    if (
        isinstance(exc, InternalServerError)
        or status_code in {500, 502, 503}
        or "500" in msg
        or "502" in msg
        or "503" in msg
    ):
        code = (
            str(status_code)
            if status_code in {500, 502, 503}
            else ("502" if "502" in msg else ("503" if "503" in msg else "500"))
        )
        return {"code": code, "title": f"服务器错误（{code}）",
                "msg": "已重试 3 次，服务器仍返回错误。",
                "solution": "请稍后重试；若持续出现请联系 API 服务商。",
                "retry": 3}
    if "budget" in msg and ("exhausted" in msg or "fallback" in msg):
        return {"code": "BUDGET", "title": "重试预算耗尽",
                "msg": "已多次重试仍无法获得模型响应。",
                "solution": "请检查网络、VPN/代理与模型服务状态后重试；必要时切换其他模型。",
                "retry": 1}
    return {"code": "OTHER", "title": "LLM 调用异常",
            "msg": "发生未知错误。",
            "solution": "请先检查模型配置，或到 GitHub 提交 issue 反馈。",
            "retry": 0}


def _classify_api_error(exc: BaseException) -> dict:
    """将 LLM API 异常分类为结构化错误信息（错误码 + 中文描述 + 解决方案）。

    优先沿异常链（__cause__/__context__）查找第一个可识别的真实原因：
    例如候选切换层抛出的 RuntimeError 往往以底层 403/400 异常为 cause，
    此时应展示 403"访问被拒绝"等可操作信息，而不是笼统的"发生未知错误"。
    """
    leaves: list[dict] = [
        _classify_api_error_leaf(item) for item in _iter_exception_chain(exc)
    ]
    # 优先级：NET/CTX（可操作/可恢复）> 其他具体错误码 > BUDGET > OTHER。
    # 17bea699：预算耗尽的 RuntimeError 包裹着连接错误 cause，必须让 NET
    # 胜出，才能给出"网络连接失败"并可进入重连路径，而不是"未知错误"。
    for preferred in ("NET", "CTX"):
        for leaf in leaves:
            if leaf.get("code") == preferred:
                return leaf
    for leaf in leaves:
        if leaf.get("code") not in {"OTHER", "BUDGET"}:
            return leaf
    for leaf in leaves:
        if leaf.get("code") == "BUDGET":
            return leaf
    if leaves:
        return leaves[0]
    return _classify_api_error_leaf(exc)


@local_operation("round_entry")
async def _prepare_react_iteration(state: State, emit, inject_pending_notes) -> tuple[str, bool]:
    """Preserve the durable entry barrier and expose work before pre_api starts."""
    with local_step("entry_write_fence"):
        current = _state_run_has_write_fence(state)
    if not current:
        logger.info("stopping stale ReAct run at iteration boundary: session=%s run=%s",
                    state.get("session_id"), state.get("_runtime_v2_run_id"))
        raise asyncio.CancelledError()
    with local_step("entry_file_reviews"):
        await _flush_file_tool_reviews(state, emit)
    state.pop('_change_review_batch_active', None)
    pause_reason = str(state.pop("_workflow_pause_requested", "") or "").strip()
    if pause_reason:
        await _push_stream_event(state, {"type": "status", "content": pause_reason}, emit=emit)
        return pause_reason, False
    with local_step("entry_subagent_notices"):
        inject_pending_notes(current_run_only=True)
    from execution_services.integration import consume_notices
    with local_step("entry_execution_notices"):
        changed = await consume_notices(state, _persist_state_with_model_append)
    return "", changed


async def _inject_plugin_context_step(state, history, work, outgoing, emit, *, context_window, workspace_root=None):
    from plugin_context import prepare_for_step, snapshot_ui, message_snapshot
    if workspace_root is None:
        workspace_root = await asyncio.to_thread(
            lambda: session_work_root(session_manager._load_metadata(state['session_id']) or {}))
    planned = await _await_steerable(state, prepare_for_step(
        state, session_manager, history, step=int(state.get('_current_react_iter') or 1),
        workspace_root=workspace_root,
        context_window=int(context_window)), emit, 'plugin_context')
    if not planned:
        return
    if not _state_run_has_write_fence(state) or _state_interrupt_requested(state):
        raise asyncio.CancelledError()
    message = _dict_to_message(planned)
    committed = await run_fact_commit(_runtime_v2_append_model_message, state, message)
    if _runtime_v2_is_primary() and committed is None:
        raise asyncio.CancelledError()
    history.append(message)
    work.append(message)
    outgoing.append(message)
    state['llm_history'], state['work_messages'] = history, work
    state.pop('_prompt_turn_cache', None)
    ui = snapshot_ui(message.content, message_snapshot(message))
    if committed:
        ui.update(runtime_seq=committed.seq, runtime_event_type=committed.type,
                  _runtime_v2_committed=True, _skip_persist=True)
    else:
        await run_fact_commit(_persist_session_messages, state)
    await _push_stream_event(state, ui, emit=emit)


async def _react_node_once(state: State, emit: Optional[Callable[[Dict[str, Any]], Any]] = None) -> State:
    """ReAct 循环执行，集成 todo、技能、压缩、重复检测，支持并行工具调用。"""
    # ========== 1. 初始化状态 ==========
    if "user_input" not in state:
        for msg in reversed(state["dialogue"]):
            if isinstance(msg, UserMessage):
                state["user_input"] = msg.content
                break
        else:
            state["user_input"] = ""
        logger.warning("user_input 缺失，已从对话记录中恢复")

    if not _runtime_v2_is_primary():
        _materialize_lazy_work_messages(state)
    _restore_execution_context(state)
    work_messages = list(state["work_messages"])
    llm_history = list(state["llm_history"])

    # 添加循环开始标记（仅内部使用，不在前端实时打印）
    if not (llm_history and isinstance(llm_history[-1], SystemMessage) and llm_history[-1].content == "New Agent Loop Start"):
        start_msg = SystemMessage(content="New Agent Loop Start")
        llm_history.append(start_msg)
        state["llm_history"] = llm_history
        _persist_state_with_model_append(state, start_msg)
    logger.info("react_init marker_done session=%s", state.get("session_id"))


    # ========== 2. 循环变量初始化 ==========
    state["_queue_can_continue"] = False
    state.pop("_run_error", None)
    iter_offset = int(state.get("_queued_react_iter_offset") or 0)
    iter_count = iter_offset
    previous_request_trace = None
    tool_results = []
    final_content = ""
    llm_stream_seq = int(state.get("_active_stream_seq") or 0)
    compress_attempts = 0
    context_limit_recovery_attempts = 0
    context_limit_recovery_pending = False
    context_limit_reported_window = 0
    context_limit_last_error_detail = ""
    final_result_retries = int(
        state.get("final_result_retries", state.get("empty_final_retries", 0)) or 0
    )
    final_result_retry_max = max(
        0,
        int(os.getenv("FINAL_RESULT_RETRY_MAX", os.getenv("FINAL_EMPTY_RETRY_MAX", "3"))),
    )

    # 重复检测状态
    repeat_count = state.get("repeat_count", 0)
    last_response_content = state.get("last_response_content", None)
    last_tool_calls_signature = state.get("last_tool_calls_signature", None)
    reminder_inserted = state.get("reminder_inserted", False)

    react_wall_start = time.monotonic()
    state["_react_ui_tool_count"] = 0
    state["_react_ui_tool_fail_count"] = 0
    # 步进墙钟/步间缝隙是本次 run 内的一次性计时锚点，避免跨 run 复用残留值。
    state.pop("_req_wall_start", None)
    state.pop("_last_round_end_perf", None)
    state.pop("_round_gap_ms_total", None)
    state.pop("_last_round_gap_ms", None)
    state.pop("_run_startup_ms", None)
    for timing_key in ("_last_tool_returned_perf", "_last_tool_returned_iter",
                       "_last_tool_result_committed_perf", "_last_model_worker_done_perf"):
        state.pop(timing_key, None)

    from session_control.configuration import apply_metadata
    session_meta = apply_metadata(state["session_id"], session_manager._load_metadata(state["session_id"]) or {})
    if session_meta.get("is_subagent"):
        # Legacy children may still inherit from a mutable parent. Freeze this
        # run's effective root before the parent can switch during execution.
        session_meta["work_dir"] = str(session_work_root(session_meta))
    logger.info("react_init meta_done session=%s", state.get("session_id"))
    session_meta["_active_session_id"] = str(state.get("session_id") or "")
    max_react_iter = MAX_REACT_ITER
    if isinstance(session_meta, dict) and session_meta.get("is_subagent"):
        max_react_iter = max(
            1,
            int(session_meta.get("subagent_max_iter") or SUBAGENT_MAX_REACT_ITER),
        )
    max_react_iter += iter_offset
    parent_session_id = str(
        state.get("_subagent_parent_session_id")
        or (session_meta.get("parent_session_id") if isinstance(session_meta, dict) else "")
        or ""
    ).strip()

    def _inject_pending_subagent_notes(*, current_run_only: bool = False) -> bool:
        claim_id = "%s:%s" % (
            str(state.get("_runtime_v2_run_id") or "continuation"), uuid.uuid4().hex
        )
        _note_claim_started = time.perf_counter()
        claimed = session_manager.claim_pending_subagent_notifications(
            state["session_id"],
            claim_id,
            parent_run_id=(str(state.get("_runtime_v2_run_id") or "") if current_run_only else ""),
            result_ids=None if current_run_only else state.get("_subagent_batch"),
        )
        _note_claim_ms = _timing_ms(_note_claim_started)
        if _note_claim_ms >= 50:
            logger.info(
                "subagent_note_claim_timing session=%s ms=%d claimed=%d current_run_only=%s",
                state["session_id"], _note_claim_ms, len(claimed), current_run_only,
            )
        pending_notes = [
            session_manager._pending_subagent_notification_line(item)
            for item in claimed
        ]
        pending_notes = [line for line in pending_notes if line]
        if pending_notes:
            try:
                note = SystemMessage(content="[后台子代理更新]\n" + "\n".join(pending_notes),
                                     subagent_scope=actor_scope(state["session_id"]))
                state["_subagent_summary_scope"] = note.subagent_scope
                llm_history.append(note)
                work_messages.append(note)
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                _persist_state_with_model_append(state, note)
                session_manager.resolve_pending_subagent_claim(
                    state["session_id"], claim_id, consumed=True
                )
                return True
            except Exception:
                session_manager.resolve_pending_subagent_claim(
                    state["session_id"], claim_id, consumed=False
                )
                raise
        if claimed:
            session_manager.resolve_pending_subagent_claim(
                state["session_id"], claim_id, consumed=False
            )
        return False

    def _inject_pending_background_tool_notes() -> bool:
        """Expose results of tools that outlived the run that started them."""
        session_dir = _active_session_path(state["session_id"])
        if not background_tools.pending_exists(session_dir):
            return False
        rows = background_tools.claim_notes(state["session_id"], session_dir)
        if not rows:
            return False
        try:
            note = SystemMessage(
                content="[后台工具已完成]\n" + "\n".join(background_tools.note_lines(rows))
            )
            llm_history.append(note)
            work_messages.append(note)
            state["llm_history"] = llm_history
            state["work_messages"] = work_messages
            _persist_state_with_model_append(state, note)
            return True
        except Exception:
            background_tools.restore_notes(session_dir, rows)
            raise

    def _inject_pending_notes(*, current_run_only: bool = False) -> bool:
        background_changed = _inject_pending_background_tool_notes()
        subagent_changed = _inject_pending_subagent_notes(
            current_run_only=current_run_only)
        return bool(background_changed or subagent_changed)

    _t_initial_inject = time.perf_counter()
    _inject_pending_notes()
    logger.info(
        "react_init subagent_claim_done session=%s ms=%s",
        state.get("session_id"),
        int(max(0.0, (time.perf_counter() - _t_initial_inject) * 1000)),
    )

    try:
        while iter_count < max_react_iter:
            # Retry/length-continuation branches can bypass the normal tool
            # batch tail. Complete their durable review obligation before the
            # next planning request, while its original execution scope remains.
            workflow_pause_reason, notices_changed = await _prepare_react_iteration(
                state, emit, _inject_pending_notes)
            if workflow_pause_reason:
                final_content = workflow_pause_reason
                break
            if notices_changed:
                llm_history = list(state["llm_history"])
                work_messages = list(state["work_messages"])
            pre_api_timings: Dict[str, int] = dict(state.pop("_pre_run_timings", {}) or {})
            _t_pre_api = time.perf_counter()
            _req_wall_start = time.perf_counter()
            _last_round_end_perf = state.pop("_last_round_end_perf", None)
            if _last_round_end_perf is not None:
                _round_gap_ms = int(max(0.0, (_req_wall_start - _last_round_end_perf) * 1000.0))
                state["_round_gap_ms_total"] = int(state.get("_round_gap_ms_total") or 0) + _round_gap_ms
                state["_last_round_gap_ms"] = _round_gap_ms
            else:
                state["_last_round_gap_ms"] = 0
            state["_req_wall_start"] = _req_wall_start
            _pre_api_timing_mark(pre_api_timings, "inject_subagent_notes", _t_pre_api)
            _t_pre_api = time.perf_counter()
            await _raise_if_steer_requested(state, emit, "react")
            if not _state_run_has_write_fence(state):
                raise asyncio.CancelledError()
            if _state_interrupt_requested(state):
                if _is_followup_interrupt(state["session_id"]):
                    raise asyncio.CancelledError()
                final_content = _interrupt_terminal_text(state["session_id"])
                await _push_stream_event(state, {"type": "status", "content": final_content.rstrip("。")}, emit=emit)
                break
            if parent_session_id and session_manager.is_interrupt_requested(parent_session_id):
                final_content = _interrupt_terminal_text(parent_session_id, parent=True)
                await _push_stream_event(
                    state,
                    {"type": "status", "content": final_content.rstrip("。")},
                    emit=emit,
                )
                break
            _pre_api_timing_mark(pre_api_timings, "early_interrupt_checks", _t_pre_api)
            _t_pre_api = time.perf_counter()
            await _await_context_policy_idle_for_session(state, emit)
            _pre_api_timing_mark(pre_api_timings, "context_policy_wait_prebuild", _t_pre_api)
            _t_pre_api = time.perf_counter()
            await _raise_if_steer_requested(state, emit, "react")
            _pre_api_timing_mark(pre_api_timings, "before_round_steer", _t_pre_api)
            _t_pre_api = time.perf_counter()
            iter_count += 1
            state["_current_react_iter"] = int(iter_count)

            # Split the workflow-callback window: this region measured up to 20.9 s
            # while every callback it can reach is trivial (a dict lookup plus an
            # in-memory round counter), so the time is going somewhere this mark
            # cannot see. These two sub-marks separate "callback body" from "state
            # persistence the callback triggered" so the next slow round names the
            # culprit instead of the region.
            _t_before_round = time.perf_counter()
            # Time the dispatcher lookup and callback body separately. This split
            # exposed the session-todo callback's hidden Runtime V2 snapshot read;
            # it remains useful for keeping future workflow-owned I/O visible.
            _registry = _workflow_callbacks()
            _t_cb_lookup = time.perf_counter()
            reminder = _registry.call("before_round", state)
            _pre_api_timing_mark(pre_api_timings, "before_round_callback", _t_cb_lookup)
            _pre_api_timing_mark(pre_api_timings, "before_round_lookup", _t_before_round)
            if isinstance(reminder, Mapping) and reminder.get("message") is not None:
                reminder_message = reminder["message"]
                llm_history.append(reminder_message)
                work_messages.append(reminder_message)
                _runtime_v2_append_model_message(state, reminder_message)
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                _t_reminder_persist = time.perf_counter()
                _persist_state(state)
                _pre_api_timing_mark(pre_api_timings, "before_round_reminder_persist", _t_reminder_persist)
                await _push_stream_event(
                    state,
                    {
                        "type": "status",
                        "content": str(reminder.get("status") or "Workflow reminder inserted"),
                        "ephemeral": True,
                    },
                    emit=emit,
                )
            _pre_api_timing_mark(pre_api_timings, "before_round", _t_pre_api)
            _t_pre_api = time.perf_counter()
            _t_build_start = _t_pre_api

            # ---------- 2.2 构建 LLM 输入（静态 system 多段 + key_context，优化前缀缓存与维护） ----------
            prompt_language = state.get("_prompt_language", "zh-CN")
            static_revision = (
                skills_catalog_generation(),
                prompt_template_revision(prompt_language),
                str(prompt_language),
            )
            # Process-level cache: static segments only depend on the session
            # identity, so later runs of the same session skip the cold rebuild
            # (skills scan + env assembly) that otherwise pays seconds on the
            # first round of every user turn.  A revision drift serves the
            # last-known-good segments and rebuilds off the critical path, so
            # a skill/plugin change costs one request of staleness at most.
            from session_system_context import effective_system_context, effective_system_context_mode

            _static_key = _session_static_cache_key(str(state.get("session_id") or ""), session_meta)
            static_entry = _STATIC_SEGMENTS_PROCESS_CACHE.get(_static_key)
            static_segments_cached = isinstance(static_entry, tuple)
            static_segments: tuple
            if static_segments_cached:
                cached_revision, static_segments = static_entry
                if cached_revision != static_revision:
                    state["_prompt_static_segments_drift"] = True
                    _schedule_static_segments_rebuild(
                        state, session_meta, prompt_language, static_revision, _static_key
                    )
            else:
                _t_build = time.perf_counter()
                static_segments = _build_static_segments_for_session(
                    str(state.get("session_id") or ""), session_meta, prompt_language
                )
                # Split out from the aggregate mark below so a cold process can
                # be told apart from a cold cache: this is the part a pre-warm
                # removes, the remainder is per-request work either way.
                _pre_api_timing_mark(pre_api_timings, "static_segments_build", _t_build)
                _STATIC_SEGMENTS_PROCESS_CACHE[_static_key] = (static_revision, static_segments)
            # key_context body（随压缩变化）
            _t_kc = time.perf_counter()
            kc_body = key_context_body_for_system_prompt(state.get("key_context", "") or "")
            _pre_api_timing_mark(pre_api_timings, "key_context_body", _t_kc)
            _pre_api_timing_mark(pre_api_timings, "static_segments", _t_pre_api)
            _t_pre_api = time.perf_counter()

            clean_llm, llm_history_changed = _remove_invalid_assistant_history(llm_history)
            clean_work, work_history_changed = _remove_invalid_assistant_history(work_messages)
            if llm_history_changed or work_history_changed:
                llm_history = clean_llm
                work_messages = clean_work
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                state["dialogue"] = derive_dialogue_from_assistant_history(llm_history)
                state.pop("_prompt_turn_cache", None)
                _persist_state_with_model_replace(
                    state, llm_history, "sanitize_invalid_assistant_before_api"
                )

            turn_cache = state.get("_prompt_turn_cache")
            if (
                isinstance(turn_cache, dict)
                and int(turn_cache.get("source_id") or 0) == id(llm_history)
                and 0 <= int(turn_cache.get("source_count") or 0) <= len(llm_history)
            ):
                source_count = int(turn_cache.get("source_count") or 0)
                cached_turns = list(turn_cache.get("turns") or [])
                if source_count < len(llm_history):
                    cached_turns.extend(
                        messages_for_openai_turns(llm_history[source_count:])
                    )
                raw_turn_msgs = cached_turns
            else:
                raw_turn_msgs = messages_for_openai_turns(llm_history)
            state["_prompt_turn_cache"] = {
                "source_id": id(llm_history),
                "source_count": len(llm_history),
                "turns": raw_turn_msgs,
            }
            turn_msgs = inject_missing_tool_messages(raw_turn_msgs)
            turn_msgs, outgoing_orphans = _drop_orphan_tool_messages(turn_msgs)
            if outgoing_orphans:
                logger.warning(
                    "Detected orphan tool messages in outgoing turns: session=%s indexes=%s",
                    state.get("session_id"),
                    outgoing_orphans,
                )
                work_messages, llm_history = _persist_orphan_cleanup_after_outgoing_detection(
                    state,
                    work_messages,
                    llm_history,
                )
                raw_turn_msgs = messages_for_openai_turns(llm_history)
                turn_msgs = inject_missing_tool_messages(raw_turn_msgs)
                turn_msgs, remaining_orphans = _drop_orphan_tool_messages(turn_msgs)
                if remaining_orphans:
                    logger.error(
                        "Outgoing tool-chain sanitizer left orphan rows: session=%s indexes=%s",
                        state.get("session_id"),
                        remaining_orphans,
                    )

            system_contents = list(static_segments)
            from execution_services.integration import prompt_guidance
            execution_guidance = prompt_guidance()
            if execution_guidance:
                system_contents.append(execution_guidance)
            desktop_im_guidance = _desktop_turn_im_source_guidance(state, session_meta)
            if desktop_im_guidance:
                system_contents.append(desktop_im_guidance)
            if kc_body:
                system_contents.append(kc_body)
            llm_messages: List[Any] = _request_system_messages(state, system_contents)
            llm_messages.extend(turn_msgs)
            _pre_api_timing_mark(pre_api_timings, "turn_cache", _t_pre_api)
            _t_pre_api = time.perf_counter()
            pre_api_timings["build_messages"] = int(max(0.0, (_t_pre_api - _t_build_start) * 1000.0))

            async def _live_tool_definition_awaiter(awaitable, stage: str):
                return await _await_steerable(state, awaitable, emit, stage)

            def _record_tool_definition_timing(stage: str, started: float) -> None:
                _pre_api_timing_mark(pre_api_timings, stage, started)

            # Split the revision computation from the branch that follows it: this
            # window measured 64-299 ms on long sessions while the revision itself
            # measures ~0.1 ms in isolation, so the time is event-loop delay rather
            # than work. Separating the two says which, instead of leaving one
            # number that reads like a slow cache hit.
            _t_registry_total = _t_pre_api
            _registry_accounted_before = _pre_api_timing_total(pre_api_timings)
            _t_tool_revision = time.perf_counter()
            tool_revision = await _combined_tool_registry_revision(session_meta, state["session_id"])
            _pre_api_timing_mark(pre_api_timings, "tool_registry_revision", _t_tool_revision)
            tool_cache = state.get("_combined_tool_registry_cache")
            if isinstance(tool_cache, dict) and tool_cache.get("revision") == tool_revision:
                tool_registry = tool_cache["registry"]
                combined_tools = tool_cache["definitions"]
                _record_tool_definition_timing("tool_registry_cache_hit", _t_pre_api)
            elif (
                isinstance(tool_cache, dict)
                and tool_cache.get("definitions")
                # A deferred catalog must never serve stale authorization,
                # disabled-tool state or disclosure configuration.
                and tool_search.load_config().enabled == "off"
                and getattr(tool_cache.get("registry"), "disclosure", None) is None
                and _schedule_tool_registry_revalidate(state, session_meta, tool_revision)
            ):
                # Revision drifted mid-run (MCP server re-registered tools, a
                # plugin/host tool toggle, ...).  Serve the last-known-good
                # catalog for this request and rebuild in the background so the
                # MCP/plugin definition round-trip never blocks the next ReAct
                # step.  Drop the prompt runtime config so the rebuilt catalog
                # is picked up on the following request.
                tool_registry = tool_cache["registry"]
                combined_tools = tool_cache["definitions"]
                state.pop("_last_prompt_runtime_config", None)
                _record_tool_definition_timing("tool_registry_stale_hit", _t_pre_api)
                logger.info(
                    "tool registry revision drift: session=%s cached=%s current=%s",
                    state.get("session_id"),
                    _short_registry_revision(tool_cache.get("revision")),
                    _short_registry_revision(tool_revision),
                )
            else:
                tool_registry = await build_combined_tool_registry_for_session(
                    state["session_id"],
                    session_meta=session_meta,
                    awaiter=_live_tool_definition_awaiter,
                    timing_callback=_record_tool_definition_timing,
                    # Published MCP definitions never wait for discovery. Healthy
                    # servers can appear while another server is still starting.
                    include_mcp=True,
                )
                combined_tools = tool_registry.definitions()
                state["_combined_tool_registry_cache"] = {
                    "revision": tool_revision,
                    "registry": tool_registry,
                    "definitions": combined_tools,
                }
            _t_runtime_snapshot = time.perf_counter()
            runtime_config_revision = (static_revision, tool_revision, _static_key)
            last_prompt_runtime_config = state.get("_last_prompt_runtime_config")
            if (
                not isinstance(last_prompt_runtime_config, dict)
                or last_prompt_runtime_config.get("_cache_revision")
                != runtime_config_revision
            ):
                last_prompt_runtime_config = {
                    "version": 1,
                    "system_segments": list(static_segments),
                    "system_context": effective_system_context(session_meta),
                    "system_context_mode": effective_system_context_mode(session_meta),
                    "tools": combined_tools,
                    "authorized_tools": [
                        descriptor.openai_definition() for descriptor in tool_registry.descriptors()
                        if descriptor.owner != "core.tool_search"
                    ],
                    "tool_sources": {
                        descriptor.name: descriptor.execution_name
                        for descriptor in tool_registry.descriptors()
                        if descriptor.source_name
                    },
                    "_cache_revision": runtime_config_revision,
                }
                state["_last_prompt_runtime_config"] = last_prompt_runtime_config
            last_prompt_runtime_config["model_runtime"] = (
                executor_runtime_snapshot_for_session(state["session_id"])
            )
            _pre_api_timing_mark(pre_api_timings, "tool_runtime_snapshot", _t_runtime_snapshot)
            # Definition callbacks do not cover host loading, definition copies
            # or the fork runtime snapshot. Preserve those previously invisible
            # milliseconds without counting the nested callback spans twice.
            pre_api_timings["tool_registry_total"] = _timing_ms(_t_registry_total)
            pre_api_timings["tool_registry_unattributed"] = max(
                0, pre_api_timings["tool_registry_total"]
                - (_pre_api_timing_total(pre_api_timings) - _registry_accounted_before),
            )
            _t_pre_api = time.perf_counter()

            _t_plugin_context = time.perf_counter()
            await _inject_plugin_context_step(
                state, llm_history, work_messages, llm_messages, emit,
                workspace_root=session_work_root(session_meta),
                context_window=(last_prompt_runtime_config.get('model_runtime') or {}).get('context_window') or CONTEXT_WINDOW)
            _pre_api_timing_mark(pre_api_timings, 'plugin_context', _t_plugin_context)
            _t_pre_api = time.perf_counter()

            # 调试：仅记录多轮消息数量与首段截断（避免整段 XML 日志）
            logger.debug(
                "LLM 多轮 messages: count=%s, last_roles=%s",
                len(llm_messages),
                [type(m).__name__ for m in llm_messages[-5:]],
            )

            # ---------- 2.1 上下文压缩：单轨 + key_context
            # In calculated mode keep the trigger on the same pure local
            # tokenizer path as agent_memory's compression decision.  Hybrid
            # mode intentionally retains the provider-usage baseline.
            if state.get("_context_token_mode") == "calculated":
                full_input_est = estimate_calculated_input_tokens_for_messages(
                    llm_messages,
                    tools=combined_tools,
                )
                token_estimate_source = "local_calculated"
            else:
                full_input_est, token_estimate_source = estimate_full_input_tokens_for_messages(
                    state["session_id"],
                    llm_messages,
                    tools=combined_tools,
                    return_source=True,
                )
            _pre_api_timing_mark(pre_api_timings, "token_estimate", _t_pre_api)
            # Record how the count was satisfied. A round that took a full
            # tokenizer pass shows up here as full>0 with exact/prefix at 0, which
            # is the difference between "cache works" and "cache never hits" --
            # otherwise indistinguishable from the timing alone.
            try:
                from agent_tokenizer import message_token_path_stats

                _msg_token_paths = message_token_path_stats()
            except Exception:
                _msg_token_paths = {}
            _t_pre_api = time.perf_counter()
            from session_control.configuration import _authority_check
            _control_authority = _authority_check.get()
            if _control_authority:
                _control_authority()
            # Resolve at every LLM boundary.  The resolver's hot cache keeps
            # the unchanged path cheap, while a profile update invalidates the
            # session entry so the very next ReAct request uses the new model,
            # limits and client.
            _t_resolve_model = time.perf_counter()
            _resolve_thread_cpu_started = time.thread_time()
            _t_model_config_segment = time.perf_counter()
            iter_client, iter_model, iter_max_output_tokens, iter_context_window = (
                resolve_executor_config_for_session(state["session_id"])
            )
            (
                iter_client,
                iter_model,
                iter_max_output_tokens,
                iter_context_window,
                _concurrency_lease,
                _concurrency_notice,
            ) = apply_model_concurrency_for_session_run(
                state["session_id"],
                iter_client,
                iter_model,
                iter_max_output_tokens,
                iter_context_window,
                lease=state.get("_model_concurrency_lease"),
            )
            if _concurrency_lease is not None:
                state["_model_concurrency_lease"] = _concurrency_lease
            if _concurrency_notice is not None and emit:
                await _push_stream_event(state, _concurrency_notice, emit=emit)
            _pre_api_timing_mark(pre_api_timings, "model_config_client", _t_model_config_segment)
            _t_model_config_segment = time.perf_counter()
            try:
                iter_client._myagent_prompt_language = session_manager.get_session_prompt_language(state["session_id"])
            except (AttributeError, TypeError):
                pass
            _pre_api_timing_mark(pre_api_timings, "model_config_language", _t_model_config_segment)
            _t_model_config_segment = time.perf_counter()
            transport_request_context = _llm_request_context(state["session_id"])
            _pre_api_timing_mark(pre_api_timings, "model_config_request_context", _t_model_config_segment)
            _t_model_config_segment = time.perf_counter()
            compacted_input_est = _responses_compacted_input_estimate(
                iter_client,
                iter_model,
                transport_request_context,
                int(full_input_est),
            )
            _pre_api_timing_mark(pre_api_timings, "model_config_compaction", _t_model_config_segment)
            effective_input_est = (
                int(compacted_input_est)
                if compacted_input_est is not None
                else int(full_input_est)
            )
            effective_token_source = (
                "responses_compaction"
                if compacted_input_est is not None
                else token_estimate_source
            )
            _pre_api_timing_mark(pre_api_timings, "resolve_model_config", _t_resolve_model)
            pre_api_timings["model_config_thread_cpu"] = int(
                max(0.0, (time.thread_time() - _resolve_thread_cpu_started) * 1000.0)
            )
            if pre_api_timings["resolve_model_config"] >= 50:
                logger.info(
                    "resolve_model_config_detail session=%s total_ms=%d client_ms=%d language_ms=%d request_context_ms=%d compaction_ms=%d thread_cpu_ms=%d",
                    state["session_id"], pre_api_timings["resolve_model_config"],
                    pre_api_timings["model_config_client"], pre_api_timings["model_config_language"],
                    pre_api_timings["model_config_request_context"], pre_api_timings["model_config_compaction"],
                    pre_api_timings["model_config_thread_cpu"],
                )
            _t_post_config_setup = time.perf_counter()
            forced_context_limit_compress = bool(context_limit_recovery_pending)
            active_context_window = (
                _context_limit_recovery_window(
                    iter_context_window,
                    context_limit_reported_window,
                )
                if forced_context_limit_compress
                else int(iter_context_window)
            )
            if emit:
                _t_context_tokens_emit = time.perf_counter()
                await _push_stream_event(
                    state,
                    {
                        "type": "context_tokens",
                        "estimated": int(effective_input_est),
                        "threshold": int(active_context_window),
                        "model": iter_model,
                        "token_mode": state.get("_context_token_mode", "hybrid"),
                        "source": effective_token_source,
                        "reason": (
                            "api_context_limit_recovery"
                            if forced_context_limit_compress
                            else "pre_request"
                        ),
                        # Same three lanes the UI draws in the context panel. The
                        # system lane is the leading system run of the request that
                        # is about to be sent, so the panel and this total describe
                        # one package.
                        "breakdown": build_context_breakdown(
                            _leading_system_messages(llm_messages),
                            int(effective_input_est),
                            combined_tools,
                        ),
                        "ephemeral": True,
                    },
                    emit=emit,
                )
                _pre_api_timing_mark(pre_api_timings, "context_tokens_emit", _t_context_tokens_emit)
            _t_context_policy_decision = time.perf_counter()
            compaction_ran = False
            # 上一步已成功压缩时本步不再压：key 追加后 system 变长，若再压会反复套娃并刷爆状态行
            _skip_compress = state.pop("_compress_skip_next", False)
            # 仅按 token 策略自动压缩；是否主动压由模型调用 context_manage(compact) 决定
            if forced_context_limit_compress or not _skip_compress:
                kcur = state.get("key_context", "") or ""
                sid = state["session_id"]
                if forced_context_limit_compress or effective_input_est > active_context_window:
                    compaction_ran = True
                    _t_pre_api = time.perf_counter()
                    if emit:
                        await _push_stream_event(
                            state,
                            {
                                "type": "status",
                                "content": (
                                    "【模型报告上下文已满，开始压缩】正在整理上下文后重试原请求…"
                                    if forced_context_limit_compress
                                    else "【上下文窗口已满，开始压缩】正在整理上下文…"
                                ),
                            },
                            emit=emit,
                        )
                        # 让出事件循环，避免同步压缩阻塞时「开始」提示迟迟刷不到界面
                        await asyncio.sleep(0)
                    _hint_q: queue.Queue = queue.Queue()

                    def _compress_hint_emit(item: Any) -> None:
                        _hint_q.put(_progress_hint_to_stream_event(item))

                    # 压缩内为同步 LLM 调用，放线程执行以免阻塞 SSE；hint_sink 实时灌入队列由上层 drain
                    pre_compact_hook = await _dispatch_state_hook(
                        "PreCompact",
                        state,
                        {
                            "matcher_value": "automatic",
                            "mode": (
                                "api_context_limit"
                                if forced_context_limit_compress
                                else "automatic"
                            ),
                            "estimated_tokens": int(effective_input_est),
                            "context_window": int(active_context_window),
                        },
                        emit,
                    )
                    if (
                        pre_compact_hook.blocked
                        or pre_compact_hook.should_pause
                        or pre_compact_hook.requires_approval
                    ):
                        raise RuntimeError(
                            _hook_decision_reason(
                                pre_compact_hook,
                                "PreCompact Hook stopped automatic compaction.",
                            )
                        )
                    official_compacted = False
                    official_checkpoint = None
                    if _runtime_v2_is_primary():
                        try:
                            official_checkpoint = await _await_thread_with_sse_keepalive(
                                lambda: compact_responses_history(
                                    iter_client,
                                    iter_model,
                                    strip_reasoning_for_api_request(llm_messages),
                                    request_context=transport_request_context,
                                    source_estimated_tokens=int(full_input_est),
                                ),
                                state,
                                emit,
                                interval_sec=6.0,
                                defer_steer=True,
                            )
                        except (_SteerRestartRequested, asyncio.CancelledError):
                            raise
                        except Exception as compact_exc:
                            logger.info(
                                "native Responses compact unavailable; using local fallback: %s",
                                compact_exc,
                            )
                    if official_checkpoint is not None:
                        _runtime_v2_commit_responses_compaction(
                            state,
                            official_checkpoint,
                            reason=(
                                "api_context_limit_recovery"
                                if forced_context_limit_compress
                                else "automatic"
                            ),
                        )
                        _refresh_subagent_directory(state, llm_history, native_request=llm_messages)
                        transport_request_context = _llm_request_context(state["session_id"])
                        refreshed_estimate = _responses_compacted_input_estimate(
                            iter_client,
                            iter_model,
                            transport_request_context,
                            int(full_input_est),
                        )
                        if refreshed_estimate is None:
                            raise RuntimeError("committed Responses compaction is not usable")
                        effective_input_est = int(refreshed_estimate)
                        effective_token_source = "responses_compaction"
                        nl, nk, chg = llm_history, kcur, False
                        used_llm_summary = False
                        new_recap = None
                        official_compacted = True
                        if forced_context_limit_compress:
                            context_limit_recovery_pending = False
                        if emit:
                            await _push_stream_event(
                                state,
                                {
                                    "type": "status",
                                    "content": "【Responses 压缩已完成】已安装官方 opaque compaction checkpoint",
                                },
                                emit=emit,
                            )
                    else:
                        nl, nk, chg, _, used_llm_summary, new_recap = await _await_thread_with_sse_keepalive(
                            lambda: _run_context_policy_serialized(
                                llm_history,
                                kcur,
                                sid,
                                # `full_input_est` is calculated from the exact request package
                                # assembled above.  The policy's history-only preview can be
                                # smaller (notably when provider-usage cache is available), so do
                                # not let it turn an already-confirmed overflow into a no-op and
                                # immediately fall through to the emergency half-window truncate.
                                force_user_compact=True,
                                hint_sink=_compress_hint_emit,
                                context_window=int(active_context_window),
                                prompt_language=state.get("_prompt_language", "zh-CN"),
                                tools=combined_tools,
                                should_stop=lambda: (
                                    not _state_run_has_write_fence(state)
                                    or _state_interrupt_requested(state)
                                ),
                            ),
                            state,
                            emit,
                            interval_sec=6.0,
                            thread_hint_queue=_hint_q,
                            defer_steer=True,
                        )
                    post_compact_hook = await _dispatch_state_hook(
                        "PostCompact",
                        state,
                        {
                            "matcher_value": "automatic",
                            "mode": (
                                "openai"
                                if official_compacted
                                else (
                                    "api_context_limit"
                                    if forced_context_limit_compress
                                    else "automatic"
                                )
                            ),
                            "changed": bool(chg or official_compacted),
                            "used_llm_summary": bool(used_llm_summary),
                        },
                        emit,
                    )
                    if (
                        post_compact_hook.blocked
                        or post_compact_hook.should_pause
                        or post_compact_hook.requires_approval
                    ):
                        raise RuntimeError(
                            _hook_decision_reason(
                                post_compact_hook,
                                "PostCompact Hook stopped the run.",
                            )
                    )
                    _pre_api_timing_mark(pre_api_timings, "context_policy_run", _t_pre_api)
                    if forced_context_limit_compress and not official_compacted:
                        context_limit_recovery_pending = False
                        before_recovery_tokens = estimate_full_input_tokens_for_llm_history(
                            state["session_id"],
                            llm_history,
                            kcur,
                            state.get("_prompt_language", "zh-CN"),
                            tools=combined_tools,
                        )
                        after_recovery_tokens = estimate_full_input_tokens_for_llm_history(
                            state["session_id"],
                            nl,
                            nk,
                            state.get("_prompt_language", "zh-CN"),
                            tools=combined_tools,
                        )
                        if after_recovery_tokens >= before_recovery_tokens:
                            emergency_history, emergency_changed, _ = compress_tail_fallback(
                                nl,
                                reason="emergency",
                                max_tokens=max(1, int(active_context_window) // 2),
                            )
                            emergency_tokens = estimate_full_input_tokens_for_llm_history(
                                state["session_id"],
                                emergency_history,
                                nk,
                                state.get("_prompt_language", "zh-CN"),
                                tools=combined_tools,
                            )
                            if emergency_changed and emergency_tokens < before_recovery_tokens:
                                nl = emergency_history
                                chg = True
                                after_recovery_tokens = emergency_tokens
                            else:
                                logger.error(
                                    "API 上下文超限恢复无法继续缩小历史：before=%s after=%s window=%s",
                                    before_recovery_tokens,
                                    after_recovery_tokens,
                                    active_context_window,
                                )
                                _cls = {
                                    "code": "CTX",
                                    "title": "模型上下文窗口已满",
                                    "msg": "压缩流程无法继续缩小当前请求。",
                                    "solution": "请新建会话，或检查当前模型配置的上下文窗口是否正确。",
                                }
                                if emit:
                                    _err_data = {
                                        "c": _cls["code"],
                                        "t": _cls["title"],
                                        "m": _cls["msg"],
                                        "s": _cls["solution"],
                                        "d": context_limit_last_error_detail,
                                    }
                                    await _push_stream_event(
                                        state,
                                        {
                                            "type": "error",
                                            "content": "__ERR_CARD__"
                                            + json.dumps(_err_data, ensure_ascii=False),
                                        },
                                        emit=emit,
                                    )
                                final_content = (
                                    f"LLM 调用失败 [{_cls['code']}] {_cls['title']}："
                                    f"{_cls['msg']}\n{_cls['solution']}"
                                )
                                state["_run_error"] = context_limit_last_error_detail or final_content
                                break
                else:
                    nl, nk, chg, used_llm_summary, new_recap = llm_history, kcur, False, False, None
            else:
                nl, nk, chg = llm_history, (state.get("key_context", "") or ""), False
            if chg:
                _refresh_subagent_directory(state, nl)
                state["llm_history"] = nl
                state["dialogue"] = derive_dialogue_from_assistant_history(nl)
                state["key_context"] = nk
                _workflow_callbacks().call("context_changed", state)
                llm_history = nl
                work_messages = state.get("work_messages", [])
                _fb_kind_wm = _compress_history_fallback_kind(nl)
                if _fb_kind_wm == "truncated":
                    _wm_compact_note = (
                        "[系统通知：上下文已截尾（Conversation truncated）；更早内容请查本会话目录。]"
                    )
                    _st_base = (
                        "【自动·长度策略】上下文已截尾（Conversation truncated），"
                        "保留约半窗 token 尾部；更早内容请查本会话目录。"
                    )
                elif used_llm_summary:
                    _wm_compact_note = "[系统通知：上下文已按策略完成裁剪与摘要]"
                    _st_base = "【上下文压缩已完成】已完成上下文裁剪与摘要以控制长度"
                else:
                    _wm_compact_note = "[系统通知：上下文已按策略完成裁剪]"
                    _st_base = "【自动·长度策略】已完成上下文裁剪以控制长度"
                work_messages.append(SystemMessage(content=_wm_compact_note))
                state["work_messages"] = work_messages
                _persist_state_with_model_replace(
                    state,
                    nl,
                    (
                        "api_context_limit_recovery"
                        if forced_context_limit_compress
                        else "auto_context_policy"
                    ),
                )
                state["_compress_skip_next"] = True
                _st = auto_length_strategy_status_line(
                    _st_base,
                    session_id=state["session_id"],
                    llm_history=nl,
                    key_context=nk,
                )
                if state.get("_context_token_mode") == "calculated":
                    post_compress_est = estimate_full_input_tokens_for_llm_history(
                        state["session_id"],
                        nl,
                        nk or "",
                        state.get("_prompt_language", "zh-CN"),
                        tools=combined_tools,
                    )
                    post_compress_token_source = "local_calculated"
                else:
                    post_compress_est, post_compress_token_source = estimate_hybrid_input_tokens_for_llm_history(
                        state["session_id"],
                        nl,
                        nk or "",
                        state.get("_prompt_language", "zh-CN"),
                        tools=combined_tools,
                    )
                post_compress_tokens = {
                    "estimated": int(post_compress_est),
                    "threshold": int(iter_context_window),
                    "model": iter_model,
                    "token_mode": state.get("_context_token_mode", "hybrid"),
                    "token_source": post_compress_token_source,
                    "source": post_compress_token_source,
                    "reason": "post_compress_checkpoint",
                    # Compaction rewrote both the key_context system segment and the
                    # turns, so the panel's lanes are repriced against the checkpoint
                    # total instead of keeping the pre-compaction composition.
                    "breakdown": compute_context_breakdown_for_llm_history(
                        state["session_id"],
                        nk or "",
                        state.get("_prompt_language", "zh-CN"),
                        combined_tools,
                        post_compress_est,
                    ),
                }
                _runtime_v2_checkpoint_context_tokens(state, post_compress_tokens)
                await _push_stream_event(
                    state,
                    {
                        "type": "context_tokens",
                        **post_compress_tokens,
                        "ephemeral": True,
                    },
                    emit=emit,
                )
                await _push_stream_event(
                    state,
                    {"type": "status", "content": _st},
                    emit=emit,
                )
                compress_attempts = 0
                if forced_context_limit_compress:
                    iter_count = max(0, iter_count - 1)
                    state["_current_react_iter"] = int(iter_count)
                if _steer_requested(state):
                    consumed_after_compact = await _consume_steer_messages(
                        state, emit=emit, modes={"interrupt"}
                    )
                    _reset_steer_control(state)
                    if consumed_after_compact:
                        llm_history = list(state["llm_history"])
                        work_messages = list(state["work_messages"])
                        final_result_retries = 0
                        state["final_result_retries"] = 0
                        state["empty_final_retries"] = 0
                        repeat_count = 0
                        state["repeat_count"] = 0
                        last_response_content = None
                        state["last_response_content"] = None
                        last_tool_calls_signature = None
                        state["last_tool_calls_signature"] = None
                        reminder_inserted = False
                        state["reminder_inserted"] = False
                        max_react_iter = max(max_react_iter, iter_count + 1)
                continue
            if effective_input_est > active_context_window:
                compress_attempts += 1
                if compress_attempts > CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES:
                    logger.warning(
                        "自动应急截断已重试 %s 次仍可能超过整包阈值；将直接请求主模型。可新建会话或调低环境变量 CONTEXT_WINDOW（当前 %s）",
                        CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES,
                        active_context_window,
                    )
                else:
                    old_tok = estimate_full_input_tokens_for_llm_history(
                        state["session_id"],
                        llm_history,
                        state.get("key_context", "") or "",
                        state.get("_prompt_language", "zh-CN"),
                        tools=combined_tools,
                    )
                    new_llm_history, did_shrink, _ = compress_tail_fallback(
                        llm_history, reason="emergency"
                    )
                    if did_shrink and estimate_full_input_tokens_for_llm_history(
                        state["session_id"],
                        new_llm_history,
                        state.get("key_context", "") or "",
                        state.get("_prompt_language", "zh-CN"),
                        tools=combined_tools,
                    ) < old_tok:
                        llm_history = new_llm_history
                        _refresh_subagent_directory(state, llm_history)
                        state["llm_history"] = llm_history
                        _persist_state_with_model_replace(state, new_llm_history, "emergency_truncate")
                        logger.info(
                            "已按 CONTEXT_COMPRESS_FAILURE_MAX_TOKENS（与压缩失败兜底同款）裁剪对话尾部并继续本步"
                        )
                        compress_attempts = 0
                        if _steer_requested(state):
                            consumed_after_compact = await _consume_steer_messages(
                                state, emit=emit, modes={"interrupt"}
                            )
                            _reset_steer_control(state)
                            if consumed_after_compact:
                                llm_history = list(state["llm_history"])
                                work_messages = list(state["work_messages"])
                                final_result_retries = 0
                                state["final_result_retries"] = 0
                                state["empty_final_retries"] = 0
                                repeat_count = 0
                                state["repeat_count"] = 0
                                last_response_content = None
                                state["last_response_content"] = None
                                last_tool_calls_signature = None
                                state["last_tool_calls_signature"] = None
                                reminder_inserted = False
                                state["reminder_inserted"] = False
                                max_react_iter = max(max_react_iter, iter_count + 1)
                        continue
            else:
                compress_attempts = 0

            if compaction_ran and _steer_requested(state):
                consumed_after_compact = await _consume_steer_messages(
                    state, emit=emit, modes={"interrupt"}
                )
                _reset_steer_control(state)
                if consumed_after_compact:
                    llm_history = list(state["llm_history"])
                    work_messages = list(state["work_messages"])
                    final_result_retries = 0
                    state["final_result_retries"] = 0
                    state["empty_final_retries"] = 0
                    repeat_count = 0
                    state["repeat_count"] = 0
                    last_response_content = None
                    state["last_response_content"] = None
                    last_tool_calls_signature = None
                    state["last_tool_calls_signature"] = None
                    reminder_inserted = False
                    state["reminder_inserted"] = False
                    state["_identity_denial_streak"] = 0
                    state.pop("_identity_denial_tripped", None)
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    continue

            executable_tool_names = tool_registry.names(executable_only=True)
            _pre_api_timing_mark(pre_api_timings, "context_policy_decision", _t_context_policy_decision)
            # Side-effecting calls in one assistant turn are serialized.  The
            # workspace state captured after one call is therefore also the
            # state immediately before the next call.  Reuse it so a queued
            # run_shell can switch from "generating" to "executing" without
            # first rescanning the entire workspace.
            workspace_audit_tail_by_root: Dict[str, dict] = {}
            # Declared paths still commit per tool. Only the plugin-owned full
            # workspace sweep is coalesced until this iteration's batch boundary.
            state['_change_review_batch_active'] = True

            async def _execute_one_core(tool_call, state, emit):
                call_stream_seq = tool_call.get("_execution_stream_seq", llm_stream_seq)
                tool_name = tool_call["name"]
                tool_args = tool_call["args"]
                tool_id = tool_call["id"]
                tool_call_index = tool_call.get("index")
                tool_descriptor = tool_registry.resolve(tool_name)
                background_marker = tool_call.get("_background_marker") or {}

                def _steer_may_interrupt() -> bool:
                    """A steer hands an eligible call over instead of killing it."""
                    return not bool(background_marker)

                execution_name = tool_descriptor.execution_name if tool_descriptor else tool_name
                from session_control.integration import consume_tool_budget
                try:
                    consume_tool_budget(state)
                except ValueError as exc:
                    return _blocked_tool_result(tool_name, tool_args, tool_id, str(exc))
                if tool_descriptor is not None:
                    from session_control.configuration import constrain_call
                    try:
                        tool_args = constrain_call(state["session_id"], tool_descriptor, tool_args,
                                                   session_work_root(session_meta), inject=False)
                        tool_call["args"] = tool_args
                    except ValueError as exc:
                        return _blocked_tool_result(tool_name, tool_args, tool_id, str(exc))
                from tool_execution_policy import is_read_only_tool_invocation
                if (_runtime_v2_is_primary() and tool_descriptor is not None
                        and not is_read_only_tool_invocation(tool_name, tool_args, tool_descriptor.effect)):
                    from runtime_v2.execution_journal import ExecutionJournal
                    uncertain = ExecutionJournal(session_manager.sessions_dir,
                        getattr(session_manager, "_resolve_session_path", None)).uncertain_execution(
                            state["session_id"], tool_name, tool_args)
                    if uncertain:
                        logger.warning("unclosed_tool_call session=%s execution_id=%s tool=%s",
                                       state["session_id"], uncertain, tool_name)
                        return _blocked_tool_result(tool_name, tool_args, tool_id,
                            "同一操作曾开始执行，但停止状态尚未确认。请先查询外部执行状态，禁止直接重复执行。")
                if state.get("_tool_batch_first_started_at") is None:
                    state["_tool_batch_first_started_at"] = time.perf_counter()
                state["_runtime_stage"] = "running_tool:%s" % tool_name
                await _raise_if_steer_requested(state, emit, "tool")

                # 工具根 == 安全策略根 == 审计根：统一走 session_work_root()
                security_workspace = session_work_root(session_meta)
                sec_request, sec_decision, sec_context = authorize_tool(
                    session_id=state["session_id"],
                    tool_name=execution_name,
                    arguments=tool_args if isinstance(tool_args, dict) else {},
                    workspace=security_workspace,
                )
                hook_approval_spec = tool_call.get("_hook_approval_spec")
                if sec_context.mode == PermissionMode.FULL_ACCESS:
                    hook_approval_spec = None
                if sec_decision.outcome == DecisionOutcome.DENY:
                    id_denial = dict(sec_decision.constraints.get("identity_denial") or {}) or None
                    if id_denial:
                        streak = int(state.get("_identity_denial_streak") or 0) + 1
                        state["_identity_denial_streak"] = streak
                        try:
                            max_streak = int(os.getenv("MYAGENT_IDENTITY_DENIAL_LIMIT", "3") or 3)
                        except ValueError:
                            max_streak = 3
                        if max_streak > 0 and streak >= max_streak:
                            denied_level = str(id_denial.get("denied_by") or "")
                            state["_identity_denial_tripped"] = (
                                f"本轮连续 {streak} 次工具调用均超出当前身份（{denied_level}）权限，已停止继续重试；"
                                "如需执行受限操作，请让机主授权或改用本机入口。"
                            )
                    return _blocked_tool_result(
                        tool_name, tool_args, tool_id, sec_decision.reason,
                        identity_denial=id_denial, session_id=state["session_id"],
                        run_id=str(state.get("_runtime_v2_run_id") or ""),
                    )
                state["_identity_denial_streak"] = 0
                # Reconstruct/freeze the conversation only for an actual
                # approval. Allowed tools have no consumer for this disk read.
                tool_review_context = (
                    _build_tool_review_context(state, tool_args)
                    if sec_decision.outcome == DecisionOutcome.ASK or hook_approval_spec
                    else None
                )

                # Announce the tool row before any approval dialog. The approval
                # card anchors to this row, so it never renders at the bottom of
                # the stream and jumps back into the tool row later. ask_user
                # context_manage keeps its dedicated flow. ask_user also needs
                # a normal pending row: its durable interaction card is
                # attached to that row, and the row remains the visual anchor
                # while the model waits for an answer.
                if emit and (tool_descriptor is None or tool_descriptor.emit_pending):
                    await _emit_tool_pending_sse(
                        emit,
                        tool_name,
                        tool_args,
                        tool_id,
                        iter_count,
                        tool_call_index,
                    )

                if sec_decision.outcome == DecisionOutcome.ASK or hook_approval_spec:
                    spec = (
                        hook_approval_spec
                        or _security_approval_spec(
                            tool_name, tool_args, sec_decision, sec_request,
                            security_workspace,
                        )
                    )
                    approved = False
                    rejection_reason = ""
                    use_auto_review = (
                        sec_context.mode == PermissionMode.APPROVE_FOR_ME
                        and not hook_approval_spec
                        and not always_ask_for(sec_decision)
                    )
                    normal_pending = not use_auto_review
                    if use_auto_review:
                        await _push_stream_event(
                            state,
                            {
                                "type": "auto_review_status",
                                "status": "in_progress",
                                "tool_call_id": str(tool_id or ""),
                                "session_id": state["session_id"],
                                "content": (
                                    "自动审查中：审查 Agent 正在核对你的任务意图与请求风险。"
                                ),
                            },
                            emit=emit,
                        )
                        review = await review_request(
                            sec_request,
                            user_intent=str(state.get("_submitted_user_input") or ""),
                            session_id=str(state.get("session_id") or ""),
                            review_context=tool_review_context,
                        )
                        approved = review.approved
                        if not approved and review.available:
                            rejection_reason = str(review.reason or "").strip()
                        await _push_stream_event(
                            state,
                            {
                                "type": "auto_review_status",
                                "status": (
                                    "approved"
                                    if approved
                                    else (
                                        "unavailable"
                                        if not review.available
                                        else "denied"
                                    )
                                ),
                                "tool_call_id": str(tool_id or ""),
                                "session_id": state["session_id"],
                                "risk": review.risk,
                                "reason": review.reason,
                                "intercept_reason": review.intercept_reason,
                                "risk_analysis": review.risk_analysis,
                                "command_purpose": review.command_purpose,
                                "content": (
                                    f"【自动审批·{review.risk}】"
                                    + (
                                        "已批准："
                                        if approved
                                        else (
                                            "审查不可用："
                                            if not review.available
                                            else "已拒绝："
                                        )
                                    )
                                    + review.reason
                                ),
                            },
                            emit=emit,
                        )
                        if approved:
                            add_approval_grant(
                                state["session_id"],
                                sec_decision.request_digest,
                                "allow_once",
                            )
                        elif review.available and emit is not None:
                            # Auto-review never expands the application boundary. A denial
                            # may be overridden once by the user, but only for
                            # this exact digest-bound request.
                            appr_id = new_approval_id()
                            override_spec = dict(spec)
                            override_spec["title"] = "自动审批已拒绝：人工覆盖"
                            override_spec["subtitle"] = review.reason

                            async def _emit_auto_review_override():
                                await _emit_tool_approval_required_sse(
                                    emit,
                                    state["session_id"],
                                    appr_id,
                                    tool_name,
                                    override_spec["title"],
                                    override_spec["message"],
                                    override_spec.get("subtitle") or "",
                                    str(tool_id or ""),
                                    extra={
                                        "allow_always_available": bool(
                                            override_spec.get(
                                                "allow_always_available", False
                                            )
                                        ),
                                        "force_approval": bool(
                                            override_spec.get("force_approval", False)
                                        ),
                                        # Override cards (auto-review denial)
                                        # never offer the workspace grant; the
                                        # two-step flow lives on normal cards.
                                        "external_workspace_grantable": False,
                                        "approval_level": str(
                                            override_spec.get("approval_level")
                                            or "warning"
                                        ),
                                        "rule_action": str(
                                            override_spec.get("rule_action") or ""
                                        ),
                                        "rule_pattern": str(
                                            override_spec.get("rule_pattern") or ""
                                        ),
                                        "allow_session_available": bool(
                                            override_spec.get("allow_session_available", True)
                                        ),
                                        "egress_intent": str(override_spec.get("egress_intent") or "none"),
                                        "destinations": list(override_spec.get("destinations") or []),
                                        "data_sources": list(override_spec.get("data_sources") or []),
                                        "analysis_confidence": str(override_spec.get("analysis_confidence") or ""),
                                        "enforcement_level": str(override_spec.get("enforcement_level") or ""),
                                        "enforcement_reason": str(override_spec.get("enforcement_reason") or ""),
                                        "grant_scope": str(override_spec.get("grant_scope") or ""),
                                        "rule_id": sec_decision.rule_id,
                                        "destructive_summary": str(
                                            override_spec.get("destructive_summary") or ""
                                        ),
                                        "destructive_kinds": list(
                                            override_spec.get("destructive_kinds") or []
                                        ),
                                        "auto_review_override": True,
                                        "rejection_reason_suggestion": str(
                                            review.reason or ""
                                        ),
                                    },
                                )

                            try:
                                approval_resolution = await _await_steerable(
                                    state,
                                    wait_tool_ui_approval_after_emit(
                                        state["session_id"],
                                        appr_id,
                                        _emit_auto_review_override,
                                        metadata={
                                        "_durable": True,
                                        "run_id": str(state.get("_runtime_v2_run_id") or ""),
                                        "tool_call_id": str(tool_id or ""),
                                        "tool": redact_sensitive_tool_text(tool_name),
                                        "title": override_spec["title"],
                                        "message": redact_sensitive_tool_text(
                                            override_spec["message"]
                                        ),
                                        "subtitle": redact_sensitive_tool_text(review.reason),
                                        "security_request_digest": sec_decision.request_digest,
                                        "security_grant_digest": str(override_spec.get("security_grant_digest") or ""),
                                        "security_rule_id": sec_decision.rule_id,
                                        "rule_id": sec_decision.rule_id,
                                        "destructive_summary": str(
                                            override_spec.get("destructive_summary") or ""
                                        ),
                                        "destructive_kinds": list(
                                            override_spec.get("destructive_kinds") or []
                                        ),
                                        # The override window offers the same
                                        # "始终允许同类操作" choice as a normal
                                        # approval whenever a durable rule can
                                        # actually be generated. Forced
                                        # approvals (dangerous/dynamic) never
                                        # reach this path.
                                        "allow_always_available": bool(
                                            override_spec.get(
                                                "allow_always_available", False
                                            )
                                        ),
                                        "force_approval": bool(
                                            override_spec.get("force_approval", False)
                                        ),
                                        "approval_level": str(
                                            override_spec.get("approval_level")
                                            or "warning"
                                        ),
                                        "rule_action": str(
                                            override_spec.get("rule_action") or ""
                                        ),
                                        "rule_pattern": str(
                                            override_spec.get("rule_pattern") or ""
                                        ),
                                        "allow_session_available": bool(
                                            override_spec.get("allow_session_available", True)
                                        ),
                                        "egress_intent": str(override_spec.get("egress_intent") or "none"),
                                        "destinations": list(override_spec.get("destinations") or []),
                                        "data_sources": list(override_spec.get("data_sources") or []),
                                        "analysis_confidence": str(override_spec.get("analysis_confidence") or ""),
                                        "enforcement_level": str(override_spec.get("enforcement_level") or ""),
                                        "enforcement_reason": str(override_spec.get("enforcement_reason") or ""),
                                        "grant_scope": str(override_spec.get("grant_scope") or ""),
                                        "auto_review_override": True,
                                        "rejection_reason_suggestion": redact_sensitive_tool_text(
                                            review.reason
                                        ),
                                        },
                                        return_resolution=True,
                                        review_context={
                                            "request": sec_request,
                                            "user_intent": str(
                                                state.get("_submitted_user_input") or ""
                                            ),
                                            "review_context": tool_review_context,
                                        },
                                    ),
                                    emit,
                                    "tool_approval",
                                )
                                if isinstance(approval_resolution, dict):
                                    approved = bool(
                                        approval_resolution.get("approved")
                                    )
                                    rejection_reason = str(
                                        approval_resolution.get("rejection_reason")
                                        or rejection_reason
                                    ).strip()
                                else:
                                    approved = bool(approval_resolution)
                            except ApprovalPersistenceError as exc:
                                return _blocked_tool_result(
                                    tool_name, tool_args, tool_id, str(exc)
                                )
                        elif not review.available and emit is not None:
                            # The automatic reviewer itself failed (invalid
                            # output/timeout). Fail-closed still requires a
                            # human decision, but the card must be honest:
                            # "reviewer unavailable", not "auto-review denied".
                            spec = dict(spec)
                            spec["title"] = "审查不可用，请人工确认"
                            spec["subtitle"] = review.reason
                            normal_pending = True
                    if normal_pending and not approved:
                        if emit is None or state.get("_background_tool"):
                            return _blocked_tool_result(
                                tool_name,
                                tool_args,
                                tool_id,
                                "Approval is required but no interactive approval channel is available.",
                            )
                        while True:
                            appr_id = new_approval_id()

                            async def _emit_appr():
                                await _emit_tool_approval_required_sse(
                                    emit,
                                    state["session_id"],
                                    appr_id,
                                    tool_name,
                                    spec["title"],
                                    spec["message"],
                                    spec.get("subtitle") or "",
                                    str(tool_id or ""),
                                    extra={
                                        "allow_always_available": bool(
                                            spec.get("allow_always_available", False)
                                        ),
                                        "force_approval": bool(
                                            spec.get("force_approval", False)
                                        ),
                                        "external_workspace_grantable": bool(
                                            spec.get("external_workspace_grantable", False)
                                        ),
                                        "approval_level": str(
                                            spec.get("approval_level") or "warning"
                                        ),
                                        "consequence": str(
                                            spec.get("consequence") or ""
                                        ),
                                        "rule_action": str(
                                            spec.get("rule_action") or ""
                                        ),
                                        "rule_pattern": str(
                                            spec.get("rule_pattern") or ""
                                        ),
                                        "allow_session_available": bool(
                                            spec.get("allow_session_available", True)
                                        ),
                                        "egress_intent": str(spec.get("egress_intent") or "none"),
                                        "destinations": list(spec.get("destinations") or []),
                                        "data_sources": list(spec.get("data_sources") or []),
                                        "analysis_confidence": str(spec.get("analysis_confidence") or ""),
                                        "enforcement_level": str(spec.get("enforcement_level") or ""),
                                        "enforcement_reason": str(spec.get("enforcement_reason") or ""),
                                        "grant_scope": str(spec.get("grant_scope") or ""),
                                        "rule_id": sec_decision.rule_id,
                                        "destructive_summary": str(
                                            spec.get("destructive_summary") or ""
                                        ),
                                        "destructive_kinds": list(
                                            spec.get("destructive_kinds") or []
                                        ),
                                        "required_dirs": list(spec.get("required_dirs") or []),
                                        "required_dirs_hint": str(spec.get("required_dirs_hint") or ""),
                                    },
                                )

                            try:
                                approval_resolution = await _await_steerable(
                                    state,
                                    wait_tool_ui_approval_after_emit(
                                        state["session_id"],
                                        appr_id,
                                        _emit_appr,
                                        metadata={
                                        "_durable": True,
                                        "run_id": str(state.get("_runtime_v2_run_id") or ""),
                                        "tool_call_id": str(tool_id or ""),
                                        "tool": redact_sensitive_tool_text(tool_name),
                                        "title": redact_sensitive_tool_text(spec["title"]),
                                        "message": redact_sensitive_tool_text(spec["message"]),
                                        "subtitle": redact_sensitive_tool_text(spec.get("subtitle") or ""),
                                        "security_request_digest": sec_decision.request_digest,
                                        "external_workspace_grantable": bool(spec.get("external_workspace_grantable", False)),
                                        "security_grant_digest": str(spec.get("security_grant_digest") or ""),
                                        "security_rule_id": sec_decision.rule_id,
                                        "rule_id": sec_decision.rule_id,
                                        "destructive_summary": str(
                                            spec.get("destructive_summary") or ""
                                        ),
                                        "destructive_kinds": list(
                                            spec.get("destructive_kinds") or []
                                        ),
                                        "allow_always_available": bool(
                                            spec.get("allow_always_available", False)
                                        ),
                                        "force_approval": bool(
                                            spec.get("force_approval", False)
                                        ),
                                        "approval_level": str(
                                            spec.get("approval_level") or "warning"
                                        ),
                                        "consequence": str(
                                            spec.get("consequence") or ""
                                        ),
                                        "rule_action": str(
                                            spec.get("rule_action") or ""
                                        ),
                                        "rule_pattern": str(
                                            spec.get("rule_pattern") or ""
                                        ),
                                        "allow_session_available": bool(
                                            spec.get("allow_session_available", True)
                                        ),
                                        "egress_intent": str(spec.get("egress_intent") or "none"),
                                        "destinations": list(spec.get("destinations") or []),
                                        "data_sources": list(spec.get("data_sources") or []),
                                        "analysis_confidence": str(spec.get("analysis_confidence") or ""),
                                        "enforcement_level": str(spec.get("enforcement_level") or ""),
                                        "enforcement_reason": str(spec.get("enforcement_reason") or ""),
                                        "grant_scope": str(spec.get("grant_scope") or ""),
                                        "required_dirs": list(spec.get("required_dirs") or []),
                                        "required_dirs_hint": str(spec.get("required_dirs_hint") or ""),
                                        },
                                        return_decision=True,
                                        return_resolution=True,
                                        review_context={
                                            "request": sec_request,
                                            "user_intent": str(
                                                state.get("_submitted_user_input") or ""
                                            ),
                                            "review_context": tool_review_context,
                                        },
                                    ),
                                    emit,
                                    "tool_approval",
                                )
                            except ApprovalPersistenceError as exc:
                                return _blocked_tool_result(
                                    tool_name, tool_args, tool_id, str(exc)
                                )
                            if isinstance(approval_resolution, dict):
                                approval_decision = str(
                                    approval_resolution.get("decision") or "deny"
                                )
                                rejection_reason = str(
                                    approval_resolution.get("rejection_reason")
                                    or rejection_reason
                                ).strip()
                            else:
                                approval_decision = str(
                                    approval_resolution or "deny"
                                )
                            if approval_decision in {
                                "allow_external_workspace",
                                "allow_external_workspace_once",
                            }:
                                try:
                                    from session_authorized_dirs import add_authorized_dir, authorize_dir_for_current_tool
                                    req_dirs = list(spec.get("required_dirs") or [])
                                    if not req_dirs:
                                        req_dirs = list(sec_decision.constraints.get("required_dirs") or [])
                                    for rd in req_dirs:
                                        if approval_decision == "allow_external_workspace":
                                            add_authorized_dir(state["session_id"], rd)
                                        else:
                                            authorize_dir_for_current_tool(state["session_id"], rd)
                                except Exception as e:
                                    import logging
                                    logging.getLogger(__name__).warning("add_authorized_dir failed: %s", e)
                                spec = dict(spec)
                                spec["external_workspace_grantable"] = False
                                durable_workspace_grant = (
                                    approval_decision == "allow_external_workspace"
                                )
                                hint = ", ".join(req_dirs[:2]) if req_dirs else "目录"
                                spec["title"] = (
                                    f"确认执行工具（已授权目录 {hint}）"
                                    if durable_workspace_grant
                                    else f"确认执行工具（已允许本次目录 {hint}）"
                                )
                                spec["subtitle"] = (
                                    "目录授权已单独允许；"
                                    "请继续确认本次工具操作本身。（同级或上层目录仍需单独授权）"
                                )
                                sec_request2, sec_decision2, sec_context2 = authorize_tool(
                                    session_id=state["session_id"],
                                    tool_name=execution_name,
                                    arguments=tool_args if isinstance(tool_args, dict) else {},
                                    workspace=security_workspace,
                                )
                                if sec_decision2.outcome == DecisionOutcome.ALLOW:
                                    approved = True
                                    sec_request, sec_decision, sec_context = sec_request2, sec_decision2, sec_context2
                                    break
                                sec_request, sec_decision, sec_context = sec_request2, sec_decision2, sec_context2
                                continue
                            approved = (
                                bool(approval_resolution.get("approved"))
                                if isinstance(approval_resolution, dict)
                                else approval_decision != "deny"
                            )
                            break
                    if not approved:
                        return _tool_result_user_denied_ui(
                            tool_name,
                            tool_args,
                            tool_id,
                            rejection_reason,
                        )
                    sec_request, sec_decision, sec_context = authorize_tool(
                        session_id=state["session_id"],
                        tool_name=execution_name,
                        arguments=tool_args if isinstance(tool_args, dict) else {},
                        workspace=security_workspace,
                    )
                    if sec_decision.outcome != DecisionOutcome.ALLOW:
                        return _blocked_tool_result(
                            tool_name,
                            tool_args,
                            tool_id,
                            "Approval could not be bound to the final tool request.",
                        )

                # Recheck task authority and final arguments after approvals.
                if tool_descriptor is not None:
                    from session_control.configuration import constrain_call
                    try:
                        constrain_call(state["session_id"], tool_descriptor, tool_args,
                                       security_workspace, inject=False)
                    except ValueError as exc:
                        return _blocked_tool_result(tool_name, tool_args, tool_id, str(exc))
                async def mark_execution_started():
                    await _raise_if_steer_requested(state, emit, "tool")
                    if background_marker:
                        background_marker["permission_mode"] = str(sec_context.mode)
                        background_marker["cancel_event"] = tool_cancel.current_cancel_event()
                        if tool_name == "run_shell":
                            background_marker["shell_ready"] = asyncio.get_running_loop().create_future()
                        background_marker["executing"] = True
                    await _push_stream_event(state, {
                        "type": "tool_execution_state", "ephemeral": True,
                        "tool_call_id": tool_id, "tool_call_index": tool_call_index,
                        "tool": tool_name, "react_iter": int(iter_count),
                        "status": "waiting_input" if tool_name == "ask_user" else "running", "executed": True,
                    }, emit=emit)

                # A queued shell command may still be waiting for the workspace
                # lease. Do not hand it off or claim it executed at that point.
                if tool_name != "run_shell":
                    await mark_execution_started()

                def _response_from_outcome(
                    outcome: ToolOutcome,
                    started: float,
                    *,
                    json_output: bool = False,
                    read_output: bool = False,
                ) -> Dict[str, Any]:
                    raw_result = (
                        outcome.content
                        if outcome.content is not None
                        else f"Error: {outcome.message or outcome.code}" if outcome.kind is ToolOutcomeKind.FAILED else ""
                    )
                    control_result = outcome.metadata.get("control_result")
                    if json_output and not isinstance(raw_result, str):
                        result_str = json.dumps(raw_result, ensure_ascii=False, default=str)
                    elif read_output and isinstance(raw_result, str):
                        # 仅文本结果需要按行折叠；结构化结果走下面的图片块通道。
                        result_str = _wrap_read_only_tool_output_lines(raw_result)
                    else:
                        result_str = redact_sensitive_tool_text(raw_result)
                    tool_failed = outcome.kind is ToolOutcomeKind.FAILED
                    structured_result = isinstance(raw_result, list) and any(
                        isinstance(block, dict) and block.get("type") == "image" for block in raw_result
                    )
                    result_for_log, result_for_llm, result_for_ui = _tool_result_details_for_views(
                        raw_result if structured_result else result_str, tool_name, state, str(tool_id or "")
                    )
                    if structured_result:
                        from agent_openai import normalize_content_text
                        result_str = redact_sensitive_tool_text(normalize_content_text(raw_result))
                    response = {
                        "type": "tool",
                        "tool_name": redact_sensitive_tool_text(tool_name),
                        "tool_args": redact_sensitive_tool_obj(tool_args),
                        "tool_id": tool_id,
                        "tool_call_index": tool_call_index,
                        "result": result_str,
                        "tool_detail_log": result_for_log,
                        "tool_detail_llm": result_for_llm,
                        "tool_detail_ui": result_for_ui,
                        "result_for_log": result_for_log,
                        "tool_failed": tool_failed,
                        "tool_status": tool_outcome_status(outcome, duration_ms=_timing_ms(started)),
                        "execution_status": outcome.metadata.get("execution_status"),
                        "_tool_outcome_metadata": dict(outcome.metadata),
                    }
                    if isinstance(control_result, dict):
                        response["_control_result"] = dict(control_result)
                    return response

                from change_review_capture import ChangeReviewCapture

                review_capture = ChangeReviewCapture(
                    _workflow_callbacks, state, tool_name, tool_args, tool_id)
                _begin_change_review_capture = review_capture.before
                _finish_change_review_capture = review_capture.after
                _attach_change_review = review_capture.attach

                cancel_read_on_parent = bool(
                    tool_name == "grep"
                    or (tool_descriptor is not None and tool_descriptor.parallel_safe)
                )

                if tool_descriptor is not None and tool_descriptor.invoker_id:
                    started = time.perf_counter()
                    _host_candidate = iter_client.current_candidate() if callable(getattr(iter_client, "current_candidate", None)) else {}
                    _host_modalities = _host_candidate.get("input_modalities") or __import__("agent_openai")._client_input_modalities(iter_client)

                    async def _publish_host_tool_event(event: Dict[str, Any]) -> None:
                        await _push_stream_event(state, dict(event), emit=emit)

                    host_context = HostToolInvocationContext(
                        session_id=state["session_id"],
                        run_id=str(state.get("_runtime_v2_run_id") or ""),
                        tool_call_id=str(tool_id or ""),
                        state=state,
                        emit_event=_publish_host_tool_event,
                        services={
                            "tool_name": tool_name,
                            "tool_registry": tool_registry,
                            "security_context": sec_context,
                            "security_request": sec_request,
                            "security_decision": sec_decision,
                            "security_workspace": security_workspace,
                            "image_input_enabled": "image" in _host_modalities,
                            "model": _host_candidate.get("model") or iter_model,
                            "session_manager": session_manager,
                            "session_plan_store": session_plan_store,
                            "context_changed": lambda current_state: _workflow_callbacks().call(
                                "context_changed", current_state
                            ),
                            "runtime_v2_primary": _runtime_v2_is_primary(),
                            "raw_emit": emit,
                            "tool_batch_size": len(tool_calls_list or []),
                            "interaction_interrupt_check": lambda: (
                                not _state_run_has_write_fence(state)
                                or _state_interrupt_requested(state)
                                or (_steer_may_interrupt() and _steer_requested(state))
                            ),
                            "run_interrupt_check": lambda: (
                                not _state_run_has_write_fence(state)
                                or _state_interrupt_requested(state)
                            ),
                            "llm_history": state.get("llm_history", llm_history),
                            "context_window": int(iter_context_window),
                            "run_context_policy": _run_context_policy_serialized,
                            "edit_key_context": run_edit_key_context_instruction,
                            "progress_hint_event": _progress_hint_to_stream_event,
                            "derive_dialogue": derive_dialogue_from_assistant_history,
                            "persist_state": _persist_state,
                            "await_thread_keepalive": lambda work, hints, keepalive: (
                                _await_thread_with_sse_keepalive(
                                    work,
                                    state,
                                    emit,
                                    interval_sec=6.0,
                                    thread_hint_queue=hints,
                                    keepalive_event=keepalive,
                                    defer_steer=True,
                                )
                            ),
                            "session_meta": session_meta,
                            "await_steerable": lambda awaitable, stage: _await_steerable(
                                state, awaitable, emit, stage,
                                cancel_on_parent=cancel_read_on_parent,
                                background=(
                                    {"marker": background_marker, "passthrough": True}
                                    if background_marker else None
                                ),
                            ),
                            "should_propagate_exception": lambda exc: isinstance(
                                exc, _SteerRestartRequested
                            ),
                        },
                    )
                    outcome = await host_tool_invokers.invoke(
                        tool_descriptor.invoker_id,
                        host_context,
                        tool_args if isinstance(tool_args, dict) else {},
                    )
                    return _response_from_outcome(outcome, started)

                # MCP external tools are selected by their registered
                # invocation kind, never by a model-visible name prefix.
                if (
                    tool_descriptor is not None
                    and tool_descriptor.invocation_kind is ToolInvocationKind.MCP
                ):
                    started = time.perf_counter()
                    mcp_work_dir = str(session_work_root(session_meta))
                    active_candidate = iter_client.current_candidate() if callable(getattr(iter_client, "current_candidate", None)) else {}
                    mcp_modalities = active_candidate.get("input_modalities") or __import__("agent_openai")._client_input_modalities(iter_client)
                    change_review_capture = _begin_change_review_capture(
                        mcp_work_dir, observe_workspace=True
                    )
                    change_review_changes = []
                    change_review_tool_failed = False
                    try:
                        result = await _await_steerable(
                            state,
                            agent_mcp.invoke_tool_by_fname(
                                execution_name,
                                tool_args if isinstance(tool_args, dict) else {},
                                session_id=state["session_id"],
                                run_id=str(state.get("_runtime_v2_run_id") or ""),
                                tool_call_id=str(tool_id or ""),
                                work_dir=mcp_work_dir,
                                image_enabled="image" in mcp_modalities,
                                model=active_candidate.get("model") or iter_model,
                                return_outcome=True,
                                require_worktree_isolation=bool(
                                    mcp_work_dir
                                    and session_meta.get("git_worktree_managed")
                                ),
                            ),
                            emit,
                            "tool_mcp",
                            cancel_on_parent=cancel_read_on_parent,
                            background=(
                                {"marker": background_marker, "passthrough": True}
                                if background_marker else None
                            ),
                        )
                        outcome = result if isinstance(result, ToolOutcome) else ToolOutcome.completed(result)
                        change_review_tool_failed = outcome.kind is ToolOutcomeKind.FAILED
                    except _SteerRestartRequested:
                        change_review_tool_failed = True
                        raise
                    except Exception as e:
                        change_review_tool_failed = True
                        message = f"MCP 调用异常：{e}"
                        outcome = ToolOutcome.failed(
                            "mcp_invocation_error", message, content=message
                        )
                    finally:
                        change_review_changes = (
                            []
                            if state.get("_background_tool")
                            else _finish_change_review_capture(
                                change_review_capture, not change_review_tool_failed
                            )
                        )
                    return _attach_change_review(
                        _response_from_outcome(outcome, started, json_output=True),
                        change_review_changes,
                    )

                # Native Plugin API v1 tool. The entrypoint is loaded only in
                # a worker process; Pre/PostToolUse hooks still wrap this path.
                if (
                    tool_descriptor is not None
                    and tool_descriptor.invocation_kind is ToolInvocationKind.PLUGIN
                ):
                    started = time.perf_counter()
                    plugin_work_dir = str(session_work_root(session_meta))
                    change_review_capture = _begin_change_review_capture(
                        plugin_work_dir, observe_workspace=True
                    )
                    change_review_changes = []
                    change_review_tool_failed = False
                    try:
                        from agent_extensions import invoke_plugin_tool

                        async def _publish_plugin_extension_event(event: Mapping[str, Any]) -> None:
                            await _push_stream_event(state, dict(event), emit=emit)

                        result = await _await_steerable(
                            state,
                            invoke_plugin_tool(
                                execution_name,
                                tool_args if isinstance(tool_args, dict) else {},
                                work_dir=plugin_work_dir,
                                require_worktree_isolation=bool(
                                    session_meta.get("git_worktree_managed")
                                    and (
                                        session_meta.get("subagent_work_dir")
                                        or session_meta.get("git_worktree_path")
                                    )
                                ),
                                session_id=str(state.get("session_id") or ""),
                                run_id=str(state.get("_runtime_v2_run_id") or ""),
                                cancellation_id=str(tool_id or ""),
                                should_cancel=lambda: (
                                    (_steer_may_interrupt() and _steer_requested(state))
                                    or _state_interrupt_requested(state)
                                ),
                                publish_event=_publish_plugin_extension_event,
                            ),
                            emit,
                            "tool_plugin",
                            cancel_on_parent=cancel_read_on_parent,
                            background=(
                                {"marker": background_marker, "passthrough": True}
                                if background_marker else None
                            ),
                        )
                        outcome = ToolOutcome.completed(result)
                    except _SteerRestartRequested:
                        change_review_tool_failed = True
                        raise
                    except Exception as e:
                        change_review_tool_failed = True
                        message = f"Plugin tool error ({tool_name}): {e}"
                        outcome = ToolOutcome.failed(
                            "plugin_invocation_error", message, content=message
                        )
                    finally:
                        change_review_changes = (
                            []
                            if state.get("_background_tool")
                            else _finish_change_review_capture(
                                change_review_capture, not change_review_tool_failed
                            )
                        )
                    return _attach_change_review(
                        _response_from_outcome(outcome, started, json_output=True),
                        change_review_changes,
                    )

                tool_func = tools_dict.get(tool_name)
                tool_failed = False
                tool_invoke_started = time.perf_counter()
                temporary_write_path = ""
                change_review_capture = None
                change_review_changes = []
                change_review_tool_failed = False
                shell_execution_state = {}
                if not tool_func:
                    result = f"未知工具：{tool_name}"
                    tool_failed = True
                else:
                    workspace_lock = None
                    workspace_lock_acquired = False
                    try:
                        from workspace_lease_policy import (
                            acquire_workspace_write_lock,
                            workspace_write_lock,
                        )

                        workspace_lock = workspace_write_lock(session_meta, tool_name)
                        if workspace_lock is not None:
                            await acquire_workspace_write_lock(workspace_lock)
                            workspace_lock_acquired = True
                        if tool_name == "run_shell":
                            await mark_execution_started()
                        _sid = state.get("session_id", "") if isinstance(state, dict) else ""
                        shell_delta_seq = 0
                        shell_output_stream = ""

                        def _run_shell_should_interrupt() -> bool:
                            # Only an explicit stop or loss of ownership ends
                            # the process. The outer dispatcher handles steer.
                            return bool(
                                not _state_run_has_write_fence(state)
                                or _state_interrupt_requested(state)
                            )

                        async def _emit_run_shell_output(
                            stream_name: str,
                            delta: str,
                        ) -> None:
                            nonlocal shell_delta_seq, shell_output_stream
                            if not delta:
                                return
                            normalized_stream = (
                                "stderr" if stream_name == "stderr" else "stdout"
                            )
                            raw_delta = delta
                            if normalized_stream != shell_output_stream:
                                if not shell_output_stream:
                                    prefix = (
                                        "\nSTDERR:\n"
                                        if normalized_stream == "stderr"
                                        else "\n实时输出\n"
                                    )
                                else:
                                    prefix = (
                                        "\nSTDERR:\n"
                                        if normalized_stream == "stderr"
                                        else "\nSTDOUT:\n"
                                    )
                                delta = prefix + delta
                                shell_output_stream = normalized_stream
                            shell_delta_seq += 1
                            await _push_stream_event(
                                state,
                                {
                                    "type": "tool_command_delta",
                                    "ephemeral": True,
                                    "stream_seq": call_stream_seq,
                                    "delta_seq": shell_delta_seq,
                                    "react_iter": int(iter_count),
                                    "tool_call_id": str(tool_id or ""),
                                    "tool_call_index": tool_call_index,
                                    "tool": "run_shell",
                                    "stream": normalized_stream,
                                    "raw_delta": raw_delta,
                                    "delta": delta,
                                },
                                emit=emit,
                            )

                        # 会话工作根：子代理 worktree → 用户指定的会话目录 → 默认目录。
                        # 根会话现在也能拿到自己的目录（原先只有子代理走这条覆盖）。
                        worktree_root = session_work_root_raw(session_meta)
                        # 内置工具读图的模型能力门（判定源与 MCP 分支一致）：
                        # 非多模态模型在工具执行前就拿到明确错误，而不是"看不到的图片"；
                        # 能力解析失败时保持 None（不拦截），避免误伤可读图模型。
                        try:
                            _tool_candidate = (
                                iter_client.current_candidate()
                                if callable(getattr(iter_client, "current_candidate", None))
                                else {}
                            )
                            _tool_modalities = (
                                _tool_candidate.get("input_modalities")
                                if isinstance(_tool_candidate, dict)
                                else None
                            ) or __import__("agent_openai")._client_input_modalities(iter_client)
                            _tool_image_input_enabled = "image" in {
                                str(value or "").strip().lower()
                                for value in (_tool_modalities or ())
                            }
                        except Exception:
                            _tool_image_input_enabled = None
                        async def _emit_run_shell_state(payload: dict) -> None:
                            ready = background_marker.get("shell_ready")
                            if ready is not None and not ready.done():
                                ready.set_result(str(payload.get("job_id") or ""))
                            shell_execution_state.update(payload)
                            if emit:
                                await _push_stream_event(state, {"type": "tool_execution_state",
                                    "stream_seq": call_stream_seq,
                                    "ephemeral": True, "tool_call_id": tool_id,
                                    "tool_call_index": tool_call_index, "react_iter": int(iter_count),
                                    **payload}, emit=emit)
                        with run_shell_runtime_context(
                            interrupt_check=(
                                _run_shell_should_interrupt
                                if _sid and tool_name == "run_shell"
                                else None
                            ),
                            output_sink=(
                                _emit_run_shell_output
                                if emit and tool_name == "run_shell"
                                else None
                            ),
                            state_sink=_emit_run_shell_state if tool_name == "run_shell" else None,
                        ):
                            with tool_work_dir_override(worktree_root or None), tool_model_media_context(
                                image_enabled=_tool_image_input_enabled
                            ), execution_scope(
                                session_id=state["session_id"],
                                context=sec_context,
                                request=sec_request,
                                decision=sec_decision,
                                workspace=security_workspace,
                            ):
                                change_review_capture = _begin_change_review_capture(worktree_root)
                                _native_background = (
                                    {"marker": background_marker, "passthrough": True}
                                    if background_marker or tool_name == "run_shell" else None
                                )
                                try:
                                    if hasattr(tool_func, "ainvoke"):
                                        result = await _await_steerable(
                                            state,
                                            tool_func.ainvoke(tool_args),
                                            emit,
                                            "tool",
                                            cancel_on_parent=cancel_read_on_parent,
                                            background=_native_background,
                                        )
                                    elif hasattr(tool_func, "invoke"):
                                        result = await _await_steerable(
                                            state,
                                            asyncio.to_thread(lambda: tool_func.invoke(tool_args)),
                                            emit,
                                            "tool",
                                            cancel_on_parent=cancel_read_on_parent,
                                            background=_native_background,
                                        )
                                    else:
                                        result = await _await_steerable(
                                            state,
                                            _invoke_plain_tool(tool_func, tool_args, grep_metadata={
                                                "session_id": str(_sid or ""),
                                                "run_id": str(state.get("_runtime_v2_run_id") or ""),
                                                "react_iter": int(iter_count),
                                                "tool_call_id": str(tool_id or ""),
                                            } if tool_name == "grep" else None),
                                            emit,
                                            "tool",
                                            cancel_on_parent=cancel_read_on_parent,
                                            background=_native_background,
                                        )
                                    if tool_name == "write_file" and isinstance(tool_args, dict) and tool_args.get("temporary"):
                                        try:
                                            raw_temp = tool_args.get("path") or tool_args.get("target_directory") or tool_args.get("file_path") or AGENT_DEFAULT_WRITE_FILENAME
                                            temporary_write_path = str(runtime_files.current_run(WORK_DIR).temporary_path(str(raw_temp)))
                                        except (ValueError, OSError):
                                            logger.warning("Could not capture temporary write path", exc_info=True)
                                except BaseException:
                                    change_review_tool_failed = True
                                    raise
                                finally:
                                    change_review_changes = (
                                        []
                                        if state.get("_background_tool")
                                        else _finish_change_review_capture(
                                            change_review_capture, not change_review_tool_failed)
                                    )
                    except _SteerRestartRequested:
                        raise
                    except Exception as e:
                        result = f"工具执行异常：{str(e)}"
                        tool_failed = True
                    finally:
                        if workspace_lock is not None and workspace_lock_acquired:
                            try:
                                workspace_lock.release()
                            except RuntimeError:
                                pass

                logger.info(
                    "tool_execution_timing session=%s tool=%s invoke_ms=%s react_iter=%s",
                    state.get("session_id", ""),
                    redact_sensitive_tool_text(tool_name),
                    _timing_ms(tool_invoke_started),
                    int(iter_count),
                )
                tool_invoke_ms = _timing_ms(tool_invoke_started)
                outcome = (
                    ToolOutcome.failed("host_tool_error", str(result), content=result)
                    if tool_failed
                    else legacy_tool_outcome(tool_name, result, execution_state=shell_execution_state)
                )
                response = _response_from_outcome(
                    outcome,
                    tool_invoke_started,
                    json_output=not isinstance(result, str),
                    read_output=bool(
                        tool_descriptor is not None
                        and tool_descriptor.effect == "read"
                    ),
                )
                response["tool_status"]["duration_ms"] = tool_invoke_ms
                response["_temporary_write_path"] = temporary_write_path
                return _attach_change_review(response, change_review_changes)


            async def execute_one(tool_call, scope=None):
                """Execute a closed tool call through the Hook lifecycle."""

                if scope is not None:
                    return await _execute_one_impl(
                        tool_call, scope.state, scope.emit, scope.marker)
                return await _execute_one_impl(tool_call, state, emit, None)

            async def _execute_one_impl(tool_call, state, emit, background_marker):
                """Body of ``execute_one``; state/emit may be an isolated scope."""

                call = dict(tool_call or {})
                if background_marker is not None:
                    call["_background_marker"] = background_marker
                call["_execution_stream_seq"] = llm_stream_seq
                call_react_iter = int(iter_count)
                tool_name = str(call.get("name") or "")
                tool_args = call.get("args") if isinstance(call.get("args"), dict) else {}
                tool_id = str(call.get("id") or "")
                tool_descriptor = tool_registry.resolve(tool_name)

                def short_circuit(result: Dict[str, Any]) -> Dict[str, Any]:
                    """Persist metrics for rejected calls that never reach execution."""
                    execution_metrics.record_tool(
                        state["session_id"],
                        str(state.get("_runtime_v2_run_id") or ""),
                        int(iter_count),
                        redact_sensitive_tool_text(tool_name or "unknown"),
                        0,
                        bool(result.get("tool_failed", True)),
                    )
                    result["execution_stream_seq"] = call["_execution_stream_seq"]
                    result["execution_react_iter"] = call_react_iter
                    return result

                # Parse corruption before unwrapping. Keep the assistant's
                # original call untouched; all execution policies see target.
                if tool_name == "tool_call" and tool_registry.disclosure is not None:
                    if isinstance(tool_args.get(_STREAM_CORRUPTED_ARGUMENTS_KEY), str):
                        return short_circuit(_corrupted_stream_args_result(
                            tool_name, tool_id, call.get("index"),
                            corrupted_length=len(tool_args[_STREAM_CORRUPTED_ARGUMENTS_KEY]),
                        ))
                    try:
                        call = tool_search.resolve_call(tool_registry, call)
                    except ValueError as exc:
                        return short_circuit(_blocked_tool_result(tool_name, tool_args, tool_id, str(exc)))
                    tool_name, tool_args = call["name"], call["args"]
                    tool_descriptor = tool_registry.resolve(tool_name)

                if tool_name not in executable_tool_names:
                    return short_circuit(
                        _unknown_tool_result(tool_name, tool_args, tool_id)
                    )
                if isinstance(tool_args.get(_STREAM_CORRUPTED_ARGUMENTS_KEY), str):
                    corrupted = _corrupted_stream_args_result(
                        tool_name,
                        tool_id,
                        call.get("index"),
                        corrupted_length=len(tool_args[_STREAM_CORRUPTED_ARGUMENTS_KEY]),
                    )
                    return short_circuit(corrupted)
                if tool_descriptor is not None:
                    from session_control.configuration import constrain_call
                    try:
                        tool_args = constrain_call(state["session_id"], tool_descriptor, tool_args,
                                                   session_work_root(session_meta))
                        call["args"] = tool_args
                    except ValueError as exc:
                        return short_circuit(_blocked_tool_result(tool_name, tool_args, tool_id, str(exc)))
                pre = await _dispatch_state_hook(
                    "PreToolUse",
                    state,
                    {
                        "tool_name": tool_name,
                        "tool_input": dict(tool_args),
                        "tool_call_id": tool_id,
                    },
                    emit,
                )
                if pre.updated_input is not None:
                    tool_args = dict(pre.updated_input)
                    call["args"] = tool_args
                if (
                    pre.requires_approval
                    and session_permission_mode(state["session_id"]) != PermissionMode.FULL_ACCESS
                ):
                    if emit is None or state.get("_background_tool"):
                        return short_circuit(
                            _blocked_tool_result(
                                tool_name,
                                tool_args,
                                tool_id,
                                _hook_decision_reason(pre, "Hook requested approval but no UI approval channel is available."),
                            )
                        )
                    call["_hook_approval_spec"] = {
                        "title": "Hook 请求确认",
                        "message": _hook_decision_reason(
                            pre,
                            f"Hook requested approval before executing `{tool_name}`.",
                        ),
                        "subtitle": tool_name,
                        "brief": f"Hook / {tool_name}",
                    }
                if pre.blocked or pre.should_pause:
                    reason = _hook_decision_reason(pre, "execution rejected by PreToolUse Hook")
                    if pre.should_pause:
                        state["_hook_pause_requested"] = reason
                    blocked = _blocked_tool_result(
                        tool_name,
                        tool_args,
                        tool_id,
                        reason,
                        paused=pre.should_pause,
                    )
                    blocked["tool_call_index"] = call.get("index")
                    return short_circuit(blocked)

                before_event = None
                before_context = ""
                if tool_descriptor is not None and tool_descriptor.invoker_id:
                    registered_events = host_tool_invokers.before_hook_events(
                        tool_descriptor.invoker_id, tool_args
                    )
                    before_event = registered_events[0] if registered_events else None
                if before_event:
                    before = await _dispatch_state_hook(
                        before_event,
                        state,
                        {
                            "tool_name": tool_name,
                            "tool_input": dict(tool_args),
                            "tool_call_id": tool_id,
                        },
                        emit,
                    )
                    before_context = str(before.additional_context or "")
                    if (
                        before.requires_approval
                        and session_permission_mode(state["session_id"]) != PermissionMode.FULL_ACCESS
                    ):
                        if emit is None or state.get("_background_tool"):
                            blocked = _blocked_tool_result(
                                tool_name,
                                tool_args,
                                tool_id,
                                _hook_decision_reason(
                                    before,
                                    f"{before_event} Hook requested approval but no UI approval channel is available.",
                                ),
                            )
                            blocked["tool_call_index"] = call.get("index")
                            return short_circuit(blocked)
                        call["_hook_approval_spec"] = {
                            "title": "Hook 请求确认",
                            "message": _hook_decision_reason(
                                before,
                                f"{before_event} Hook requested approval before `{tool_name}`.",
                            ),
                            "subtitle": tool_name,
                            "brief": f"{before_event} / {tool_name}",
                        }
                    if before.blocked or before.should_pause:
                        reason = _hook_decision_reason(before, f"execution rejected by {before_event} Hook")
                        if before.should_pause:
                            state["_hook_pause_requested"] = reason
                        blocked = _blocked_tool_result(
                            tool_name,
                            tool_args,
                            tool_id,
                            reason,
                            paused=before.should_pause,
                        )
                        blocked["tool_call_index"] = call.get("index")
                        return short_circuit(blocked)

                audit_root = str(session_work_root(session_meta))
                audit_candidate = (
                    tool_descriptor is None
                    or tool_descriptor.effect not in {"read", "control"}
                )
                audit_before_started = time.perf_counter()
                audit_before_source = "none"
                if audit_candidate and audit_root in workspace_audit_tail_by_root:
                    before_workspace = workspace_audit_tail_by_root[audit_root]
                    audit_before_source = "previous_after"
                elif audit_candidate:
                    before_workspace = await asyncio.to_thread(
                        capture_workspace_state, audit_root
                    )
                    audit_before_source = "captured"
                else:
                    before_workspace = None
                audit_before_ms = _timing_ms(audit_before_started)
                observed_tool_started = time.perf_counter()
                from session_authorized_dirs import tool_directory_authorization_scope
                from agent_tools import capture_native_writes
                child_run = state.get("_subagent_parent_session_id") or state.get("_manual_subagent")
                with tool_directory_authorization_scope(state["session_id"]), (
                    capture_native_writes() if child_run else nullcontext(())
                ) as written:
                    result = await _execute_one_core(call, state, emit)
                transfer = (background_marker or {}).get("transfer_settled")
                if transfer is not None:
                    await transfer.wait()
                # Every backend (native, plugin, MCP, host) passes this boundary.
                # Keep the following workspace audit and result commit in the gap.
                state["_last_tool_returned_perf"] = time.perf_counter()
                state["_last_tool_returned_iter"] = int(call_react_iter)
                if isinstance(result, dict):
                    result["execution_stream_seq"] = call["_execution_stream_seq"]
                    result["execution_react_iter"] = call_react_iter
                observed_tool_ms = _timing_ms(observed_tool_started)
                detached_background = bool(state.get("_background_tool"))
                audit_after_started = time.perf_counter()
                if audit_candidate and not detached_background:
                    after_workspace = await asyncio.to_thread(
                        capture_workspace_state, audit_root
                    )
                    workspace_audit_tail_by_root[audit_root] = after_workspace
                else:
                    after_workspace = None
                audit_after_ms = _timing_ms(audit_after_started)
                file_changes = (
                    diff_workspace_states(before_workspace, after_workspace)
                    if not detached_background
                    else []
                )
                if audit_candidate and not detached_background:
                    logger.info(
                        "tool_workspace_audit_timing session=%s tool=%s "
                        "before_ms=%s before_source=%s after_ms=%s react_iter=%s",
                        state.get("session_id", ""),
                        redact_sensitive_tool_text(tool_name),
                        audit_before_ms,
                        audit_before_source,
                        audit_after_ms,
                        int(iter_count),
                    )
                failed = bool(isinstance(result, dict) and result.get("tool_failed"))
                execution_metrics.record_tool(
                    state["session_id"],
                    str(state.get("_runtime_v2_run_id") or ""),
                    int(iter_count),
                    redact_sensitive_tool_text(tool_name),
                    observed_tool_ms,
                    failed,
                    file_changes=file_changes,
                )
                if isinstance(result, dict) and file_changes:
                    result["file_changes"] = file_changes
                if (child_run and not failed and not detached_background and isinstance(result, dict)
                        and (written or file_changes or (result.get("ui") or {}).get("changes"))):
                    from agent_subagent_directory import record_changes
                    try:
                        await asyncio.to_thread(record_changes, session_manager, state, audit_root, result, written)
                    except Exception:
                        logger.warning("Could not record subagent resource labels", exc_info=True)
                if detached_background:
                    if isinstance(result, dict) and call.get("_bridge_call"):
                        result["bridge_call"] = call["_bridge_call"]
                    return result
                after_event = "PostToolUseFailure" if failed else "PostToolUse"
                after = await _dispatch_state_hook(
                    after_event,
                    state,
                    {
                        "tool_name": tool_name,
                        "tool_input": dict(tool_args),
                        "tool_call_id": tool_id,
                        "tool_result": result,
                        "success": not failed,
                    },
                    emit,
                )

                lifecycle_events: List[str] = []
                if not failed and isinstance(result, dict):
                    outcome_metadata = result.get("_tool_outcome_metadata") or {}
                    if isinstance(outcome_metadata, dict):
                        lifecycle_events.extend(
                            str(item)
                            for item in outcome_metadata.get("lifecycle_events") or []
                            if str(item).strip()
                        )
                lifecycle_results = []
                for lifecycle_event in lifecycle_events:
                    lifecycle_results.append(
                        await _dispatch_state_hook(
                            lifecycle_event,
                            state,
                            {
                                "tool_name": tool_name,
                                "tool_input": dict(tool_args),
                                "tool_call_id": tool_id,
                                "tool_result": result,
                                "success": not failed,
                            },
                            emit,
                        )
                    )

                hook_results = [after, *lifecycle_results]
                contexts = [str(pre.additional_context or ""), before_context]
                contexts.extend(str(item.additional_context or "") for item in hook_results)
                extra_context = "\n".join(item.strip() for item in contexts if item.strip())
                stop_result = next(
                    (
                        item
                        for item in hook_results
                        if item.blocked or item.should_pause or item.requires_approval
                    ),
                    None,
                )
                if stop_result is not None:
                    hook_stop_reason = _hook_decision_reason(
                        stop_result,
                        "post-execution Hook stopped continuation",
                    )
                    state["_hook_pause_requested"] = hook_stop_reason
                    await _workflow_callbacks().call_async("pause", state, hook_stop_reason, emit)
                if extra_context and isinstance(result, dict) and result.get("type") == "tool":
                    suffix = f"\n\n[Hook additional context]\n{extra_context}"
                    current_detail = result.get("tool_detail_llm") or result.get("result") or ""
                    if isinstance(current_detail, list):
                        # 结构化结果（如工具返回的图片块）必须保持块数组；字符串化会
                        # 毁掉 image 引用，这里把 Hook 附加上下文追加为独立文本块。
                        result["tool_detail_llm"] = [
                            *current_detail,
                            {"type": "text", "text": f"[Hook additional context]\n{extra_context}"},
                        ]
                    else:
                        result["tool_detail_llm"] = str(current_detail) + suffix
                if isinstance(result, dict) and call.get("_bridge_call"):
                    result["bridge_call"] = call["_bridge_call"]
                return result

            # ---------- 2.6 调用 LLM ----------
            _pre_api_timing_mark(pre_api_timings, "post_config_setup", _t_post_config_setup)
            _t_pre_api = time.perf_counter()
            await _await_context_policy_idle_for_session(state, emit)
            _pre_api_timing_mark(pre_api_timings, "context_policy_wait_pre_api", _t_pre_api)
            _t_pre_api = time.perf_counter()
            await _raise_if_steer_requested(state, emit, "react")
            if not _state_run_has_write_fence(state):
                raise asyncio.CancelledError()
            if _state_interrupt_requested(state):
                if _is_followup_interrupt(state["session_id"]):
                    raise asyncio.CancelledError()
                final_content = _interrupt_terminal_text(state["session_id"])
                await _push_stream_event(state, {"type": "status", "content": final_content.rstrip("。")}, emit=emit)
                break
            _pre_api_timing_mark(pre_api_timings, "final_interrupt_checks", _t_pre_api)
            _t_pre_api = time.perf_counter()
            _pre_send_timings: Dict[str, int] = {}
            _pre_api_timing_log(
                state["session_id"],
                pre_api_timings,
                react_iter=int(iter_count),
                messages=len(llm_messages),
                tools=len(combined_tools),
                estimated_tokens=int(effective_input_est),
                token_estimate_source=str(effective_token_source or ""),
                model=iter_model,
                **(_msg_token_paths or {}),
                **_gc_probe_extras(state),
            )
            _pre_api_timing_mark(_pre_send_timings, "timing_log", _t_pre_api)
            _t_pre_send = time.perf_counter()
            _metrics_run_id = str(state.get("_runtime_v2_run_id") or "")
            _metrics_extra: Dict[str, int] = {}
            if int(iter_count) == 1 and state.get("_run_start_perf") is not None:
                _startup_anchor = state.get("_req_wall_start")
                if _startup_anchor is not None:
                    _metrics_extra["startup_ms"] = int(
                        max(0.0, (_startup_anchor - state["_run_start_perf"]) * 1000.0)
                    )
                else:
                    _metrics_extra["startup_ms"] = int(
                        max(0.0, (time.perf_counter() - state["_run_start_perf"]) * 1000.0)
                    )
                state["_run_startup_ms"] = _metrics_extra["startup_ms"]
                execution_metrics.record_run_fields(
                    state["session_id"], _metrics_run_id,
                    startup_ms=_metrics_extra["startup_ms"],
                )
            if state.get("_last_round_gap_ms"):
                _metrics_extra["round_gap_ms"] = int(state["_last_round_gap_ms"])
            execution_metrics.record_request(
                state["session_id"], _metrics_run_id, int(iter_count),
                **_metrics_extra,
                model=iter_model,
                status="waiting_first_token",
                context={
                    "estimated_tokens": int(effective_input_est),
                    "context_window": int(iter_context_window),
                    "messages": len(llm_messages),
                    "tools": len(combined_tools),
                    "max_output_tokens": int(iter_max_output_tokens),
                    "source": effective_token_source,
                },
            )
            execution_metrics.record_phase(
                state["session_id"], _metrics_run_id, int(iter_count),
                "pre_api", pre_api_timings,
                total_ms=_pre_api_timing_total(pre_api_timings),
            )
            _pre_api_timing_mark(_pre_send_timings, "metrics_prepare", _t_pre_send)
            _t_pre_send = time.perf_counter()
            # Preserve the existing lightweight thinking indicator; detailed
            # phase diagnostics stay in backend timing logs only.
            if emit:
                await _push_stream_event(
                    state,
                    {"type": "status", "content": "正在思考中...", "ephemeral": True},
                    emit=emit,
                )
                await asyncio.sleep(0)
            _pre_api_timing_mark(_pre_send_timings, "thinking_status_emit", _t_pre_send)
            _t_pre_send = time.perf_counter()
            llm_messages_to_send = strip_reasoning_for_api_request(llm_messages)
            _pre_api_timing_mark(_pre_send_timings, "strip_reasoning", _t_pre_send)
            _t_pre_send = time.perf_counter()
            llm_runtime_policy = _llm_runtime_policy(emit)
            _pre_api_timing_mark(_pre_send_timings, "runtime_policy", _t_pre_send)
            _t_pre_send = time.perf_counter()
            pressure_snapshot = llm_runtime_policy["pressure_snapshot"]
            pressure_mode = str(llm_runtime_policy["cpu_pressure_mode"] or "normal")
            previous_pressure_mode = state.get("_cpu_pressure_mode")
            state["_cpu_pressure_mode"] = pressure_mode
            cpu_transition_event = _cpu_pressure_transition_event(
                previous_pressure_mode,
                pressure_snapshot,
            )
            if emit and cpu_transition_event is not None:
                await _push_stream_event(
                    state,
                    cpu_transition_event,
                    emit=emit,
                )
            execution_metrics.record_request(
                state["session_id"],
                str(state.get("_runtime_v2_run_id") or ""),
                int(iter_count),
                output_mode=llm_runtime_policy["output_mode"],
                output_mode_reason=llm_runtime_policy["reason"],
                cpu_pressure={
                    "mode": llm_runtime_policy["cpu_pressure_mode"],
                    "cpu_percent": llm_runtime_policy["cpu_percent"],
                    "cpu_average_percent": llm_runtime_policy["cpu_average_percent"],
                    "memory_percent": llm_runtime_policy["memory_percent"],
                    "available_memory_gb": llm_runtime_policy["available_memory_gb"],
                    "process_cpu_percent": llm_runtime_policy["process_cpu_percent"],
                    "event_loop_lag_ms": llm_runtime_policy["event_loop_lag_ms"],
                    "trigger": llm_runtime_policy["pressure_trigger"],
                },
            )
            _pre_api_timing_mark(_pre_send_timings, "pressure_emit_and_metrics", _t_pre_send)
            _t_pre_send = time.perf_counter()
            llm_stream_seq += 1
            state["_active_stream_seq"] = llm_stream_seq
            llm_delta_seq = 0
            tool_delta_seq = 0
            turn = None
            # A closed streamed call can run before the assistant turn arrives.
            # Reset every iteration: 0 means the current batch is still unknown.
            tool_calls_list = None
            streamed_this_call = False
            early_tool_detected = False
            seen_tool_call_ids: set = set()
            early_tool_acc: Dict[int, Dict[str, str]] = {}
            early_tool_tasks: Dict[int, asyncio.Task] = {}
            early_tool_results: Dict[int, Any] = {}
            early_tool_scopes: Dict[int, Any] = {}
            early_tool_cancel_events: Dict[int, threading.Event] = {}
            early_ordered_tool_lock = asyncio.Lock()
            # 定时器：检测 reasoning/content 停止
            thinking_timer_task = None
            api_resp: Any = None
            llm_call_usage: Optional[Dict[str, int]] = None
            llm_call_finish: Dict[str, Any] = {"finish_reason": None, "stop_reason": None}
            actual_response_model = ""
            steer_interrupted_this_call = False
            streamed_reasoning_parts: List[str] = []
            streamed_response_parts: List[str] = []

            request_scope_setter = getattr(iter_client, "set_request_scope", None)
            if callable(request_scope_setter):
                request_scope_setter(str(state.get("_runtime_v2_run_id") or ""))
                # 登记该会话的 live run scope，手动切换模型时可清空
                # 该 run 的熔断记录，让新选择立即生效。
                register_run_scope = getattr(iter_client, "note_scope_session", None)
                if callable(register_run_scope):
                    register_run_scope(str(state.get("session_id") or ""))

            def _early_tool_call_from_acc(idx: int) -> Optional[Dict[str, Any]]:
                row = early_tool_acc.get(int(idx))
                if not row:
                    return None
                name = (row.get("name") or "").strip()
                tid = row.get("id") or ""
                raw_args = row.get("arguments") or ""
                if not name or not tid:
                    return None
                if not raw_args:
                    return None
                # A JSON object cannot be complete in the middle of a value.
                # Keep the decoder as the authority for all possible endings.
                if (isinstance(raw_args, str) and raw_args.startswith("{")
                        and not raw_args.endswith(("}", " ", "\r", "\n", "\t"))):
                    return None
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    return None
                if isinstance(raw_args, str):
                    row["_closed_arguments"] = raw_args
                return {"name": name, "args": args if isinstance(args, dict) else {}, "id": tid, "index": int(idx)}

            def _background_eligible(tool_call: Dict[str, Any]) -> bool:
                """Whether a started call may outlive the foreground run.

                Interaction tools (ask_user), process/history control tools
                (context_manage, request_restart, tool_call) and serialized
                irreversible writes keep the original interrupt semantics.
                """
                try:
                    name = str((tool_call or {}).get("name") or "").strip()
                    if not name or name in BATCH_BARRIER_TOOL_NAMES:
                        return False
                    descriptor = (
                        tool_search.call_descriptor(tool_registry, tool_call)
                        or tool_registry.resolve(name)
                    )
                    if descriptor is not None and (
                        bool(getattr(descriptor, "interactive", False))
                        or str(getattr(descriptor, "effect", "") or "") == "control"
                    ):
                        return False
                    policy = _tool_steer_policy(name, descriptor)
                    return policy["interruptibility"] != "non_interruptible"
                except Exception:
                    logger.debug("background eligibility unknown", exc_info=True)
                    return False

            def _background_scope_for(tool_call: Dict[str, Any]):
                if not _background_eligible(tool_call):
                    return None
                try:
                    return background_tools.execution_scope(
                        state,
                        emit,
                        tool_call=tool_call,
                        react_iter=int(iter_count),
                        stream_seq=state.get("_active_stream_seq"),
                    )
                except Exception:
                    logger.debug("background scope unavailable", exc_info=True)
                    return None

            async def _run_early_tool_call(
                idx: int,
                tc: Dict[str, Any],
                cancel_event: Optional[threading.Event] = None,
            ) -> Any:
                scope = None
                cancel_token = (
                    tool_cancel.set_cancel_event(cancel_event)
                    if cancel_event is not None
                    else None
                )
                try:
                    early_descriptor = tool_search.call_descriptor(tool_registry, tc)
                    is_parallel_read = bool(
                        early_descriptor is not None and early_descriptor.parallel_safe
                    )

                    async def execute_closed_call() -> Any:
                        nonlocal scope
                        policy = _tool_steer_policy(
                            str(tc.get("name") or ""),
                            early_descriptor,
                        )
                        scope = _background_scope_for(tc)
                        early_tool_scopes[int(idx)] = scope
                        return await _await_steerable(
                            state,
                            execute_one(tc, scope),
                            emit,
                            "tool",
                            defer_steer=policy["interruptibility"] == "non_interruptible",
                            background=scope,
                            cancel_on_parent=is_parallel_read,
                            emit_abort=False,
                        )

                    if is_parallel_read:
                        r = await execute_closed_call()
                    else:
                        # Preserve model order for writes/Shell/other side effects
                        # while still starting the queue before finish_reason.
                        async with early_ordered_tool_lock:
                            r = await execute_closed_call()
                except (asyncio.CancelledError, _SteerRestartRequested):
                    if cancel_event is not None and (scope is None or not scope.detached):
                        cancel_event.set()
                    raise
                except Exception as e:
                    r = _tool_execution_error_result(tc, e)
                finally:
                    if cancel_token is not None:
                        tool_cancel.reset_cancel_event(cancel_token)
                early_tool_results[int(idx)] = r
                # The tool may execute as soon as its streamed JSON arguments
                # close, but its durable/live completed row must not overtake
                # this iteration's reasoning/response commit.  The normal
                # checkpoint below emits it after that LLM barrier; the steer
                # interruption path has the same ordered commit explicitly.
                return r

            def _maybe_start_closed_tool_call(payload_dict: Dict[str, Any]) -> None:
                try:
                    idx = int(payload_dict.get("index", 0) or 0)
                except Exception:
                    idx = 0
                row = early_tool_acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if payload_dict.get("id"):
                    row["id"] = str(payload_dict.get("id") or "")
                if payload_dict.get("name_delta"):
                    row["name"] = merge_streamed_tool_name(
                        row.get("name"),
                        payload_dict.get("name_delta"),
                    )
                if payload_dict.get("arguments_delta"):
                    row.pop("_closed_arguments", None)
                    row["arguments"] = row.get("arguments", "") + str(payload_dict.get("arguments_delta") or "")
                if idx in early_tool_tasks:
                    return
                tc = _early_tool_call_from_acc(idx)
                # Bridges wait for the complete assistant turn. This also
                # preserves interactive-batch validation before side effects.
                if not tc or tc.get("name") in tool_search.BRIDGE_NAMES:
                    return
                # A deferred control call can change the workspace/history.
                # Later streamed tools must wait behind it and resolve paths
                # only after its approval and execution complete.
                for preceding_index in range(idx):
                    # Only reuse proof that the identical, immutable text
                    # parsed. Always recheck names, barriers and descriptors.
                    previous = early_tool_acc.get(preceding_index)
                    if (previous and previous.get("id") and previous.get("arguments")
                            and previous.get("_closed_arguments") is previous["arguments"]):
                        previous_name = previous["name"].strip()
                    else:
                        preceding = _early_tool_call_from_acc(preceding_index)
                        if not preceding:
                            return
                        previous_name = str(preceding.get("name") or "")
                    if not previous_name or not _can_execute_closed_stream_tool(
                        previous_name, tool_registry.resolve(previous_name)
                    ):
                        return
                if not _can_execute_closed_stream_tool(
                    str(tc.get("name") or ""),
                    tool_registry.resolve(str(tc.get("name") or "")),
                ):
                    return
                if tc.get("_hook_approval_spec"):
                    return
                try:
                    early_workspace = session_work_root(session_meta)
                    early_descriptor = tool_registry.resolve(str(tc.get("name") or ""))
                    _early_request, early_decision, _early_context = authorize_tool(
                        session_id=state["session_id"],
                        tool_name=(early_descriptor.execution_name if early_descriptor else str(tc.get("name") or "")),
                        arguments=(tc.get("args") if isinstance(tc.get("args"), dict) else {}),
                        workspace=early_workspace,
                    )
                    if early_decision.outcome != DecisionOutcome.ALLOW:
                        return
                except Exception:
                    # If authorization cannot be classified yet, defer to the
                    # normal post-response path instead of reviewing against a
                    # partial assistant turn.
                    return
                # JSON parsing above is the completeness boundary. Tool category
                # controls concurrency/approval/cancellation, not start timing.
                early_cancel_event = (
                    threading.Event()
                    if early_descriptor is not None and early_descriptor.parallel_safe
                    else None
                )
                if early_cancel_event is not None:
                    early_tool_cancel_events[idx] = early_cancel_event
                early_tool_tasks[idx] = asyncio.create_task(
                    _run_early_tool_call(idx, tc, cancel_event=early_cancel_event)
                )

            from agent_request_executor import run_model_request
            from agent_request_timing import new_request_trace, request_timing_scope
            local_request_trace = None
            stream_error: Optional[BaseException] = None
            _pre_api_timing_mark(_pre_send_timings, "request_scope_and_setup", _t_pre_send)
            _pre_api_tail_ms = int(max(0.0, (time.perf_counter() - _t_pre_api) * 1000.0))
            execution_metrics.record_request(
                state["session_id"],
                str(state.get("_runtime_v2_run_id") or ""),
                int(iter_count),
                pre_api_tail_ms=_pre_api_tail_ms,
                pre_api_tail_events=_pre_send_timings,
            )
            if llm_runtime_policy["use_stream"]:
                t_llm_start = time.monotonic()
                state["_runtime_stage"] = "waiting_model"
                logger.info(
                    "llm_worker_started session=%s react_iter=%s model=%s",
                    state["session_id"],
                    int(iter_count),
                    iter_model,
                )
                worker_timing: Dict[str, float] = {}
                local_request_trace = new_request_trace(
                    state, int(iter_count), _req_wall_start, previous_trace=previous_request_trace)
                previous_request_trace = local_request_trace
                stream_usage_record_ms = 0
                stream_steer_poller = _StreamSteerPoller(state)
                async_stream_q: asyncio.Queue = asyncio.Queue()
                sync_q = _ThreadToAsyncQueue(asyncio.get_running_loop(), async_stream_q)
                stream_abort_event = threading.Event()
                stream_worker_done_event = threading.Event()
                stream_activity = _StreamActivityWatchdog(STREAM_WORKER_IDLE_TIMEOUT_SEC)
                stream_worker_args = (sync_q, iter_client, iter_model, llm_messages_to_send)
                stream_worker_kwargs = dict(
                    tools=combined_tools,
                    temperature=EXECUTOR_TEMPERATURE,
                    max_tokens=iter_max_output_tokens,
                    extra_body=EXECUTOR_EXTRA_BODY,
                    parallel_tool_calls=True,
                    reasoning_effort=EXECUTOR_REASONING_EFFORT,
                    request_context=transport_request_context,
                    should_abort=stream_abort_event.is_set,
                    cancel_via_task=True,
                    transport_observer=executor_http_client,
                    emit_deltas=bool(llm_runtime_policy.get("emit_deltas", True)),
                    on_stream_activity=stream_activity.touch,
                )

                # A timed-out socket can outlive this iteration. Freeze all worker
                # inputs so its eventual cleanup cannot touch the next request.
                def _run_stream_worker_logged(
                    _worker_timing=worker_timing, _request_trace=local_request_trace,
                    _args=stream_worker_args, _kwargs=stream_worker_kwargs,
                    _done=stream_worker_done_event, _sid=state["session_id"],
                    _react_iter=int(iter_count),
                ):
                    try:
                        _request_trace.mark("worker_entered")
                        with request_timing_scope(_request_trace):
                            return run_chat_completion_stream_worker(*_args, **_kwargs)
                    finally:
                        _worker_timing["completed_at"] = time.perf_counter()
                        _done.set()
                        logger.info(
                            "llm_worker_completed session=%s react_iter=%s model=%s",
                            _sid,
                            _react_iter,
                            _args[2],
                        )
                stream_timing_events: List[Dict[str, Any]] = []
                def _stream_model_switch_status(ev: Dict[str, Any], _queue=sync_q) -> None:
                    if not _should_suppress_model_switch_status(state, ev):
                        _queue.put(("status", ev))

                _set_model_switch_status_callback(
                    iter_client,
                    _stream_model_switch_status,
                )
                def _stream_fallback_adopted(sid: str, profile_id: str, model: str, _queue=sync_q) -> None:
                    # 会话绑定已经落地为实际服务的 profile，立刻通知前端对齐选择器。
                    _queue.put(("event", _model_profile_bound_event(sid, profile_id, model)))

                _set_fallback_adopted_callback(
                    iter_client,
                    _stream_fallback_adopted,
                )
                stream_task = asyncio.create_task(
                    run_model_request(iter_client, _run_stream_worker_logged, trace=local_request_trace)
                )
                def _report_dispatch_error(task, _queue=sync_q, _done=stream_worker_done_event):
                    # Initialization can fail before the worker owns the queue.
                    if not task.cancelled() and task.exception() is not None and not _done.is_set():
                        _done.set()
                        _queue.put(("err", task.exception()))
                        _queue.put(None)

                stream_task.add_done_callback(_report_dispatch_error)
                stream_loop = asyncio.get_running_loop()
                steer_control = _steer_control_from_state(state)
                steer_signal = (
                    steer_control.subscribe_abort(stream_loop)
                    if steer_control is not None
                    else None
                )
                queue_get_task: Optional[asyncio.Task] = asyncio.create_task(async_stream_q.get())
                steer_wait_task: Optional[asyncio.Task] = (
                    asyncio.create_task(steer_signal.wait())
                    if steer_signal is not None
                    else None
                )
                steer_fallback_task: Optional[asyncio.Task] = asyncio.create_task(asyncio.sleep(0.25))
                thinking_timer_token = 0

                def _cancel_thinking_timer() -> None:
                    nonlocal thinking_timer_task, thinking_timer_token
                    thinking_timer_token += 1
                    if thinking_timer_task and not thinking_timer_task.done():
                        thinking_timer_task.cancel()
                    thinking_timer_task = None

                def _reset_thinking_timer() -> None:
                    nonlocal thinking_timer_task
                    _cancel_thinking_timer()
                    token = thinking_timer_token
                    thinking_timer_task = asyncio.create_task(
                        _thinking_timer(
                            emit,
                            state,
                            should_emit=lambda _tok=token: (
                                thinking_timer_token == _tok
                                and not stream_abort_event.is_set()
                            ),
                        )
                    )

                try:
                    while True:
                        if stream_steer_poller.requested():
                            steer_interrupted_this_call = True
                            stream_abort_event.set()
                            break
                        waiters = {queue_get_task, steer_fallback_task}
                        if steer_wait_task is not None:
                            waiters.add(steer_wait_task)
                        done, _ = await asyncio.wait(
                            waiters,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if steer_wait_task is not None and steer_wait_task in done:
                            steer_interrupted_this_call = True
                            stream_abort_event.set()
                            break
                        if steer_fallback_task in done:
                            steer_fallback_task = asyncio.create_task(asyncio.sleep(0.25))
                            if stream_steer_poller.requested(force_probe=True):
                                steer_interrupted_this_call = True
                                stream_abort_event.set()
                                break
                        if queue_get_task not in done:
                            if turn is None and stream_error is None:
                                stream_error = stream_activity.stalled_error()
                                if stream_error is not None:
                                    stream_abort_event.set()
                                    logger.warning(
                                        "model stream stalled; reconnecting session=%s react_iter=%s: %s",
                                        state["session_id"], int(iter_count), stream_error,
                                    )
                                    await _push_stream_event(
                                        state,
                                        {"type": "status", "ephemeral": True,
                                         "content": f"模型输出已连续 {STREAM_WORKER_IDLE_TIMEOUT_SEC:g} 秒无更新，正在保存进度并恢复连接…"},
                                        emit=emit,
                                    )
                                    break
                            continue
                        item = queue_get_task.result()
                        queue_get_task = asyncio.create_task(async_stream_q.get())
                        if item is None:
                            break
                        tag, payload = item[0], item[1]
                        if tag == "err":
                            _cancel_thinking_timer()
                            stream_error = payload
                            continue
                        if tag == "status":
                            _cancel_thinking_timer()
                            if isinstance(payload, dict):
                                status_event = dict(payload)
                            else:
                                status_event = {"type": "status", "content": str(payload or "")}
                            if status_event.get("content"):
                                await _push_stream_event(state, status_event, emit=emit)
                            continue
                        if tag == "event":
                            if isinstance(payload, dict):
                                await _push_stream_event(state, dict(payload), emit=emit)
                            continue
                        if tag == "stream_timing":
                            payload_dict = payload if isinstance(payload, dict) else {}
                            step = str(payload_dict.get("step") or "").strip()
                            if step:
                                stream_timing_events.append(dict(payload_dict))
                                execution_metrics.record_stream_event(
                                    state["session_id"],
                                    str(state.get("_runtime_v2_run_id") or ""),
                                    int(iter_count),
                                    payload_dict,
                                )
                                if step == "transport_breakdown":
                                    transport_values = {}
                                    for key, value in payload_dict.items():
                                        if key in {"step", "model"}:
                                            continue
                                        if isinstance(value, (int, float)) and key != "ms_since_api_start":
                                            transport_values[key] = int(value)
                                    execution_metrics.record_phase(
                                        state["session_id"],
                                        str(state.get("_runtime_v2_run_id") or ""),
                                        int(iter_count),
                                        "network_transport",
                                        transport_values,
                                        total_ms=int(payload_dict.get("trace_elapsed_ms") or payload_dict.get("ms_since_api_start") or 0),
                                    )
                                    # 同一份 transport_breakdown 已随 llm_stream_timing 输出，不再单独记一行。
                            continue
                        if tag == "usage":
                            _cancel_thinking_timer()
                            llm_call_usage = payload
                            usage_timing = dict((payload or {}).get("_timing") or {})
                            # Token/s 以纯生成段（首 token → 末 token 的可见 delta 区间）为分母，排除首 token 等待与网络往返；
                            # 该区间不可测（<=0ms，例如整段内容单次 delta 到达）时回退到全程耗时。
                            tps_window_ms = int(usage_timing.get("token_generation_ms") or 0)
                            if tps_window_ms <= 0:
                                tps_window_ms = int(usage_timing.get("measured_total_ms") or 0)
                            measured_tps = round(
                                int((payload or {}).get("completion_tokens", 0) or 0)
                                / max(0.001, tps_window_ms / 1000.0),
                                1,
                            ) if tps_window_ms > 0 else 0.0
                            execution_metrics.record_usage(
                                state["session_id"],
                                str(state.get("_runtime_v2_run_id") or ""),
                                int(iter_count),
                                dict(payload or {}),
                            )
                            _usage_record_started = time.perf_counter()
                            record_prompt_tokens_for_messages(
                                state["session_id"],
                                llm_messages_to_send,
                                int((payload or {}).get("prompt_tokens", 0) or 0),
                                tools=combined_tools,
                            )
                            stream_usage_record_ms += _timing_ms(_usage_record_started)
                            actual_response_model = str((payload or {}).get("model") or actual_response_model or "").strip()
                            ch = int((payload or {}).get("prompt_cache_hit_tokens", 0) or 0)
                            cm = int((payload or {}).get("prompt_cache_miss_tokens", 0) or 0)
                            if ch + cm > 0:
                                logger.info(
                                    "流式缓存: hit=%s miss=%s 命中率=%.1f%%",
                                    ch, cm, ch / (ch + cm) * 100
                                )
                            if emit:
                                r = emit({
                                    "type": "cache_stats",
                                    "stream": True,
                                    "cache_hit": ch,
                                    "cache_miss": cm,
                                    "hit_rate": round(ch / (ch + cm) * 100, 1) if (ch + cm) > 0 else 0,
                                    "input_tokens": int((payload or {}).get("prompt_tokens", 0) or 0),
                                    "output_tokens": int((payload or {}).get("completion_tokens", 0) or 0),
                                    "threshold": int(iter_context_window),
                                    "tokens_per_sec": measured_tps,
                                    "first_token_wait_ms": int(usage_timing.get("first_token_wait_ms") or 0),
                                    "token_generation_ms": int(usage_timing.get("token_generation_ms") or 0),
                                    "usage_return_ms": int(usage_timing.get("usage_return_ms") or 0),
                                    "model": actual_response_model or iter_model,
                                    "context_token_mode": state.get("_context_token_mode", "hybrid"),
                                })
                                await r
                                await asyncio.sleep(0)
                            continue
                        if tag == "finish" and isinstance(payload, dict):
                            _cancel_thinking_timer()
                            actual_response_model = str(payload.get("model") or actual_response_model or "").strip()
                            llm_call_finish = {
                                "finish_reason": payload.get("finish_reason"),
                                "stop_reason": payload.get("stop_reason"),
                                "model": actual_response_model or None,
                            }
                            continue
                        if tag == "turn":
                            _cancel_thinking_timer()
                            turn = payload
                            continue
                        if tag == "tool_call_delta" and payload:
                            _tool_batch_completed_at = state.pop("_tool_batch_completed_at", None)
                            if _tool_batch_completed_at is not None:
                                logger.info(
                                    "tool_to_next_llm_first_delta_timing session=%s react_iter=%s total=%sms delta_type=tool_call",
                                    state["session_id"],
                                    int(iter_count),
                                    _timing_ms(float(_tool_batch_completed_at)),
                                )
                            tool_delta_seq += 1
                            # 取消定时器
                            _cancel_thinking_timer()
                            payload_dict = payload if isinstance(payload, dict) else {}
                            tool_delta_id = str(payload_dict.get("id", "") or "").strip()
                            if tool_delta_id and tool_delta_id not in seen_tool_call_ids:
                                seen_tool_call_ids.add(tool_delta_id)
                                early_tool_detected = True
                            _maybe_start_closed_tool_call(payload_dict)
                            if emit:
                                r = emit(
                                    {
                                        "type": "tool_call_delta",
                                        "ephemeral": True,
                                        "stream_seq": llm_stream_seq,
                                        "delta_seq": tool_delta_seq,
                                        "react_iter": iter_count,
                                        "index": payload_dict.get("index", 0),
                                        "id": payload_dict.get("id", ""),
                                        "name_delta": payload_dict.get("name_delta", ""),
                                        "arguments_delta": payload_dict.get("arguments_delta", ""),
                                    }
                                )
                                if inspect.isawaitable(r):
                                    await r
                                await asyncio.sleep(0)
                            streamed_this_call = True
                            continue
                        if tag == "reasoning" and payload:
                            _tool_batch_completed_at = state.pop("_tool_batch_completed_at", None)
                            if _tool_batch_completed_at is not None:
                                logger.info(
                                    "tool_to_next_llm_first_delta_timing session=%s react_iter=%s total=%sms delta_type=reasoning",
                                    state["session_id"],
                                    int(iter_count),
                                    _timing_ms(float(_tool_batch_completed_at)),
                                )
                            streamed_reasoning_parts.append(str(payload))
                            llm_delta_seq += 1
                            # 启动/重置定时器
                            _reset_thinking_timer()
                            r = emit(
                                {
                                    "type": "llm_reasoning_delta",
                                    "delta": payload,
                                    "react_iter": iter_count,
                                    "stream_seq": llm_stream_seq,
                                    "delta_seq": llm_delta_seq,
                                    "ephemeral": True,
                                }
                            )
                            if inspect.isawaitable(r):
                                await r
                            await asyncio.sleep(0)
                            streamed_this_call = True
                        elif tag == "content" and payload:
                            _tool_batch_completed_at = state.pop("_tool_batch_completed_at", None)
                            if _tool_batch_completed_at is not None:
                                logger.info(
                                    "tool_to_next_llm_first_delta_timing session=%s react_iter=%s total=%sms delta_type=content",
                                    state["session_id"],
                                    int(iter_count),
                                    _timing_ms(float(_tool_batch_completed_at)),
                                )
                            streamed_response_parts.append(str(payload))
                            llm_delta_seq += 1
                            # 启动/重置定时器
                            _reset_thinking_timer()
                            r = emit(
                                {
                                    "type": "llm_response_delta",
                                    "delta": payload,
                                    "react_iter": iter_count,
                                    "stream_seq": llm_stream_seq,
                                    "delta_seq": llm_delta_seq,
                                    "ephemeral": True,
                                }
                            )
                            if inspect.isawaitable(r):
                                await r
                            await asyncio.sleep(0)
                            streamed_this_call = True
                except asyncio.CancelledError:
                    stream_abort_event.set()
                    raise
                finally:
                    for pending_waiter in (
                        queue_get_task,
                        steer_wait_task,
                        steer_fallback_task,
                    ):
                        if pending_waiter is not None and not pending_waiter.done():
                            pending_waiter.cancel()
                    if steer_control is not None and steer_signal is not None:
                        steer_control.unsubscribe_abort(stream_loop, steer_signal)
                    # 取消定时器
                    _cancel_thinking_timer()
                    try:
                        if steer_interrupted_this_call or stream_abort_event.is_set():
                            stream_abort_event.set()
                            stream_task.add_done_callback(_discard_task_result)
                            stream_task.cancel()
                            worker_stopped = await asyncio.shield(
                                asyncio.to_thread(
                                    stream_worker_done_event.wait,
                                    STREAM_WORKER_ABORT_TIMEOUT_SEC,
                                )
                            )
                            if not worker_stopped:
                                logger.warning(
                                    "stream worker did not stop within %.1fs after abort; "
                                    "detaching it so the run can reach a terminal state "
                                    "session=%s react_iter=%s",
                                    STREAM_WORKER_ABORT_TIMEOUT_SEC,
                                    state.get("session_id"),
                                    int(iter_count),
                                )
                        else:
                            await stream_task
                    except Exception:
                        pass
                    _set_model_switch_status_callback(iter_client, None)
                    _set_fallback_adopted_callback(iter_client, None)
                    state["_last_model_worker_done_perf"] = worker_timing.get("completed_at", time.perf_counter())
                    local_request_timing = local_request_trace.snapshot()
                    execution_metrics.record_request(
                        state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                        local_request_timing=local_request_timing,
                    )
                    logger.info("local_request_timing %s", json.dumps(local_request_timing, separators=(",", ":")))
                    _llm_stream_timing_log(
                        state["session_id"],
                        int(iter_count),
                        actual_response_model or iter_model,
                        stream_timing_events,
                    )
                    _stream_steps = {
                        str(item.get("step") or ""): int(item.get("ms_since_api_start") or 0)
                        for item in stream_timing_events
                        if isinstance(item, dict) and item.get("step")
                    }
                    _request_start_ms = int(_stream_steps.get("request_start", 0))
                    _stream_created_ms = int(_stream_steps.get("stream_created", _request_start_ms))
                    _first_delta_ms = int(_stream_steps.get("first_delta", _stream_created_ms))
                    _stream_end_ms = int(_stream_steps.get("stream_exhausted", _stream_steps.get("turn_ready", _first_delta_ms)))
                    _first_chunk_ms = int(_stream_steps.get("first_chunk", _stream_created_ms))
                    _usage_chunk_ms = int(_stream_steps.get("usage_chunk", _stream_end_ms))
                    _transport_breakdown = next((item for item in stream_timing_events if item.get("step") == "transport_breakdown"), {})
                    _transport_final = next((item for item in stream_timing_events if item.get("step") == "transport_final"), {})
                    _metrics_run_id = str(state.get("_runtime_v2_run_id") or "")
                    _api_send_events = {"request_start_to_stream_created": max(0, _stream_created_ms - _request_start_ms)}
                    for _key, _value in _transport_breakdown.items():
                        if _key.endswith("_ms") and _key not in {"ms_since_api_start", "trace_elapsed_ms"}:
                            _api_send_events[_key] = int(_value or 0)
                    execution_metrics.record_phase(
                        state["session_id"], _metrics_run_id, int(iter_count), "api_send",
                        _api_send_events,
                        total_ms=max(0, _stream_created_ms - _request_start_ms),
                    )
                    execution_metrics.record_phase(
                        state["session_id"], _metrics_run_id, int(iter_count), "first_token",
                        {
                            "stream_created_to_first_chunk": max(0, _first_chunk_ms - _stream_created_ms),
                            "first_chunk_to_first_delta": max(0, _first_delta_ms - _first_chunk_ms),
                        },
                        total_ms=max(0, _first_delta_ms - _stream_created_ms),
                    )
                    execution_metrics.record_phase(
                        state["session_id"], _metrics_run_id, int(iter_count), "llm_output",
                        {
                            "first_delta_to_usage": max(0, _usage_chunk_ms - _first_delta_ms),
                            "usage_to_stream_end": max(0, _stream_end_ms - _usage_chunk_ms),
                        },
                        total_ms=max(0, _stream_end_ms - _first_delta_ms),
                    )
                    execution_metrics.record_request(
                        state["session_id"], _metrics_run_id, int(iter_count),
                        network={
                            "request_bytes": int(_transport_final.get("request_bytes") or _transport_breakdown.get("request_bytes") or 0),
                            "response_content_length": int(_transport_final.get("response_content_length") or 0),
                            "response_payload_bytes_estimated": int(_transport_final.get("response_payload_bytes_estimated") or 0),
                            "request_to_first_token_ms": max(0, _first_delta_ms - _request_start_ms),
                            "transport_elapsed_ms": int(_transport_final.get("trace_elapsed_ms") or _transport_breakdown.get("trace_elapsed_ms") or 0),
                        },
                    )
                    _worker_completed_at = worker_timing.get("completed_at")
                    _consumer_tail_ms = (
                        _timing_ms(_worker_completed_at) if _worker_completed_at is not None else 0
                    )
                    _bridge_timings = (state.get("_stream_bridge_timings") or {}).get(int(iter_count)) or {}
                    _event_bridge = state.get("_stream_event_bridge")
                    _delivery_snapshot = (
                        _event_bridge.snapshot(int(iter_count))
                        if isinstance(_event_bridge, StreamEventBridge) else {}
                    )
                    _consumer_timings = {
                        "worker_done_to_consumed_ms": _consumer_tail_ms,
                        "usage_record_ms": stream_usage_record_ms,
                        "steer_probe_total_ms": stream_steer_poller.total_ms,
                        "steer_probe_max_ms": stream_steer_poller.max_ms,
                        "steer_probes": stream_steer_poller.probes,
                        "bridge_emit_total_ms": int(_bridge_timings.get("total_ms") or 0),
                        "bridge_emit_max_ms": int(_bridge_timings.get("max_ms") or 0),
                        "bridge_emit_calls": int(_bridge_timings.get("calls") or 0),
                        "bridge_queued_deltas": int(isinstance(_event_bridge, StreamEventBridge)),
                        "bridge_pending_events": int(_delivery_snapshot.get("pending_events") or 0),
                    }
                    execution_metrics.record_phase(
                        state["session_id"], _metrics_run_id, int(iter_count),
                        "llm_local_consumer", _consumer_timings, total_ms=_consumer_tail_ms,
                    )
                    logger.info(
                        "llm_local_consumer_timing session=%s react_iter=%s worker_done_to_consumed_ms=%d usage_record_ms=%d steer_probe_total_ms=%d steer_probe_max_ms=%d steer_probes=%d bridge_emit_total_ms=%d bridge_emit_max_ms=%d bridge_emit_calls=%d bridge_queued_deltas=%d bridge_pending_events=%d",
                        state["session_id"], int(iter_count), _consumer_tail_ms,
                        stream_usage_record_ms, stream_steer_poller.total_ms,
                        stream_steer_poller.max_ms, stream_steer_poller.probes,
                        _consumer_timings["bridge_emit_total_ms"], _consumer_timings["bridge_emit_max_ms"],
                        _consumer_timings["bridge_emit_calls"],
                        _consumer_timings["bridge_queued_deltas"], _consumer_timings["bridge_pending_events"],
                    )
                    logger.info(
                        "llm_result_consumed session=%s react_iter=%s model=%s",
                        state["session_id"],
                        int(iter_count),
                        actual_response_model or iter_model,
                    )
                    state["_runtime_stage"] = "react"
                if steer_interrupted_this_call:
                    for _idx, _task in list(early_tool_tasks.items()):
                        if not _task.done():
                            _tc = _early_tool_call_from_acc(_idx)
                            _name = str((_tc or {}).get("name") or "")
                            _policy = _tool_steer_policy(_name, tool_registry.resolve(_name))
                            _scope = early_tool_scopes.get(_idx)
                            if await _handoff_background_scope(state, emit, _scope):
                                _task.add_done_callback(_discard_task_result)
                                _task.cancel()
                                await asyncio.wait({_task}, timeout=5)
                                continue
                            if _policy["interruptibility"] == "non_interruptible":
                                await _task
                            else:
                                _task.cancel()
                                _task.add_done_callback(_discard_task_result)
                                await asyncio.wait({_task}, timeout=5)
                    partial_reasoning = "".join(streamed_reasoning_parts).strip()
                    partial_response = "".join(streamed_response_parts)
                    completed_early_tool_calls: List[Dict[str, Any]] = []
                    completed_early_tool_results: List[Dict[str, Any]] = []
                    for _idx in sorted(early_tool_tasks.keys()):
                        _res = early_tool_results.get(_idx)
                        _tc = _early_tool_call_from_acc(_idx)
                        if _tc and not isinstance(_res, dict):
                            from runtime_v2.execution_journal import background_job_receipt, interrupted_tool_text
                            _records = _execution_recovery_snapshot(state["session_id"])["execution_records"]
                            _record = next((row for row in _records if row.get("tool_call_id") == _tc["id"]), None)
                            _moved = background_tools.is_backgrounded(
                                str(state.get("session_id") or ""), str(_tc.get("id") or ""))
                            _job_id = (state.get("_steer_job_ids") or {}).get(_tc["id"])
                            _text = (background_job_receipt(_job_id) if _job_id else
                                     interrupted_tool_text(_record, background=_moved))
                            _res = {"type": "tool", "tool_id": _tc["id"], "tool_name": _tc["name"],
                                    "tool_args": _tc["args"], "tool_call_index": _idx, "result": _text,
                                    "tool_detail_ui": _text, "tool_detail_llm": _text,
                                    "execution_status": "completed" if _job_id else "background" if _moved else "interrupted",
                                    "background_job_id": _job_id,
                                    "background_execution": _moved}
                        if isinstance(_res, dict) and _res.get("type") == "tool" and _tc:
                            completed_early_tool_calls.append(_tc)
                            completed_early_tool_results.append(_res)
                    steer_checkpoint_ok = True
                    if partial_reasoning or partial_response.strip() or completed_early_tool_calls:
                        try:
                            if partial_reasoning:
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "llm_reasoning",
                                        "content": partial_reasoning,
                                        "execution_status": "interrupted",
                                        "react_iter": int(iter_count),
                                    },
                                    emit=emit,
                                )
                                await _prune_stream_ephemeral(emit,
                                    state["session_id"],
                                    types={"llm_reasoning_delta"},
                                    react_iter=int(iter_count),
                                )
                            if partial_response.strip():
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "llm_response",
                                        "content": partial_response,
                                        "execution_status": "interrupted",
                                        "react_iter": int(iter_count),
                                    },
                                    emit=emit,
                                )
                                await _prune_stream_ephemeral(emit,
                                    state["session_id"],
                                    types={"llm_response_delta"},
                                    react_iter=int(iter_count),
                                )
                            partial_msg = AssistantMessage(
                                content=partial_response if partial_response is not None else "",
                                tool_calls=completed_early_tool_calls or None,
                                metadata={"is_assistant_response": True},
                                additional_kwargs=build_assistant_additional_kwargs(partial_reasoning),
                            )
                            llm_history.append(partial_msg)
                            work_messages.append(partial_msg)
                            state["llm_history"] = llm_history
                            state["work_messages"] = work_messages
                            state["dialogue"] = derive_dialogue_from_assistant_history(llm_history)
                            _persist_state_with_model_append(state, partial_msg)
                            for _res in completed_early_tool_results:
                                _ui_msg = ToolMessage(content=_res["tool_detail_ui"], tool_call_id=_res["tool_id"])
                                _llm_msg = ToolMessage(content=_res["tool_detail_llm"], tool_call_id=_res["tool_id"])
                                work_messages.append(_ui_msg)
                                llm_history.append(_llm_msg)
                                _runtime_v2_append_model_message(state, _llm_msg)
                                if not _res.get("_sse_emitted"):
                                    await _emit_tool_call_sse(emit, _res, iter_count, state)
                                    _res["_sse_emitted"] = True
                            state["llm_history"] = llm_history
                            state["work_messages"] = work_messages
                            state["dialogue"] = derive_dialogue_from_assistant_history(llm_history)
                        except Exception:
                            steer_checkpoint_ok = False
                            logger.debug("failed to preserve steer partial assistant output", exc_info=True)
                    # Commit the checkpoint before clearing transient buffers.
                    await _emit_steer_abort_event(
                        state,
                        emit,
                        "llm_stream",
                        checkpoint_ok=steer_checkpoint_ok,
                        cleanup_scope="drafts_only" if steer_checkpoint_ok else "none",
                    )
                    _append_execution_progress_note(state, "用户追问")
                    if await _consume_steer_messages(state, emit=emit, modes={"interrupt"}):
                        _reset_steer_control(state)
                        llm_history = list(state["llm_history"])
                        work_messages = list(state["work_messages"])
                        final_result_retries = 0
                        state["final_result_retries"] = 0
                        state["empty_final_retries"] = 0
                        # The interrupted request may have used the last slot.
                        max_react_iter = max(max_react_iter, iter_count + 1)
                        continue
                    _reset_steer_control(state)
                if stream_error is not None:
                    # A fallback request must know the received progress. An
                    # early executed call is reconciled below instead of retried.
                    if not early_tool_tasks:
                        _partial_response = "".join(streamed_response_parts)
                        _partial_reasoning = "".join(streamed_reasoning_parts)
                        if _partial_response and not early_tool_acc:
                            from runtime_v2.execution_journal import merge_continuation
                            state["_output_continuation"] = merge_continuation(
                                str(state.get("_output_continuation") or ""), _partial_response)
                        if _partial_response or _partial_reasoning:
                            _partial_message = AssistantMessage(content=_partial_response,
                                metadata={"interrupted": True},
                                additional_kwargs=build_assistant_additional_kwargs(_partial_reasoning))
                            llm_history.append(_partial_message)
                            work_messages.append(_partial_message)
                            _persist_state_with_model_append(state, _partial_message)
                            for _kind, _text in (("llm_response", _partial_response), ("llm_reasoning", _partial_reasoning)):
                                if _text:
                                    await _push_stream_event(state, {"type": _kind, "content": _text,
                                        "react_iter": int(iter_count), "execution_status": "interrupted"}, emit=emit)
                            _notice = SystemMessage(content="[上一请求连接中断，已保留收到的内容。接着未完成的回复继续；参数草稿未执行，已开始的工具不得重复执行。]")
                            if _partial_reasoning:
                                _notice.content += "\n已收到的思考进度：" + _partial_reasoning
                            llm_history.append(_notice)
                            work_messages.append(_notice)
                            _persist_state_with_model_append(state, _notice)
                            llm_messages_to_send = strip_reasoning_for_api_request(
                                list(llm_messages_to_send) + [_partial_message, _notice])
                        state["llm_history"], state["work_messages"] = llm_history, work_messages
                        await _push_stream_event(state, {"type": "llm_stream_aborted", "ephemeral": True,
                            "reason": "transport_error", "react_iter": int(iter_count),
                            "stream_seq": llm_stream_seq, "cleanup_scope": "none"}, emit=emit)
                        _progress_start = len(llm_history)
                        _append_execution_progress_note(state, "模型流连接中断")
                        llm_history = list(state["llm_history"])
                        work_messages = list(state["work_messages"])
                        llm_messages_to_send = strip_reasoning_for_api_request(
                            list(llm_messages_to_send) + llm_history[_progress_start:])
                        if state.get("_output_continuation"):
                            _checkpoint_output_continuation(state)
                        llm_stream_seq += 1
                        state["_active_stream_seq"] = llm_stream_seq
                    logger.warning("流式输出失败，降级为整段响应: %s", stream_error)
                    turn = None
                    streamed_this_call = False
                elif turn is None:
                    logger.warning("流式未完成（无 turn），降级为整段响应")
                    streamed_this_call = False

            if turn is None and early_tool_tasks:
                _network_recovered_calls = [
                    _tc
                    for _idx in sorted(early_tool_tasks)
                    if (_tc := _early_tool_call_from_acc(_idx)) is not None
                ]
                if _network_recovered_calls:
                    # Never reissue an LLM request after a complete side-effecting
                    # call may already have started. Continue from the append-only
                    # streamed calls and their actual results instead.
                    turn = AssistantTurn(
                        content="".join(streamed_response_parts),
                        tool_calls=_network_recovered_calls,
                        reasoning_content="".join(streamed_reasoning_parts).strip() or None,
                    )
                    stream_error = None
                    streamed_this_call = True
                    llm_call_finish = {
                        "finish_reason": "recovered_closed_tool_calls",
                        "stop_reason": None,
                        "model": actual_response_model or None,
                    }
                    await _prune_stream_ephemeral(emit,
                        state["session_id"],
                        types={"tool_pending", "tool_call_delta", "tool_command_delta"},
                        react_iter=int(iter_count),
                    )
                    await _push_stream_event(
                        state,
                        {
                            "type": "llm_stream_aborted",
                            "reason": "transport_after_closed_tool_call",
                            "react_iter": int(iter_count),
                            "stream_seq": llm_stream_seq,
                            "ephemeral": True,
                        },
                        emit=emit,
                    )

            if turn is None:
                model_switch_status_events: List[Dict[str, Any]] = []
                def _collect_model_switch_status(ev: Dict[str, Any]) -> None:
                    if not _should_suppress_model_switch_status(state, ev):
                        model_switch_status_events.append(dict(ev))

                _set_model_switch_status_callback(
                    iter_client,
                    _collect_model_switch_status,
                )
                model_profile_bound_events: List[Dict[str, Any]] = []
                def _collect_fallback_adopted(sid: str, profile_id: str, model: str) -> None:
                    model_profile_bound_events.append(
                        _model_profile_bound_event(sid, profile_id, model)
                    )

                _set_fallback_adopted_callback(
                    iter_client,
                    _collect_fallback_adopted,
                )
                try:
                    if stream_error is not None:
                        stream_error_code = _classify_api_error(stream_error).get("code")
                        if stream_error_code in {"NET", "CTX"}:
                            # Do not immediately duplicate a failed streaming
                            # request through the non-streaming fallback.
                            # Bounded reconnect/context-recovery paths own the
                            # retry and live-row cleanup.
                            raise stream_error
                    t_llm_fallback_start = time.monotonic()
                    # Buffered/non-streaming policy and stream fallback use the
                    # same request pool and HTTP observer. A fallback retains
                    # the first actual send if a stream attempt already sent.
                    if local_request_trace is None:
                        local_request_trace = new_request_trace(
                            state, int(iter_count), _req_wall_start, previous_trace=previous_request_trace)
                        previous_request_trace = local_request_trace
                    completion_worker_timing = {}
                    def _run_completion_worker_logged(_request_trace=local_request_trace,
                                                      _worker_timing=completion_worker_timing):
                        try:
                            with request_timing_scope(_request_trace):
                                return chat_completion(
                                    iter_client,
                                    iter_model,
                                    llm_messages_to_send,
                                    tools=combined_tools,
                                    temperature=EXECUTOR_TEMPERATURE,
                                    max_tokens=iter_max_output_tokens,
                                    extra_body=EXECUTOR_EXTRA_BODY,
                                    parallel_tool_calls=True,
                                    reasoning_effort=EXECUTOR_REASONING_EFFORT,
                                    request_context=transport_request_context,
                                )
                        finally:
                            _worker_timing["completed_at"] = time.perf_counter()
                    try:
                        api_resp = await _await_steerable(
                            state,
                            run_model_request(iter_client, _run_completion_worker_logged, trace=local_request_trace),
                            emit,
                            "llm_request",
                        )
                    finally:
                        if "completed_at" in completion_worker_timing:
                            state["_last_model_worker_done_perf"] = completion_worker_timing["completed_at"]
                        local_request_timing = local_request_trace.snapshot()
                        execution_metrics.record_request(
                            state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                            local_request_timing=local_request_timing,
                        )
                        logger.info("local_request_timing %s", json.dumps(local_request_timing, separators=(",", ":")))
                    choice0 = api_resp.choices[0]
                    actual_response_model = str(getattr(api_resp, "model", None) or actual_response_model or "").strip()
                    turn = parse_assistant_message(choice0.message, tools=combined_tools)
                    execution_metrics.record_request(
                        state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                        status="completed",
                        duration_ms=int(max(0.0, (time.monotonic() - t_llm_fallback_start) * 1000.0)),
                    )
                    llm_call_finish = {
                        "finish_reason": getattr(choice0, "finish_reason", None),
                        "stop_reason": getattr(choice0, "stop_reason", None),
                        "model": actual_response_model or None,
                    }
                    if emit:
                        for _switch_ev in model_switch_status_events:
                            await _push_stream_event(state, _switch_ev, emit=emit)
                        model_switch_status_events.clear()
                        for _bound_ev in model_profile_bound_events:
                            await _push_stream_event(state, _bound_ev, emit=emit)
                        model_profile_bound_events.clear()
                    u = getattr(api_resp, "usage", None)
                    if u is not None and not llm_call_usage:
                        llm_call_usage = extract_usage_dict(u)
                        execution_metrics.record_usage(
                            state["session_id"],
                            str(state.get("_runtime_v2_run_id") or ""),
                            int(iter_count),
                            dict(llm_call_usage or {}),
                        )
                        record_prompt_tokens_for_messages(
                            state["session_id"],
                            llm_messages_to_send,
                            int((llm_call_usage or {}).get("prompt_tokens", 0) or 0),
                            tools=combined_tools,
                        )
                        ch = llm_call_usage.get("prompt_cache_hit_tokens", 0)
                        cm = llm_call_usage.get("prompt_cache_miss_tokens", 0)
                        if ch + cm > 0:
                            logger.info(
                                "非流式缓存: hit=%s miss=%s 命中率=%.1f%%",
                                ch, cm, ch / (ch + cm) * 100
                            )
                        if emit:
                            await _push_stream_event(
                                state,
                                {
                                    "type": "cache_stats",
                                    "stream": False,
                                    "cache_hit": ch,
                                    "cache_miss": cm,
                                    "hit_rate": round(ch / (ch + cm) * 100, 1) if (ch + cm) > 0 else 0,
                                    "input_tokens": llm_call_usage.get("prompt_tokens", 0),
                                    "output_tokens": llm_call_usage.get("completion_tokens", 0),
                                    "threshold": int(iter_context_window),
                                    "tokens_per_sec": round(llm_call_usage.get("completion_tokens", 0) / max(0.001, time.monotonic() - t_llm_fallback_start), 1),
                                    "model": actual_response_model or iter_model,
                                    "context_token_mode": state.get("_context_token_mode", "hybrid"),
                                },
                                emit=emit,
                            )
                except _SteerRestartRequested:
                    raise
                except Exception as _llm_exc:
                    if emit:
                        for _switch_ev in model_switch_status_events:
                            await _push_stream_event(state, _switch_ev, emit=emit)
                        model_switch_status_events.clear()
                        for _bound_ev in model_profile_bound_events:
                            await _push_stream_event(state, _bound_ev, emit=emit)
                        model_profile_bound_events.clear()
                    _cls = _classify_api_error(_llm_exc)
                    # detail 展示完整原因链（如 RuntimeError: all model
                    # candidates ... <- PermissionDeniedError: 403 …），
                    # 避免只看得到被包装后的笼统错误。
                    _err_detail = _format_exception_chain(_llm_exc)
                    logger.error("LLM 调用失败 [iter %s] %s %s: %s", iter_count, _cls["code"], _cls["title"], _err_detail)
                    if _cls.get("code") == "CTX":
                        if (
                            context_limit_recovery_attempts
                            < CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES
                        ):
                            clear_latest_failure = getattr(
                                iter_client,
                                "clear_latest_request_scope_failure",
                                None,
                            )
                            if callable(clear_latest_failure):
                                clear_latest_failure()
                            context_limit_recovery_attempts += 1
                            context_limit_recovery_pending = True
                            context_limit_reported_window = max(
                                0,
                                int(_cls.get("context_window") or 0),
                            )
                            context_limit_last_error_detail = _err_detail
                            logger.warning(
                                "模型报告上下文超限，进入压缩恢复 %s/%s：reported_window=%s",
                                context_limit_recovery_attempts,
                                CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES,
                                context_limit_reported_window or "unknown",
                            )
                            if emit:
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "llm_stream_aborted",
                                        "reason": "context_window_exceeded",
                                        "react_iter": int(iter_count),
                                        "stream_seq": llm_stream_seq,
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "status",
                                        "content": (
                                            "模型报告已达到最大上下文窗口，正在进入压缩流程"
                                            f"（第 {context_limit_recovery_attempts} 次恢复）…"
                                        ),
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                            iter_count = max(0, iter_count - 1)
                            state["_current_react_iter"] = int(iter_count)
                            continue
                        logger.error(
                            "模型上下文超限恢复达到次数上限：%s",
                            CONTEXT_EMERGENCY_SHRINK_MAX_RETRIES,
                        )
                    if _cls.get("code") == "NET":
                        local_network_offline = isinstance(_llm_exc, LocalNetworkUnavailableError)
                        if not local_network_offline:
                            local_network_offline = not await asyncio.to_thread(machine_network_available)
                        # DNS 是独立的一层：WinINet 与 TCP 都正常时它仍可能整体失效，
                        # 此时任何候选都连不上，必须和断网一样沉睡等待。
                        dns_unavailable = isinstance(_llm_exc, LocalDnsUnavailableError)
                        if not dns_unavailable and is_dns_resolution_error(_llm_exc):
                            dns_unavailable = not await asyncio.to_thread(local_dns_available)
                        if dns_unavailable:
                            local_network_offline = True
                            logger.warning(
                                "本机 DNS 解析不可用，暂停模型调用并等待恢复: error=%s",
                                _redact_runtime_log_text(_llm_exc),
                            )
                        if local_network_offline:
                            if emit:
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "llm_stream_aborted",
                                        "reason": "local_network_offline",
                                        "react_iter": int(iter_count),
                                        "stream_seq": llm_stream_seq,
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "status",
                                        "content": "检测到本机网络已断开，Agent 进入沉睡状态并等待网络恢复…",
                                        "network_waiting": True,
                                        "local_network_offline": True,
                                        "dns_unavailable": dns_unavailable,
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                            if not await _wait_for_local_network_recovery(
                                state,
                                emit,
                                poll_seconds=LOCAL_NETWORK_POLL_SECONDS,
                                require_dns=dns_unavailable,
                            ):
                                final_content = _interrupt_terminal_text(state["session_id"])
                                break
                            state.pop("_network_reconnect_attempts", None)
                            iter_count = max(0, iter_count - 1)
                            state["_current_react_iter"] = int(iter_count)
                            continue
                        attempt = int(state.get("_network_reconnect_attempts", 0) or 0) + 1
                        state["_network_reconnect_attempts"] = attempt
                        if attempt <= NETWORK_RECONNECT_MAX_ATTEMPTS:
                            delay = min(30.0, 2.0 * (2 ** min(attempt - 1, 4)))
                            if emit:
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "llm_stream_aborted",
                                        "reason": "network_reconnect",
                                        "react_iter": int(iter_count),
                                        "stream_seq": llm_stream_seq,
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                                await _push_stream_event(
                                    state,
                                    {
                                        "type": "status",
                                        "content": f"网络连接失败，正在重连（第 {attempt} 次，{delay:g}s 后重试）...",
                                        "ephemeral": True,
                                    },
                                    emit=emit,
                                )
                            if not await _await_retry_delay_or_interrupt(state, emit, delay):
                                final_content = _interrupt_terminal_text(state["session_id"])
                                await _push_stream_event(
                                    state,
                                    {"type": "status", "content": final_content.rstrip("。")},
                                    emit=emit,
                                )
                                break
                            iter_count = max(0, iter_count - 1)
                            state["_current_react_iter"] = int(iter_count)
                            continue
                    state.pop("_network_reconnect_attempts", None)
                    if emit:
                        import json as _json
                        _err_data = {"c": _cls["code"], "t": _cls["title"], "m": _cls["msg"], "s": _cls["solution"], "d": _err_detail, "retry": int(_cls.get("retry") or 0)}
                        await _push_stream_event(
                            state,
                            {"type": "error", "content": "__ERR_CARD__" + _json.dumps(_err_data, ensure_ascii=False)},
                            emit=emit,
                        )
                    final_content = f"LLM 调用失败 [{_cls['code']}] {_cls['title']}：{_cls['msg']}\n{_cls['solution']}"
                    state["_run_error"] = _err_detail
                    break
                finally:
                    _set_model_switch_status_callback(iter_client, None)
                    _set_fallback_adopted_callback(iter_client, None)
            state.pop("_network_reconnect_attempts", None)
            context_limit_recovery_attempts = 0
            context_limit_recovery_pending = False
            context_limit_reported_window = 0
            context_limit_last_error_detail = ""
            # 正文与思考严格分源；日志只记录指纹，正文由会话事件承载
            response_text = turn.content or ""
            reasoning_text = (turn.reasoning_content or "").strip()
            if log_safety.payload_enabled():
                if reasoning_text:
                    logger.info(
                        "LLM Reasoning (iter %s): %s",
                        iter_count,
                        truncate_head_tail(reasoning_text, LOG_TRUNCATE_KEEP_CHARS),
                    )
                logger.info(
                    "LLM Response (iter %s): %s",
                    iter_count,
                    truncate_head_tail(response_text, LOG_TRUNCATE_KEEP_CHARS)
                    if response_text.strip() else "(无正文)",
                )
            logger.info(
                "llm_turn iter=%s finish=%s content=%s reasoning=%s tool_calls=%s",
                iter_count,
                (llm_call_finish.get("finish_reason") or "-"),
                log_safety.digest(response_text),
                log_safety.digest(reasoning_text),
                _tool_call_names(turn.tool_calls) or "-",
            )

            # 推送给前端：流式时已在 delta 中展示；非流式仍发整段事件（与持久化一致）
            finish_reason_norm = str(llm_call_finish.get("finish_reason") or "").strip().lower()
            stop_reason_norm = str(llm_call_finish.get("stop_reason") or "").strip().lower()
            output_truncated = (
                finish_reason_norm in {"length", "max_tokens", "max_output_tokens"}
                or stop_reason_norm in {"length", "max_tokens", "max_output_tokens"}
            )
            length_continuation_exhausted = False
            length_retry = 0
            max_length_retries = max(0, int(os.getenv("OUTPUT_LENGTH_RETRY_MAX", "2")))
            if output_truncated:
                from runtime_v2.execution_journal import register_output_continuation
                if api_resp is not None and not early_tool_acc:
                    from runtime_v2.execution_journal import response_tool_drafts
                    for draft in response_tool_drafts(api_resp):
                        await _push_stream_event(state, {**draft, "react_iter": int(iter_count),
                            "stream_seq": llm_stream_seq}, emit=emit)
                length_retry, may_continue = register_output_continuation(
                    state, response_text, tool_drafts=bool(turn.tool_calls or early_tool_acc),
                    max_extra_requests=max_length_retries)
                length_continuation_exhausted = not may_continue
                _checkpoint_output_continuation(state)
                logger.info("output_continuation session=%s attempt=%s max=%s tool_drafts=%s",
                            state["session_id"], length_retry, max_length_retries,
                            bool(turn.tool_calls or early_tool_acc))
            else:
                if state.pop("_output_length_retries", None) is not None:
                    _checkpoint_output_continuation(state, status="completed")
            recovered_truncated_tool_calls: List[Dict[str, Any]] = []
            if output_truncated and early_tool_tasks:
                for _idx in sorted(early_tool_tasks):
                    _closed_call = _early_tool_call_from_acc(_idx)
                    if _closed_call is not None:
                        recovered_truncated_tool_calls.append(_closed_call)
                if recovered_truncated_tool_calls:
                    # The assistant turn may have been truncated after one or
                    # more independently complete calls. Keep those calls and
                    # their real results in history. Retain drafts separately
                    # so the next request cannot execute incomplete parameters.
                    turn.tool_calls = recovered_truncated_tool_calls
                    output_truncated = False
                    await _prune_stream_ephemeral(emit,
                        state["session_id"],
                        types={"tool_pending", "tool_call_delta", "tool_command_delta"},
                        react_iter=int(iter_count),
                    )
                    await _push_stream_event(
                        state,
                        {
                            "type": "llm_stream_aborted",
                            "reason": "truncated_after_closed_tool_call",
                            "react_iter": int(iter_count),
                            "stream_seq": llm_stream_seq,
                            "ephemeral": True,
                        },
                        emit=emit,
                    )
                    await _push_stream_event(
                        state,
                        {
                            "type": "status",
                            "content": "模型输出在完整工具调用后达到长度上限；完整调用和参数草稿均已保留，草稿未执行。",
                            "ephemeral": True,
                        },
                        emit=emit,
                    )
            if output_truncated:
                _fragment = AssistantMessage(content=response_text,
                    metadata={"interrupted": True}, additional_kwargs=build_assistant_additional_kwargs(reasoning_text))
                if response_text or reasoning_text:
                    llm_history.append(_fragment)
                    work_messages.append(_fragment)
                    _persist_state_with_model_append(state, _fragment)
                    for _kind, _text in (("llm_reasoning", reasoning_text), ("llm_response", response_text)):
                        if _text:
                            await _push_stream_event(state, {"type": _kind, "content": _text,
                                "react_iter": int(iter_count), "execution_status": "interrupted"}, emit=emit)
                _has_tool_drafts = bool(turn.tool_calls or early_tool_acc)
                state["llm_history"], state["work_messages"] = llm_history, work_messages
                await _push_stream_event(state, {"type": "llm_stream_aborted", "ephemeral": True,
                    "reason": "output_length", "react_iter": int(iter_count), "cleanup_scope": "none"}, emit=emit)
                for _task in list(early_tool_tasks.values()):
                    if not _task.done():
                        _task.add_done_callback(_discard_task_result)
                        _task.cancel()
                _append_execution_progress_note(state, "输出长度上限")
                llm_history = list(state["llm_history"])
                work_messages = list(state["work_messages"])
                if not length_continuation_exhausted:
                    retry_msg = SystemMessage(
                        content=(
                            "[系统通知：上一轮 assistant 输出因为 max_tokens/max_output_tokens 上限被截断，"
                            "收到的内容和参数草稿已保留，但参数草稿未执行。"
                            "正文请从已生成内容后继续，不要重复开头；工具参数不完整时请重新生成该调用，"
                            "不要重复已经执行的调用。如果需要写入长文件，请拆成多个较小的工具调用，"
                            "或先写入较小脚本/片段再继续。]"
                        )
                    )
                    llm_history.append(retry_msg)
                    work_messages.append(retry_msg)
                    _runtime_v2_append_model_message(state, retry_msg)
                    state["llm_history"] = llm_history
                    state["work_messages"] = work_messages
                    _persist_state(state)
                    await _push_stream_event(
                        state,
                        {
                            "type": "status",
                            "content": f"模型输出达到输出 token 上限，已保留生成片段并自动继续（{length_retry}/{max_length_retries}）",
                        },
                        emit=emit,
                    )
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    continue
                _checkpoint_output_continuation(state, status="failed")
                final_content = (
                    str(state.pop("_output_continuation", ""))
                    + "\n\n模型输出仍达到长度上限，自动继续次数已用完。已保留全部收到的片段和工具参数草稿。"
                )
                state["_run_error"] = "模型输出仍达到长度上限，自动继续次数已用完。"
                break

            if _has_invalid_tool_calls(turn.tool_calls):
                # A closed, identifiable streamed call may already have run.
                # Preserve only those calls; otherwise discard this entire
                # malformed turn before it can be executed or persisted.
                started_calls = [
                    call for idx in sorted(early_tool_tasks)
                    if (call := _early_tool_call_from_acc(idx)) is not None
                ]
                if started_calls:
                    turn.tool_calls = started_calls
                    await _prune_stream_ephemeral(emit,
                        state["session_id"],
                        types={"tool_pending", "tool_call_delta", "tool_command_delta"},
                        react_iter=int(iter_count),
                    )
                else:
                    for task in early_tool_tasks.values():
                        if not task.done():
                            task.add_done_callback(_discard_task_result)
                            task.cancel()
                    if streamed_this_call:
                        await _prune_stream_ephemeral(emit,
                            state["session_id"],
                            types={"llm_response_delta", "llm_reasoning_delta", "tool_pending", "tool_call_delta", "tool_command_delta"},
                            react_iter=int(iter_count),
                        )
                        await _push_stream_event(
                            state,
                            {
                                "type": "llm_stream_aborted",
                                "reason": "invalid_tool_call",
                                "react_iter": int(iter_count),
                                "stream_seq": llm_stream_seq,
                                "ephemeral": True,
                            },
                            emit=emit,
                        )
                    if final_result_retries < final_result_retry_max:
                        final_result_retries += 1
                        state["final_result_retries"] = final_result_retries
                        state["empty_final_retries"] = final_result_retries
                        max_react_iter = max(max_react_iter, iter_count + 1)
                        _persist_state(state)
                        await _push_stream_event(
                            state,
                            {
                                "type": "status",
                                "content": f"模型返回缺少名称或 ID 的工具调用，正在重试（{final_result_retries}/{final_result_retry_max}）",
                            },
                            emit=emit,
                        )
                        continue
                    final_content = "模型连续返回缺少名称或 ID 的工具调用，已停止执行。"
                    state["_run_error"] = final_content
                    break

            if emit:
                if streamed_this_call:
                    sid = state["session_id"]
                    if (reasoning_text or "").strip():
                        await _prune_stream_ephemeral(emit,
                            sid,
                            types={"llm_reasoning_delta"},
                            react_iter=int(iter_count),
                        )
                        await _push_stream_event(
                            state,
                            {
                                "type": "llm_reasoning",
                                "content": reasoning_text,
                                "react_iter": int(iter_count),
                                "metadata": {"live_commit": True},
                            },
                            emit=emit,
                        )
                    if (response_text or "").strip():
                        await _prune_stream_ephemeral(emit,
                            sid,
                            types={"llm_response_delta"},
                            react_iter=int(iter_count),
                        )
                        await _push_stream_event(
                            state,
                            {
                                "type": "llm_response",
                                "content": response_text,
                                "react_iter": int(iter_count),
                                "metadata": {"live_commit": True},
                            },
                            emit=emit,
                        )
                else:
                    if (reasoning_text or "").strip():
                        r = emit(
                            {
                                "type": "llm_reasoning",
                                "content": reasoning_text,
                                "react_iter": int(iter_count),
                            }
                        )
                        if inspect.isawaitable(r):
                            await r
                        await asyncio.sleep(0)
                    if (response_text or "").strip():
                        r = emit(
                            {
                                "type": "llm_response",
                                "content": response_text,
                                "react_iter": int(iter_count),
                            }
                        )
                        if inspect.isawaitable(r):
                            await r
                        await asyncio.sleep(0)

            tool_calls_list = recovered_truncated_tool_calls or turn.tool_calls
            if not isinstance(tool_calls_list, list) or len(tool_calls_list) == 0:
                tool_calls_list = None
                for _task in list(early_tool_tasks.values()):
                    if not _task.done():
                        _task.add_done_callback(_discard_task_result)
                        _task.cancel()
            invalid_interactive_batch = bool(
                tool_calls_list
                and any(
                    bool(
                        tool_search.call_descriptor(tool_registry, tc or {})
                        and tool_search.call_descriptor(tool_registry, tc or {}).interactive
                    )
                    for tc in tool_calls_list
                )
                and len(tool_calls_list) != 1
            )
            if invalid_interactive_batch:
                for _task in list(early_tool_tasks.values()):
                    if not _task.done():
                        _task.add_done_callback(_discard_task_result)
                        _task.cancel()
            if tool_calls_list is not None:
                state["_steer_rollback_marker"] = {
                    "llm_len": len(llm_history),
                    "work_len": len(work_messages),
                    "runtime_seq": _runtime_v2_latest_seq(state["session_id"]),
                }
            else:
                state.pop("_steer_rollback_marker", None)

            # 将本步助手输出写入历史（OpenAI 多轮消息链：AssistantMessage，含 tool_calls）
            _ak = build_assistant_additional_kwargs(
                reasoning_text,
                getattr(turn, "reasoning_field", None),
            )
            provider_data = getattr(turn, "provider_data", None)
            if isinstance(provider_data, dict) and provider_data:
                _ak["_myagent_responses"] = dict(provider_data)
            _ai_kw: Dict[str, Any] = {
                "content": response_text if response_text is not None else "",
                "metadata": {"is_assistant_response": True},
                "additional_kwargs": _ak,
            }
            if tool_calls_list is not None:
                _ai_kw["tool_calls"] = tool_calls_list
                if has_task_call(tool_calls_list):
                    _ai_kw["metadata"]["subagent_scope"] = actor_scope(state["session_id"])
                    state["_subagent_summary_scope"] = _ai_kw["metadata"]["subagent_scope"]
            if (response_text or "").strip() or tool_calls_list:
                interim_msg = AssistantMessage(**_ai_kw)
                llm_history.append(interim_msg)
                work_messages.append(interim_msg)
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                _workflow_callbacks().call("capture_dialogue",
                    state,
                    "assistant",
                    response_text,
                    kind="response",
                )
                _capture_tool_review_assistant_context(
                    state,
                    reasoning_text,
                    response_text,
                )
                await run_fact_commit(_persist_state_with_model_append, state, interim_msg)

            # IM opening acknowledgements need the completed assistant-step
            # boundary, not the early tool's execution preview. Keep streaming
            # tool execution fully concurrent; this emits only a lightweight
            # notification after the text and assistant message are committed.
            if tool_calls_list and not invalid_interactive_batch and _normalize_run_source(state.get("_run_source")) == "im":
                await _push_stream_event(state, {
                    "type": "llm_tool_step_committed",
                    "react_iter": int(iter_count),
                    "has_text": bool((response_text or "").strip()),
                    "ephemeral": True,
                }, emit=emit)

            # Checkpoint every completed tool before another tool is awaited.
            # Otherwise a steer between tool calls cannot distinguish a finished
            # result from an unfinished call during rollback.
            checkpointed_tool_result_ids: set[str] = set()

            async def checkpoint_completed_tool_result(res: Any) -> Any:
                if not isinstance(res, dict) or res.get("type") != "tool":
                    return res
                tool_id = str(res.get("tool_id") or "").strip()
                if not tool_id or tool_id in checkpointed_tool_result_ids:
                    return res
                control_result = res.get("_control_result")
                replacement_history = (
                    control_result.get("new_llm_history")
                    if isinstance(control_result, dict)
                    and control_result.get("type") == "compact"
                    else None
                )
                if isinstance(replacement_history, list):
                    llm_history[:] = list(replacement_history)
                tool_msg_ui = ToolMessage(content=res["tool_detail_ui"], tool_call_id=tool_id)
                tool_msg_llm = ToolMessage(content=res["tool_detail_llm"], tool_call_id=tool_id)
                work_messages.append(tool_msg_ui)
                llm_history.append(tool_msg_llm)
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                if isinstance(replacement_history, list):
                    state.pop("_prompt_turn_cache", None)
                    from agent_subagent import format_subagent_directory

                    directory = format_subagent_directory(state["session_id"])
                    if directory:
                        # Keep parallel tool results adjacent to their assistant call.
                        state["_subagent_summary_scope"] = actor_scope(state["session_id"])
                        tool_msg_llm.content = f"{tool_msg_llm.content}\n\n{directory}"
                    _persist_state_with_model_replace(
                        state, llm_history, "manual_context_manage"
                    )
                    checkpointed_tool_result_ids.add(tool_id)
                    res["_history_persisted"] = True
                else:
                    def published(_result):
                        checkpointed_tool_result_ids.add(tool_id)
                        res["_history_persisted"] = True
                    await run_fact_commit(
                        _persist_state_with_model_append, state, tool_msg_llm,
                        on_committed=published,
                    )
                if not res.get("_sse_emitted"):
                    await _emit_tool_call_sse(emit, res, iter_count, state)
                    res["_sse_emitted"] = True
                if isinstance(control_result, dict) and control_result.get("type") == "compact" and not res.get("_compact_status_emitted"):
                    _fb_ck = _compress_history_fallback_kind(llm_history)
                    if _fb_ck == "truncated":
                        _compact_note = (
                            "[系统通知：上下文已截尾（Conversation truncated）；更早内容请查本会话目录。]"
                        )
                        _status = (
                            "【context_manage·compact】上下文已截尾（Conversation truncated），"
                            "保留约半窗 token 尾部。"
                        )
                    elif bool(control_result.get("used_llm_summary")):
                        _compact_note = "[系统通知：对话已摘要，关键信息已写入 key_context]"
                        _status = "【context_manage·compact】已完成上下文裁剪与摘要"
                    else:
                        _compact_note = "[系统通知：对话已摘要，关键信息已写入 key_context]"
                        _status = "【context_manage·compact】已完成上下文裁剪"
                    work_messages.append(SystemMessage(content=_compact_note))
                    state["work_messages"] = work_messages
                    await _push_stream_event(
                        state,
                        {"type": "status", "content": _status},
                        emit=emit,
                    )
                    res["_compact_status_emitted"] = True
                elif isinstance(control_result, dict) and control_result.get("type") == "compact_noop" and not res.get("_compact_status_emitted"):
                    await _push_stream_event(
                        state,
                        {"type": "status", "content": "【context_manage·compact】当前上下文无需进一步裁剪或摘要"},
                        emit=emit,
                    )
                    res["_compact_status_emitted"] = True
                return res

            async def checkpoint_ready_tool_results(results: List[Any]) -> None:
                # Only results already returned by execution are eligible. A
                # control result can replace history and keeps its old path.
                ready = []
                seen = set(checkpointed_tool_result_ids)
                for result in results:
                    if (not isinstance(result, dict) or result.get("type") != "tool"
                            or result.get("_control_result")):
                        for result in results:
                            await checkpoint_completed_tool_result(result)
                        return
                    identity = str(result.get("tool_id") or "").strip()
                    if not identity:
                        for result in results:
                            await checkpoint_completed_tool_result(result)
                        return
                    if identity not in seen:
                        seen.add(identity)
                        ready.append(result)
                messages = [ToolMessage(content=result["tool_detail_llm"], tool_call_id=str(result["tool_id"]).strip())
                            for result in ready]
                def publish_batch(committed):
                    if not committed:
                        return
                    # Publish on the owner loop after durability, even when a
                    # cancel arrived during the worker's append transaction.
                    llm_history.extend(messages)
                    work_messages.extend(ToolMessage(content=result["tool_detail_ui"], tool_call_id=result["tool_id"])
                                         for result in ready)
                    state["llm_history"], state["work_messages"] = llm_history, work_messages
                    _persist_state(state)
                    for result in ready:
                        checkpointed_tool_result_ids.add(str(result["tool_id"]).strip())
                        result["_history_persisted"] = True

                if len(messages) < 2 or not await run_fact_commit(
                    _persist_completed_tool_batch, state, messages, on_committed=publish_batch,
                ):
                    for result in results:
                        await checkpoint_completed_tool_result(result)
                    return
                await _emit_tool_call_sse_batch(emit, ready, iter_count, state)
                for result in ready:
                    result["_sse_emitted"] = True

            # 记录 LLM 调用详情（可选；与实际上送内容一致，已剥历史 reasoning）
            # Keep the actual request path untouched. The diagnostic trace is
            # compact by default so growing prompts are not retained N times.
            trace_messages = (
                list(llm_messages_to_send)
                if LLM_FULL_CALL_TRACE
                else list(llm_messages_to_send)[-6:]
            )
            request_msgs = [_serialize_message(msg) for msg in trace_messages]
            if not LLM_FULL_CALL_TRACE:
                for trace_message in request_msgs:
                    if "content" in trace_message:
                        trace_message["content"] = truncate_head_tail(
                            str(trace_message.get("content") or ""),
                            max(400, LOG_TRUNCATE_KEEP_CHARS),
                        )
            if LLM_FULL_CALL_TRACE:
                response_content_for_trace = response_text if response_text else None
                reasoning_content_for_trace = reasoning_text if reasoning_text else None
                tool_calls_for_trace = [
                    {"name": tc["name"], "args": tc["args"], "id": tc.get("id", "")}
                    for tc in tool_calls_list
                ] if tool_calls_list else None
            else:
                response_content_for_trace = (
                    truncate_head_tail(response_text, max(800, LOG_TRUNCATE_KEEP_CHARS))
                    if response_text
                    else None
                )
                reasoning_content_for_trace = (
                    truncate_head_tail(reasoning_text, max(800, LOG_TRUNCATE_KEEP_CHARS))
                    if reasoning_text
                    else None
                )
                tool_calls_for_trace = [
                    {
                        "name": tc["name"],
                        "id": tc.get("id", ""),
                        "args_preview": truncate_head_tail(
                            json.dumps(tc.get("args") or {}, ensure_ascii=False, default=str),
                            max(400, LOG_TRUNCATE_KEEP_CHARS),
                        ),
                    }
                    for tc in tool_calls_list
                ] if tool_calls_list else None
            call_record = {
                "model": actual_response_model or iter_model,
                "requested_model": iter_model,
                "request": request_msgs,
                "request_message_count": len(llm_messages_to_send),
                "request_compacted": not LLM_FULL_CALL_TRACE,
                "response": {
                    "content": response_content_for_trace,
                    "reasoning_content": reasoning_content_for_trace,
                    "finish_reason": llm_call_finish.get("finish_reason"),
                    "stop_reason": llm_call_finish.get("stop_reason"),
                    "tool_calls": tool_calls_for_trace,
                },
                "usage": llm_call_usage,
            }
            state["llm_calls"].append(call_record)
            _t_call_usage = time.perf_counter()
            workflow_after_call = _workflow_callbacks().call("record_call_usage", state)
            _call_usage_ms = _timing_ms(_t_call_usage)
            if _call_usage_ms >= 100:
                logger.info("workflow_usage_timing session=%s react_iter=%d elapsed_ms=%d",
                            state["session_id"], int(iter_count), _call_usage_ms)
            if (
                workflow_after_call
                and workflow_after_call.get("status") == "paused"
                and workflow_after_call.get("pause_reason") == "token_budget_exhausted"
            ):
                state["_workflow_pause_requested"] = (
                    "Workflow token budget is exhausted; execution is paused after this tool batch."
                )
                if emit:
                    workflow_event = _workflow_callbacks().call(
                        "state_event", workflow_after_call, "budget_exhausted"
                    )
                    await _push_stream_event(
                        state,
                        workflow_event or {"type": "extension_state_changed", "ephemeral": True},
                        emit=emit,
                    )

            # ---------- 2.7 并行工具调用（须先于重复检测插入的系统消息，保证 assistant(tool_calls) 后紧跟 tool） ----------
            if tool_calls_list:
                final_tool_indexes = set()
                for _tc in tool_calls_list:
                    try:
                        if _tc.get("index") is not None:
                            final_tool_indexes.add(int(_tc.get("index")))
                    except Exception:
                        pass
                for _idx, _task in list(early_tool_tasks.items()):
                    if _idx not in final_tool_indexes and not _task.done():
                        _task.add_done_callback(_discard_task_result)
                        _task.cancel()
                def is_read_only_tool(tool_call: Dict[str, Any]) -> bool:
                    n = tool_call.get("name") or ""
                    descriptor = tool_search.call_descriptor(tool_registry, tool_call)
                    return bool(descriptor and descriptor.parallel_safe)

                # 分类执行策略（v2）：
                # 1) 只读工具与任何工具并行：批次一开始就全部启动，只受 MAX_PARALLEL_TOOLS
                #    与系统严重压力门限约束，不再等前面的写操作/Shell 跑完
                # 2) 有副作用或状态依赖的工具按原始 tool_calls 顺序逐个串行
                # 3) 改写历史/进程的控制类工具是屏障：它之前的只读先完成，它之后的只读等它结束
                def _batch_barrier_positions(calls: List[Dict[str, Any]]) -> set[int]:
                    positions: set[int] = set()
                    for position, call in enumerate(calls):
                        descriptor = tool_search.call_descriptor(tool_registry, call)
                        resolved_name = str(
                            getattr(descriptor, "name", "") or call.get("name") or ""
                        )
                        if resolved_name in BATCH_BARRIER_TOOL_NAMES:
                            positions.add(position)
                        elif bool(getattr(descriptor, "interactive", False)):
                            positions.add(position)
                    return positions

                def _early_task_for(call: Dict[str, Any]) -> Optional[asyncio.Task]:
                    try:
                        early_index = int(call.get("index"))
                    except (TypeError, ValueError):
                        return None
                    return early_tool_tasks.get(early_index)

                def _early_cancel_event_for(call: Dict[str, Any]) -> Optional[threading.Event]:
                    try:
                        early_index = int(call.get("index"))
                    except (TypeError, ValueError):
                        return None
                    return early_tool_cancel_events.get(early_index)

                async def run_tool_batch(calls: List[Dict[str, Any]]) -> List[Any]:
                    """Execute one assistant tool batch and return results in model order.

                    Read-only calls start immediately and may overlap every other
                    call, including Shell and file writes. Calls with side effects
                    or state dependencies still run one at a time in the model's
                    order, and their results keep that order for history assembly.
                    """
                    results: Dict[int, Any] = {}
                    batch_scopes: Dict[int, Any] = {}
                    barrier_positions = _batch_barrier_positions(calls)
                    barrier_events = {
                        position: asyncio.Event() for position in barrier_positions
                    }
                    read_semaphore = asyncio.Semaphore(max(1, int(MAX_PARALLEL_TOOLS)))
                    pressure_semaphore = asyncio.Semaphore(
                        max(1, int(cpu_pressure.tool_parallelism(MAX_PARALLEL_TOOLS)))
                    )

                    def _scope_for_position(position: Optional[int], call: Optional[Dict[str, Any]]):
                        if position is not None and position in batch_scopes:
                            return batch_scopes[position]
                        if isinstance(call, dict):
                            try:
                                early_idx = int(call.get("index"))
                            except (TypeError, ValueError):
                                early_idx = None
                            if early_idx is not None:
                                return early_tool_scopes.get(early_idx)
                        return None

                    async def run_single(
                        call: Dict[str, Any],
                        defer_steer: bool = False,
                        catch_errors: bool = False,
                        cancel_on_parent: bool = False,
                        position: Optional[int] = None,
                    ) -> Any:
                        early_task = _early_task_for(call)
                        try:
                            if early_task is not None:
                                # The early execution already carries its own
                                # scope; batch-level coordination hands it over
                                # and emits one abort event with all moved IDs.
                                early_scope = _scope_for_position(None, call)
                                if position is not None and early_scope is not None:
                                    batch_scopes[position] = early_scope
                                return await _await_steerable(
                                    state, early_task, emit, "tool",
                                    defer_steer=defer_steer,
                                    cancel_on_steer=not _background_eligible(call),
                                    cancel_on_parent=cancel_on_parent,
                                    emit_abort=False,
                                )
                            scope = _background_scope_for(call)
                            if position is not None and scope is not None:
                                batch_scopes[position] = scope
                            return await _await_steerable(
                                state,
                                execute_one(call, scope),
                                emit,
                                "tool",
                                defer_steer=defer_steer,
                                background=scope,
                                cancel_on_parent=cancel_on_parent,
                                emit_abort=False,
                            )
                        except (_SteerRestartRequested, asyncio.CancelledError):
                            raise
                        except Exception as exc:
                            if not catch_errors:
                                raise
                            return _tool_execution_error_result(call, exc)

                    async def run_read(
                        position: int,
                        call: Dict[str, Any],
                        gate: Optional[asyncio.Event],
                    ) -> Tuple[int, Any]:
                        if gate is not None:
                            await gate.wait()
                        descriptor = tool_search.call_descriptor(tool_registry, call)
                        display_call = call
                        if str(call.get("name") or "") == "tool_call" and descriptor is not None:
                            try:
                                display_call = tool_search.resolve_call(tool_registry, call)
                            except ValueError:
                                display_call = call
                        early_cancel = _early_cancel_event_for(call)

                        async def run_guarded() -> Any:
                            res = await _await_read_tool(
                                display_call,
                                run_single(
                                    call,
                                    catch_errors=True,
                                    cancel_on_parent=True,
                                    position=position,
                                ),
                                cancel_event=early_cancel,
                                stream_seq=llm_stream_seq,
                                react_iter=int(iter_count),
                                is_detached=lambda: bool(
                                    (_sc := _scope_for_position(position, call)) is not None
                                    and _sc.detached
                                ),
                            )
                            if isinstance(res, dict) and res.get("_read_tool_timed_out"):
                                state["_last_tool_returned_perf"] = time.perf_counter()
                                state["_last_tool_returned_iter"] = int(iter_count)
                                duration_ms = int((res.get("tool_status") or {}).get("duration_ms") or 0)
                                execution_metrics.record_tool(
                                    state["session_id"],
                                    str(state.get("_runtime_v2_run_id") or ""),
                                    int(iter_count),
                                    redact_sensitive_tool_text(str(res.get("tool_name") or "")),
                                    duration_ms,
                                    True,
                                )
                                try:
                                    await _dispatch_state_hook(
                                        "PostToolUseFailure",
                                        state,
                                        {
                                            "tool_name": str(res.get("tool_name") or ""),
                                            "tool_input": dict(res.get("tool_args") or {}),
                                            "tool_call_id": str(res.get("tool_id") or ""),
                                            "tool_result": res,
                                            "success": False,
                                        },
                                        emit,
                                    )
                                except Exception:
                                    logger.debug(
                                        "PostToolUseFailure hook failed on read timeout",
                                        exc_info=True,
                                    )
                            return res

                        async with read_semaphore:
                            if bool(getattr(descriptor, "pressure_limited", False)):
                                async with pressure_semaphore:
                                    read_started.add(position)
                                    return position, await run_guarded()
                            read_started.add(position)
                            return position, await run_guarded()

                    async def run_serial(position: int, call: Dict[str, Any]) -> Any:
                        # Serialized writes keep their real result when a steer
                        # lands mid-flight; the steer is applied at the next
                        # checkpoint instead of pretending they rolled back.
                        policy = _tool_steer_policy(
                            str(call.get("name") or ""),
                            tool_search.call_descriptor(tool_registry, call),
                        )
                        is_non_interruptible = (
                            str(policy.get("interruptibility") or "") == "non_interruptible"
                        )
                        return await run_single(
                            call,
                            defer_steer=is_non_interruptible,
                            cancel_on_parent=not is_non_interruptible,
                            position=position,
                        )

                    pending_reads: Dict[int, asyncio.Task] = {}
                    read_started: set[int] = set()
                    serial_calls: List[Tuple[int, Dict[str, Any]]] = []
                    gate: Optional[asyncio.Event] = None
                    for position, call in enumerate(calls):
                        if is_read_only_tool(call):
                            pending_reads[position] = asyncio.create_task(
                                run_read(position, call, gate)
                            )
                            continue
                        serial_calls.append((position, call))
                        if position in barrier_events:
                            gate = barrier_events[position]

                    cursor = 0
                    active_position: Optional[int] = None
                    active_task: Optional[asyncio.Task] = None
                    prev_defer_abort = (
                        state.get("_defer_steer_abort_event")
                        if isinstance(state, dict)
                        else None
                    )
                    if isinstance(state, dict):
                        state["_defer_steer_abort_event"] = True
                    try:
                        while pending_reads or cursor < len(serial_calls) or active_task is not None:
                            if active_task is None:
                                await _raise_if_steer_requested(state, emit, "tool")
                                if not _state_run_has_write_fence(state):
                                    raise asyncio.CancelledError()
                                if _state_interrupt_requested(state):
                                    if _is_followup_interrupt(state["session_id"]):
                                        raise asyncio.CancelledError()
                                    break
                                if cursor < len(serial_calls):
                                    position, call = serial_calls[cursor]
                                    # A history/process barrier must not start
                                    # while an earlier read is still settling.
                                    blocked = position in barrier_events and any(
                                        read_position < position
                                        for read_position in pending_reads
                                    )
                                    if not blocked:
                                        active_position = position
                                        active_task = asyncio.create_task(run_serial(position, call))
                                        cursor += 1
                            waiters = set(pending_reads.values())
                            if active_task is not None:
                                waiters.add(active_task)
                            if not waiters:
                                await asyncio.sleep(0)
                                continue
                            done, _pending = await asyncio.wait(
                                waiters,
                                timeout=0.03,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if not done:
                                continue
                            failures: List[BaseException] = []
                            completed_reads: List[Tuple[int, Any]] = []
                            for read_position, read_task in list(pending_reads.items()):
                                if read_task not in done:
                                    continue
                                pending_reads.pop(read_position, None)
                                if read_task.cancelled():
                                    continue
                                error = read_task.exception()
                                if error is not None:
                                    failures.append(error)
                                    continue
                                completed_reads.append(read_task.result())
                            if completed_reads:
                                await checkpoint_ready_tool_results(
                                    [result for _, result in completed_reads]
                                )
                                for read_position, read_result in completed_reads:
                                    results[read_position] = read_result
                            if active_task is not None and active_task in done:
                                finished_position = active_position
                                finished_task = active_task
                                active_position = None
                                active_task = None
                                finished_result = await finished_task
                                if finished_position is not None:
                                    finished_result = await checkpoint_completed_tool_result(
                                        finished_result
                                    )
                                    results[finished_position] = finished_result
                                    barrier = barrier_events.get(finished_position)
                                    if barrier is not None:
                                        barrier.set()
                            if failures:
                                raise failures[0]
                    except (_SteerRestartRequested, asyncio.CancelledError) as _batch_stop:
                        if isinstance(_batch_stop, _SteerRestartRequested):
                            # Hand off every started eligible call in this batch
                            # before emitting the single llm_stream_aborted event
                            # so preserve_tool_call_ids is complete and no sibling
                            # remains attached to live state/emit.
                            for _pos, _call in enumerate(calls):
                                _sc = _scope_for_position(_pos, _call)
                                if _sc is not None:
                                    await _handoff_background_scope(state, emit, _sc)
                            if active_task is not None and not active_task.done():
                                _active_sc = (
                                    _scope_for_position(active_position, calls[active_position])
                                    if active_position is not None and 0 <= active_position < len(calls)
                                    else None
                                )
                                if _active_sc is not None and _active_sc.detached:
                                    active_task.add_done_callback(_discard_task_result)
                                    active_task.cancel()
                                    await asyncio.wait({active_task}, timeout=1.0)
                                else:
                                    # In-flight serialized side effects settle through
                                    # their own steer policy; never cancel them here.
                                    try:
                                        await active_task
                                    except BaseException:
                                        pass
                            if isinstance(state, dict):
                                if prev_defer_abort is None:
                                    state.pop("_defer_steer_abort_event", None)
                                else:
                                    state["_defer_steer_abort_event"] = prev_defer_abort
                            await _emit_steer_abort_event(state, emit, "tool")
                        elif active_task is not None and not active_task.done():
                            # In-flight serialized side effects settle through
                            # their own steer policy; never cancel them here.
                            try:
                                await active_task
                            except BaseException:
                                pass
                        raise
                    finally:
                        if isinstance(state, dict):
                            if prev_defer_abort is None:
                                state.pop("_defer_steer_abort_event", None)
                            else:
                                state["_defer_steer_abort_event"] = prev_defer_abort
                        for read_position, read_task in pending_reads.items():
                            if read_task.done():
                                continue
                            read_task.add_done_callback(_discard_task_result)
                            # Detached reads already handed their inner execute_one
                            # task to background_tools; cancelling the outer wrapper
                            # releases semaphores cleanly without cancelling the
                            # detached task or setting its cooperative cancel event.
                            read_task.cancel()
                    return [results[position] for position in sorted(results)]

                exec_results: List[Any] = []
                if invalid_interactive_batch:
                    for tool_call in tool_calls_list:
                        rejected = _blocked_tool_result(
                            str(tool_call.get("name") or "tool"),
                            tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {},
                            str(tool_call.get("id") or ""),
                            "ask_user must be the only tool call in its assistant turn; no tool in this mixed batch was executed.",
                        )
                        rejected["tool_call_index"] = tool_call.get("index")
                        rejected = await checkpoint_completed_tool_result(rejected)
                        exec_results.append(rejected)
                else:
                    exec_results = await run_tool_batch(tool_calls_list)

                await _flush_file_tool_reviews(state, emit)
                state.pop('_change_review_batch_active', None)

                _tool_batch_started_at = state.pop("_tool_batch_first_started_at", None)
                _tool_batch_duration_ms = _timing_ms(float(_tool_batch_started_at)) if _tool_batch_started_at is not None else 0
                _tool_phase_events = {"first_tool_start_to_all_results": _tool_batch_duration_ms}
                for _tool_result_index, _tool_result in enumerate(exec_results, start=1):
                    if isinstance(_tool_result, dict) and _tool_result.get("type") == "tool":
                        _tool_status = dict(_tool_result.get("tool_status") or {})
                        _tool_label = str(_tool_result.get("tool_name") or "tool")
                        _tool_phase_events[f"tool:{_tool_result_index}:{_tool_label}"] = int(_tool_status.get("duration_ms") or 0)
                execution_metrics.record_phase(
                    state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                    "tool_execution", _tool_phase_events,
                    total_ms=_tool_batch_duration_ms,
                )

                # 处理每个工具的返回结果
                _round_tool_post_total_ms = 0
                for res in exec_results:
                    if res is None:
                        continue

                    control_result = res.get("_control_result")
                    if (
                        isinstance(control_result, dict)
                        and control_result.get("type") == "compact"
                    ):
                        # 更新压缩后的历史
                        llm_history = list(state["llm_history"])
                        state["llm_history"] = llm_history
                        if not res.get("_compact_status_emitted"):
                            _fb_ck = _compress_history_fallback_kind(llm_history)
                            if _fb_ck == "truncated":
                                _compact_note = (
                                    "[系统通知：上下文已截尾（Conversation truncated）；更早内容请查本会话目录。]"
                                )
                                _status = (
                                    "【context_manage·compact】上下文已截尾（Conversation truncated），"
                                    "保留约半窗 token 尾部。"
                                )
                            elif bool(control_result.get("used_llm_summary")):
                                _compact_note = "[系统通知：对话已摘要，关键信息已写入 key_context]"
                                _status = "【context_manage·compact】已完成上下文裁剪与摘要"
                            else:
                                _compact_note = "[系统通知：对话已摘要，关键信息已写入 key_context]"
                                _status = "【context_manage·compact】已完成上下文裁剪"
                            work_messages.append(SystemMessage(content=_compact_note))
                            state["work_messages"] = work_messages
                            await _push_stream_event(
                                state,
                                {"type": "status", "content": _status},
                                emit=emit,
                            )
                            res["_compact_status_emitted"] = True
                        continue

                    if (
                        isinstance(control_result, dict)
                        and control_result.get("type") == "compact_noop"
                    ):
                        if not res.get("_compact_status_emitted"):
                            await _push_stream_event(
                                state,
                                {"type": "status", "content": "【context_manage·compact】当前上下文无需进一步裁剪或摘要"},
                                emit=emit,
                            )
                            res["_compact_status_emitted"] = True
                        continue

                    # 普通工具：添加到历史
                    # UI消息使用完整内容（tool_detail_ui），LLM消息使用截断内容（tool_detail_llm）
                    tool_post_timings: Dict[str, int] = {}
                    _t_tool_post = time.perf_counter()
                    if res.get("type") == "tool":
                        res = redact_sensitive_tool_obj(res)
                        res.setdefault(
                            "tool_status",
                            _tool_result_status(
                                str(res.get("tool_name") or ""),
                                res.get("result"),
                                failed=bool(res.get("tool_failed")),
                            ),
                        )
                    tool_post_timings["redact_result"] = _timing_ms(_t_tool_post)
                    _pipeline_step_timing_log("tool_result_post_step_timing", state["session_id"], "redact_result", tool_post_timings["redact_result"], react_iter=int(iter_count))

                    _t_tool_post = time.perf_counter()
                    if res.get("tool_failed"):
                        state["_react_ui_tool_fail_count"] = int(state.get("_react_ui_tool_fail_count", 0) or 0) + 1
                        await _emit_live_metrics(state, emit)
                    tool_post_timings["failure_metrics"] = _timing_ms(_t_tool_post)
                    _pipeline_step_timing_log("tool_result_post_step_timing", state["session_id"], "failure_metrics", tool_post_timings["failure_metrics"], react_iter=int(iter_count))
                    _t_tool_post = time.perf_counter()
                    _record_temporary_write_file(
                        state,
                        str(res.get("tool_name") or ""),
                        res.get("tool_args"),
                        bool(res.get("tool_failed")),
                        str(res.get("_temporary_write_path") or ""),
                    )
                    tool_post_timings["record_temp_file"] = _timing_ms(_t_tool_post)
                    _pipeline_step_timing_log("tool_result_post_step_timing", state["session_id"], "record_temp_file", tool_post_timings["record_temp_file"], react_iter=int(iter_count))
                    _t_tool_post = time.perf_counter()
                    if not res.get("_history_persisted"):
                        tool_msg_ui = ToolMessage(content=res["tool_detail_ui"], tool_call_id=res["tool_id"])
                        tool_msg_llm = ToolMessage(content=res["tool_detail_llm"], tool_call_id=res["tool_id"])
                        work_messages.append(tool_msg_ui)
                        llm_history.append(tool_msg_llm)
                        await run_fact_commit(_persist_state_with_model_append, state, tool_msg_llm)
                        state["llm_history"] = llm_history
                        state["work_messages"] = work_messages
                    tool_post_timings["append_model_history"] = _timing_ms(_t_tool_post)
                    _pipeline_step_timing_log("tool_result_post_step_timing", state["session_id"], "append_model_history", tool_post_timings["append_model_history"], react_iter=int(iter_count))

                    tool_results.append({
                        "tool": res["tool_name"],
                        "args": res["tool_args"],
                        "result": res["result"]
                    })
                    logger.info(
                        "tool_call name=%s args=%s args_sha=%s status=%s result=%s "
                        "react_iter=%s call_id=%s",
                        res["tool_name"],
                        log_safety.shape(res.get("tool_args")),
                        log_safety.digest(res.get("tool_args")),
                        res.get("execution_status") or "-",
                        log_safety.digest(res.get("result") or ""),
                        iter_count,
                        res.get("tool_id") or "-",
                    )

                    # 并行只读结果已在 run_tool_batch 内发 SSE；串行/单工具路径在此发
                    _t_tool_post = time.perf_counter()
                    if emit and not (isinstance(res, dict) and res.get("_sse_emitted")):
                        r = emit({
                            "type": "tool_call",
                            "tool": redact_sensitive_tool_text(res["tool_name"]),
                            "args": redact_sensitive_tool_obj(res["tool_args"]),
                            "command_preview": _tool_command_preview(res["tool_name"], res["tool_args"]),
                            "result": redact_sensitive_tool_text(res["result"]),
                            "status": redact_sensitive_tool_obj(res.get("tool_status") or {}),
                            "execution_status": res.get("execution_status"),
                            "tool_call_id": res.get("tool_id") or "",
                            "tool_call_index": res.get("tool_call_index"),
                            "react_iter": int(iter_count),
                            "ui": redact_sensitive_tool_obj(res.get("ui") or {}),
                        })
                        if inspect.isawaitable(r):
                            await r
                        state["_react_ui_tool_count"] = int(state.get("_react_ui_tool_count", 0) or 0) + 1
                        await _emit_live_metrics(state, emit)
                        await asyncio.sleep(0)
                    tool_post_timings["ui_emit"] = _timing_ms(_t_tool_post)
                    _pipeline_step_timing_log("tool_result_post_step_timing", state["session_id"], "ui_emit", tool_post_timings["ui_emit"], react_iter=int(iter_count))
                    _pipeline_timing_log(
                        "tool_result_post_timing",
                        state["session_id"],
                        tool_post_timings,
                        react_iter=int(iter_count),
                        tool=redact_sensitive_tool_text(res.get("tool_name") or ""),
                        tool_failed=bool(res.get("tool_failed")),
                        sse_emitted=bool(isinstance(res, dict) and res.get("_sse_emitted")),
                    )
                    _t_tool_post_metric = time.perf_counter()
                    execution_metrics.record_phase(
                        state["session_id"],
                        str(state.get("_runtime_v2_run_id") or ""),
                        int(iter_count),
                        "tool_result_post",
                        {
                            f"{str(res.get('tool_name') or 'tool')}:{key}": value
                            for key, value in tool_post_timings.items()
                        },
                        total_ms=sum(int(v or 0) for v in tool_post_timings.values()),
                    )
                    _tool_post_metric_ms = _timing_ms(_t_tool_post_metric)
                    if _tool_post_metric_ms >= 50:
                        _pipeline_timing_log(
                            "tool_result_post_metrics_timing",
                            state["session_id"],
                            {"record_phase": _tool_post_metric_ms},
                            react_iter=int(iter_count),
                        )
                    _round_tool_post_total_ms += sum(int(v or 0) for v in tool_post_timings.values())

                _t_tool_post_all = time.perf_counter()
                state["llm_history"] = llm_history
                state["work_messages"] = work_messages
                state["_runtime_stage"] = "persist_after_tools"
                state["_tool_batch_completed_at"] = time.perf_counter()
                _persist_state(state)
                persist_after_tools_ms = _timing_ms(_t_tool_post_all)
                if state.get("_lifecycle_restart_id"):
                    # Release the outbox only after the tool/model checkpoint
                    # and the interrupted-run terminal have both committed.
                    state["_lifecycle_tool_checkpointed"] = True
                    raise asyncio.CancelledError("lifecycle_restart")
                _pipeline_step_timing_log("tool_to_next_api_step_timing", state["session_id"], "persist_state", persist_after_tools_ms, react_iter=int(iter_count), tools=len(tool_calls_list or []))
                completion_judge_requested = any(
                    isinstance(result, dict)
                    and not bool(result.get("tool_failed"))
                    and bool(
                        (result.get("_tool_outcome_metadata") or {}).get(
                            "workflow_completion_requested"
                        )
                    )
                    for result in exec_results
                )
                if completion_judge_requested:
                    await _workflow_callbacks().call_async("completion_boundary", state, emit)
                _t_tool_post_all = time.perf_counter()
                if await _consume_steer_messages(state, emit=emit, modes={"append", "interrupt"}):
                    steer_check_ms = _timing_ms(_t_tool_post_all)
                    _pipeline_step_timing_log("tool_to_next_api_step_timing", state["session_id"], "steer_check", steer_check_ms, react_iter=int(iter_count), tools=len(tool_calls_list or []), outcome="steer_restart")
                    _pipeline_timing_log(
                        "tool_to_next_api_timing",
                        state["session_id"],
                        {"persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                        react_iter=int(iter_count),
                        tools=len(tool_calls_list or []),
                        outcome="steer_restart",
                    )
                    _boundary_metric_timings: Dict[str, int] = {}
                    _t_boundary_metric = time.perf_counter()
                    execution_metrics.record_phase(
                        state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                        "tool_to_next_api", {"persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                        total_ms=int(persist_after_tools_ms + steer_check_ms), outcome="steer_restart",
                    )
                    _boundary_metric_timings["tool_to_next_api"] = _timing_ms(_t_boundary_metric)
                    _t_boundary_metric = time.perf_counter()
                    execution_metrics.record_phase(
                        state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                        "round_postprocess",
                        {"tool_result_post": _round_tool_post_total_ms, "persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                        total_ms=int(_round_tool_post_total_ms + persist_after_tools_ms + steer_check_ms),
                    )
                    _boundary_metric_timings["round_postprocess"] = _timing_ms(_t_boundary_metric)
                    _req_wall_end = state.pop("_req_wall_start", None)
                    if _req_wall_end is not None:
                        _t_boundary_metric = time.perf_counter()
                        execution_metrics.record_request(
                            state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                            wall_ms=int(max(0.0, (time.perf_counter() - _req_wall_end) * 1000.0)),
                        )
                        _boundary_metric_timings["request_wall"] = _timing_ms(_t_boundary_metric)
                        state["_last_round_end_perf"] = time.perf_counter()
                    if sum(_boundary_metric_timings.values()) >= 50:
                        _pipeline_timing_log(
                            "round_boundary_metrics_timing", state["session_id"],
                            _boundary_metric_timings, react_iter=int(iter_count), outcome="steer_restart",
                        )
                    state.pop("_steer_rollback_marker", None)
                    _reset_steer_control(state)
                    llm_history = list(state["llm_history"])
                    work_messages = list(state["work_messages"])
                    final_result_retries = 0
                    state["final_result_retries"] = 0
                    state["empty_final_retries"] = 0
                    repeat_count = 0
                    state["repeat_count"] = 0
                    last_response_content = None
                    state["last_response_content"] = None
                    last_tool_calls_signature = None
                    state["last_tool_calls_signature"] = None
                    reminder_inserted = False
                    state["reminder_inserted"] = False
                    state["_identity_denial_streak"] = 0
                    state.pop("_identity_denial_tripped", None)
                    # A steer consumed on the configured final iteration must
                    # still receive the promised next model request.
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    continue
                if _steer_requested(state):
                    _reset_steer_control(state)
                steer_check_ms = _timing_ms(_t_tool_post_all)
                _pipeline_step_timing_log("tool_to_next_api_step_timing", state["session_id"], "steer_check", steer_check_ms, react_iter=int(iter_count), tools=len(tool_calls_list or []), outcome="next_react_iter")
                _pipeline_timing_log(
                    "tool_to_next_api_timing",
                    state["session_id"],
                    {"persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                    react_iter=int(iter_count),
                    tools=len(tool_calls_list or []),
                    outcome="next_react_iter",
                )
                # GC probe anchor: deltas reported in the next pre_api_timing
                # cover the whole inter-round gap where unaccounted wall time
                # was observed (suspected gen2 pauses over the large runtime
                # projection).
                try:
                    _gc_stats = gc.get_stats()
                    state["_gc_round_anchor"] = (
                        int(_gc_stats[2]["collections"]),
                        int(_gc_stats[2]["collected"]),
                        int(_gc_stats[0]["collections"]),
                    )
                    # Both perf_counter() and loop.time() advance while the
                    # loop is blocked, so their difference cannot detect a
                    # stall. Measure when a queued callback actually runs.
                    _loop = asyncio.get_running_loop()
                    _loop_probe = {"delay_ms": None}
                    _loop_queued_at = _loop.time()

                    def _mark_next_loop_callback() -> None:
                        _loop_probe["delay_ms"] = int(
                            max(0.0, (_loop.time() - _loop_queued_at) * 1000.0)
                        )

                    state["_loop_callback_probe"] = _loop_probe
                    _loop.call_soon(_mark_next_loop_callback)
                except Exception:
                    state.pop("_gc_round_anchor", None)
                    state.pop("_loop_callback_probe", None)
                _boundary_metric_timings: Dict[str, int] = {}
                _t_boundary_metric = time.perf_counter()
                execution_metrics.record_phase(
                    state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                    "tool_to_next_api", {"persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                    total_ms=int(persist_after_tools_ms + steer_check_ms), outcome="next_react_iter",
                )
                _boundary_metric_timings["tool_to_next_api"] = _timing_ms(_t_boundary_metric)
                _t_boundary_metric = time.perf_counter()
                execution_metrics.record_phase(
                    state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                    "round_postprocess",
                    {"tool_result_post": _round_tool_post_total_ms, "persist_state": persist_after_tools_ms, "steer_check": steer_check_ms},
                    total_ms=int(_round_tool_post_total_ms + persist_after_tools_ms + steer_check_ms),
                )
                _boundary_metric_timings["round_postprocess"] = _timing_ms(_t_boundary_metric)
                _req_wall_end = state.pop("_req_wall_start", None)
                if _req_wall_end is not None:
                    _t_boundary_metric = time.perf_counter()
                    execution_metrics.record_request(
                        state["session_id"], str(state.get("_runtime_v2_run_id") or ""), int(iter_count),
                        wall_ms=int(max(0.0, (time.perf_counter() - _req_wall_end) * 1000.0)),
                    )
                    _boundary_metric_timings["request_wall"] = _timing_ms(_t_boundary_metric)
                    state["_last_round_end_perf"] = time.perf_counter()
                if sum(_boundary_metric_timings.values()) >= 50:
                    _pipeline_timing_log(
                        "round_boundary_metrics_timing", state["session_id"],
                        _boundary_metric_timings, react_iter=int(iter_count), outcome="next_react_iter",
                    )
                state.pop("_steer_rollback_marker", None)
                state["_runtime_stage"] = "react"

            if recovered_truncated_tool_calls:
                _append_execution_progress_note(state, "完整调用之后达到输出长度上限")
                llm_history = list(state["llm_history"])
                work_messages = list(state["work_messages"])
                if length_continuation_exhausted:
                    _checkpoint_output_continuation(state, status="failed")
                    final_content = "模型输出仍达到长度上限，自动继续次数已用完。完整工具调用及其真实结果已保存，参数草稿未执行。"
                    state["_run_error"] = final_content
                    break
                max_react_iter = max(max_react_iter, iter_count + 1)

            hook_pause_reason = str(state.pop("_hook_pause_requested", "") or "").strip()
            if hook_pause_reason:
                state["_queue_continuation_blocked"] = True
                final_content = f"执行已由 Hook 暂停：{hook_pause_reason}"
                await _push_stream_event(
                    state,
                    {"type": "status", "content": final_content},
                    emit=emit,
                )
                break

            identity_tripped = str(state.pop("_identity_denial_tripped", "") or "").strip()
            if identity_tripped:
                state["_queue_continuation_blocked"] = True
                final_content = identity_tripped
                await _push_stream_event(
                    state,
                    {"type": "status", "content": final_content},
                    emit=emit,
                )
                break

            # ---------- 2.8 重复检测（须在工具结果写入 llm_history 之后，避免 OpenAI 报 tool_calls 顺序错误） ----------
            # 文本重复检测只对比「正文」；思考单独存在于 reasoning 字段，不参与与 last_response 的混比
            current_content = (response_text or "").strip()
            # 仅调工具、assistant 正文为空时，多步会得到 ""==""，不能算作「重复输出」
            is_text_repeat = bool(current_content) and (current_content == last_response_content)
            current_tool_calls = tool_calls_list if tool_calls_list else []
            current_tool_signature = None
            if current_tool_calls:
                signature_parts = []
                for tc in current_tool_calls:
                    tool_name = tc.get("name", "")
                    args = tc.get("args", {})
                    args_str = json.dumps(args, sort_keys=True)
                    signature_parts.append(f"{tool_name}:{args_str}")
                current_tool_signature = "|".join(signature_parts)
            is_tool_repeat = (current_tool_signature and last_tool_calls_signature and current_tool_signature == last_tool_calls_signature)

            if is_text_repeat or is_tool_repeat:
                repeat_count += 1
                logger.warning(f"检测到重复行为（{repeat_count}/{REPEAT_DETECTION_THRESHOLD_ERROR}）：文本重复={is_text_repeat}, 工具重复={is_tool_repeat}")
                if repeat_count >= REPEAT_DETECTION_THRESHOLD_SUMMARY and not reminder_inserted:
                    logger.info("重复输出达到摘要阈值，插入强制提醒")
                    if is_tool_repeat and current_tool_signature:
                        repeat_tool_info = f"重复调用工具: {current_tool_calls[0].get('name')}，参数: {current_tool_calls[0].get('args')}"
                    else:
                        repeat_tool_info = "重复输出相同内容"
                    reminder_msg = SystemMessage(
                        content=f"[系统强制提醒] 检测到连续重复行为（{repeat_count}次）。{repeat_tool_info}。请立即停止当前重复模式，回顾任务目标，采取以下措施之一：\n"
                                f"1. 如果任务已完成，请输出最终结果。\n"
                                f"2. 如果遇到障碍，请更新可用的计划状态，并尝试不同的工具或方法。\n"
                                f"3. 如果无法继续，请输出一条错误说明。\n"
                                f"禁止继续重复相同的工具调用或输出。"
                    )
                    llm_history.append(reminder_msg)
                    work_messages.append(reminder_msg)
                    _runtime_v2_append_model_message(state, reminder_msg)
                    state["llm_history"] = llm_history
                    state["work_messages"] = work_messages
                    _persist_state(state)
                    reminder_inserted = True
                    state["reminder_inserted"] = True
                    await _push_stream_event(state, {"type": "status", "content": f"检测到连续重复行为（{repeat_count}次），已插入强制提醒"}, emit=emit)
                if repeat_count >= REPEAT_DETECTION_THRESHOLD_ERROR:
                    logger.error(f"重复行为超过阈值（{REPEAT_DETECTION_THRESHOLD_ERROR}次），终止循环")
                    _snippet = (response_text or "").strip() or (reasoning_text or "")[:200]
                    final_content = f"检测到连续重复行为，已终止任务。最近输出：{_snippet}"
                    state["repeat_count"] = 0
                    state["last_response_content"] = None
                    state["last_tool_calls_signature"] = None
                    state["reminder_inserted"] = False
                    break
            else:
                repeat_count = 0
                reminder_inserted = False
                last_response_content = current_content
                last_tool_calls_signature = current_tool_signature
                state["repeat_count"] = 0
                state["last_response_content"] = current_content
                state["last_tool_calls_signature"] = current_tool_signature
                state["reminder_inserted"] = False

            if not tool_calls_list:
                # 没有工具调用 → 终稿只取正文；仅有思考、无正文时由前端 llm_reasoning 展示，不当作最终回答文本
                from execution_services.integration import consume_notices
                if await consume_notices(state, _persist_state_with_model_append):
                    llm_history = list(state["llm_history"])
                    work_messages = list(state["work_messages"])
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    continue
                if await _consume_steer_messages(state, emit=emit, modes={"append", "interrupt"}):
                    _reset_steer_control(state)
                    llm_history = list(state["llm_history"])
                    work_messages = list(state["work_messages"])
                    final_result_retries = 0
                    state["final_result_retries"] = 0
                    state["empty_final_retries"] = 0
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    continue
                if iter_count < max_react_iter and _inject_pending_subagent_notes(current_run_only=True):
                    final_result_retries = 0
                    state["final_result_retries"] = 0
                    state["empty_final_retries"] = 0
                    await _push_stream_event(
                        state,
                        {"type": "status", "content": "子任务结果已返回，正在纳入当前回答"},
                        emit=emit,
                    )
                    continue
                from runtime_v2.execution_journal import merge_continuation
                final_content = _strip_think_tags_for_final(merge_continuation(
                    str(state.pop("_output_continuation", "")), response_text))
                if not final_content and final_result_retries < final_result_retry_max:
                    final_result_retries += 1
                    state["final_result_retries"] = final_result_retries
                    state["empty_final_retries"] = final_result_retries
                    max_react_iter = max(max_react_iter, iter_count + 1)
                    _persist_state(state)
                    await _push_stream_event(
                        state,
                        {
                            "type": "status",
                            "content": f"模型未输出最终内容，正在重试（{final_result_retries}/{final_result_retry_max}）",
                        },
                        emit=emit,
                    )
                    continue
                state["final_result_retries"] = 0
                state["empty_final_retries"] = 0
                state["_queue_can_continue"] = bool(final_content)
                break

        else:
            # 达到最大迭代次数
            state["react_limit_reached"] = True
            final_content = (
                "本轮执行步骤已达到最大迭代次数。持久工作流会自动开始下一轮；"
                "普通会话可以手动继续任务。"
            )

    except _SteerRestartRequested:
        raise
    finally:
        await _flush_file_tool_reviews(state, emit)
        state.pop('_change_review_batch_active', None)

    # 本次运行 ReAct 统计：写入 ui_events，刷新页面后仍可显示耗时/步数/工具次数
    # 最后一步（通常是无工具收尾步）的步进墙钟与 run 级对账字段。
    _final_react_iter = int(state.get("_current_react_iter") or iter_count or 1)
    _final_req_wall_start = state.pop("_req_wall_start", None)
    if _final_req_wall_start is not None:
        execution_metrics.record_request(
            state["session_id"], str(state.get("_runtime_v2_run_id") or ""), _final_react_iter,
            wall_ms=int(max(0.0, (time.perf_counter() - _final_req_wall_start) * 1000.0)),
        )
    execution_metrics.record_run_fields(
        state["session_id"], str(state.get("_runtime_v2_run_id") or ""),
        startup_ms=int(state.get("_run_startup_ms") or 0),
        round_gap_ms=int(state.get("_round_gap_ms_total") or 0),
    )

    dur_ms = int(max(0.0, (time.monotonic() - react_wall_start) * 1000.0))
    tool_n = int(state.pop("_react_ui_tool_count", 0) or 0)
    fail_n = int(state.pop("_react_ui_tool_fail_count", 0) or 0)
    if emit:
        await _push_stream_event(
            state,
            {
                "type": "process_metrics",
                "duration_ms": dur_ms,
                "react_loops": int(iter_count - iter_offset),
                "tool_calls": tool_n,
                "tool_failures": fail_n,
            },
            emit=emit,
        )

    # ========== 3. 循环结束，添加标记并保存（仅内部使用，不在前端实时打印） ==========
    _workflow_callbacks().call("after_run", state)
    if not (llm_history and isinstance(llm_history[-1], SystemMessage) and llm_history[-1].content == "Loop finished"):
        end_msg = SystemMessage(content="Loop finished")
        llm_history.append(end_msg)
        work_messages = list(state.get("work_messages", []))
        work_messages.append(end_msg)
        _runtime_v2_append_model_message(state, end_msg)
        state["llm_history"] = llm_history
        state["work_messages"] = work_messages
        _persist_state(state)

    state["final_response"] = final_content
    return state


async def _flush_file_tool_reviews(state: State, emit=None) -> None:
    """Flush plugin-owned workspace audits at a tool/interrupt boundary."""
    if not state.get('_change_review_dirty') and not state.get('_change_review_pending_events'):
        return
    if not _state_run_has_write_fence(state):
        return
    try:
        events = _workflow_callbacks().call('flush_file_tool_reviews', state) or []
        for event in events:
            await _push_stream_event(state, event, emit=emit)
        if state.pop('_change_review_flush_failure', None):
            from change_review_capture import review_status
            await _push_stream_event(state, {
                'type': 'file_changes_updated', 'changes': [],
                'change_review_status': review_status(state, status='checked', stage='batch_flush'),
            }, emit=emit)
    except Exception as exc:
        logger.warning('change review batch flush failed session=%s', state.get('session_id'), exc_info=True)
        from change_review_capture import review_status
        status = review_status(state, status='failed', stage='batch_flush', reason=exc)
        previous = state.get('_change_review_flush_failure') or {}
        if any(previous.get(key) != status.get(key) for key in ('run_id', 'turn_id', 'reason', 'stage')):
            # Repeated failures do not append the same warning every iteration.
            # The dirty flag/outbox remains retryable, independently of display.
            try:
                await _push_stream_event(state, {
                    'type': 'file_changes_updated', 'changes': [], 'change_review_status': status,
                }, emit=emit)
                state['_change_review_flush_failure'] = status
            except Exception:
                logger.warning('change review failure notification could not be committed', exc_info=True)


from session_control.integration import managed_turn as _managed_control_turn


@_managed_control_turn
async def react_node(state: State, emit: Optional[Callable[[Dict[str, Any]], Any]] = None) -> State:
    """Own scratch through successful, cancelled and failed ReAct execution."""
    with runtime_files.run_scope(WORK_DIR, str(state.get("session_id") or ""), str(state.get("_runtime_v2_run_id") or ""), cleanup=False) as owner:
        try:
            return await _react_node_replanning(state, emit=emit)
        finally:
            release_session_model_concurrency_lease(
                state.pop("_model_concurrency_lease", None)
            )
            await background_tools.finish_run_files(owner)


async def _react_node_replanning(state: State, emit: Optional[Callable[[Dict[str, Any]], Any]] = None) -> State:
    """Run ReAct with non-recursive steer replanning.

    A steer restarts the logical planning pass without stacking coroutine frames.
    Received history remains in ``state``; missing tool results are closed with
    confirmed progress before the durable steer message is claimed and committed.
    """
    while True:
        try:
            with _runtime_session_path_scope():
                return await _react_node_once(state, emit=emit)
        except _SteerRestartRequested:
            _rollback_steer_partial_turn(state)
            for event in state.pop("_interrupted_tool_events", []):
                await _push_stream_event(state, event, emit=emit)
            consumed = await _consume_steer_messages(state, emit=emit, modes={"interrupt"})
            _reset_steer_control(state)
            # Keep react_iter monotonically increasing across interrupt-steer replanning
            # within the same run so process rows never collide with earlier iterations.
            state["_queued_react_iter_offset"] = max(
                int(state.get("_queued_react_iter_offset") or 0),
                int(state.get("_current_react_iter") or 0),
            )
            if not consumed:
                continue
            state["final_result_retries"] = 0
            state["empty_final_retries"] = 0
            state["repeat_count"] = 0
            state["last_response_content"] = None
            state["last_tool_calls_signature"] = None
            state["reminder_inserted"] = False

def validate_final(state: State) -> State:
    """终稿已由 ReAct 产出；不再调用独立校验模型，仅推送 PASS 占位事件以保持 SSE/UI 兼容。"""
    if state.get("final_printed", False):
        return state
    cleaned = _cleanup_temporary_write_files(state)
    if cleaned:
        state["stream_events"].append(
            {
                "type": "status",
                "content": f"已清理临时文件 {len(cleaned)} 个（运行时 scratch）",
            }
        )
    state["stream_events"].append({"type": "validate_final", "result": "PASS", "reason": ""})
    _persist_state(state)
    return state


def prepare_final_event(state: State) -> State:
    """Prepare the final UI event without running slower finish-side work."""
    # 确保 user_input 存在
    if "user_input" not in state:
        for msg in reversed(state["dialogue"]):
            if isinstance(msg, UserMessage):
                state["user_input"] = msg.content
                break
        else:
            state["user_input"] = ""
        logger.warning("finish: user_input 缺失，已从对话记录中恢复")

    if state.get("final_printed", False):
        return state

    if not state.get("final_response"):
        state["final_response"] = "No result"

    if not state.get("_final_event_prepared"):
        state["stream_events"].append({"type": "final", "content": state["final_response"]})
        state["_final_event_prepared"] = True
    return state


def _strip_think_tags_for_final(text: str) -> str:
    raw = str(text or "")
    raw = re.sub(r"<think\b[^>]*>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE).strip()
    raw = re.sub(r"^\s*<think\b[^>]*>[\s\S]*$", "", raw, flags=re.IGNORECASE).strip()
    raw = re.sub(r"</think\s*>", "", raw, flags=re.IGNORECASE).strip()
    return raw


_TITLE_PLACEHOLDER_NAMES = {"", "新会话", "未命名", "New Chat", "New Session"}
SESSION_TITLE_MAX_CHARS = 100


def _first_user_text_for_title(state: State) -> str:
    for msg in state.get("dialogue", []) or []:
        if isinstance(msg, UserMessage):
            return str(msg.content or "").strip()
    return str(state.get("user_input") or "").strip()


def _session_title_ui_inputs(session_id: str) -> tuple[str, str]:
    """Return the first visible user request and latest visible final answer."""
    loader = getattr(session_manager, "_load_ui_events_for_active_runtime", None)
    if not callable(loader):
        loader = getattr(session_manager, "get_ui_events_for_display", None)
    if not callable(loader):
        return "", ""
    try:
        events = list(loader(session_id) or [])
    except Exception as exc:
        logger.debug(
            "Unable to load persisted title inputs for session=%s: %s",
            session_id,
            exc,
        )
        return "", ""

    first_user = ""
    first_steer = ""
    latest_final = ""
    for event in events:
        if not isinstance(event, dict):
            continue
        event_type = str(event.get("type") or "").strip()
        content = str(event.get("content") or "").strip()
        if event_type in {"user", "human"} and content and not first_user:
            first_user = content
        elif event_type == "user_steer" and content and not first_steer:
            first_steer = content
        elif event_type == "final" and content:
            latest_final = content
    return first_user or first_steer, latest_final


def _session_title_inputs(state: State) -> tuple[str, str]:
    session_id = str(state.get("session_id") or "").strip()
    persisted_first, persisted_final = _session_title_ui_inputs(session_id)
    return (
        persisted_first or _first_user_text_for_title(state),
        persisted_final or str(state.get("final_response") or "").strip(),
    )


def _session_workflow_is_active_for_title(session_id: str) -> bool:
    """Keep a session untitled while an optional workflow remains active."""
    return bool(
        _workflow_callbacks().call("is_active_for_title", str(session_id or ""))
    )


def _normalize_generated_session_title(title: str) -> str:
    text = str(title or "").strip()
    text = re.sub(r"^```(?:text|md|markdown)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    text = re.sub(r"^\s*<think\b[^>]*>[\s\S]*?</think>\s*", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^\s*<think\b[^>]*>[\s\S]*$", "", text, flags=re.IGNORECASE).strip()
    text = text.strip(" \t\r\n\"'`“”‘’《》")
    text = re.sub(r"^[标题：:]+", "", text).strip()
    text = re.sub(r"[\r\n]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:SESSION_TITLE_MAX_CHARS]


def _looks_like_local_path_title(text: str) -> bool:
    s = str(text or "")
    return bool(re.search(r"[A-Za-z]:[\\/]", s) or re.search(r"[/\\].+[/\\]", s))


def _looks_like_reasoning_tag_title(text: str) -> bool:
    s = str(text or "").strip().lower()
    return bool(
        s.startswith("<think")
        or s.startswith("</think")
        or "</think>" in s
        or s.startswith("is. the conversation")
    )


def _session_title_needs_generation(current_name: str, first_user: str) -> bool:
    name = str(current_name or "").strip()
    if name in _TITLE_PLACEHOLDER_NAMES:
        return True
    if _looks_like_reasoning_tag_title(name):
        return True
    user = str(first_user or "").strip()
    if user and name == user[: len(name)] and len(name) <= SESSION_TITLE_MAX_CHARS:
        return True
    if _looks_like_local_path_title(name):
        return True
    return False


def _generate_session_title_with_diagnostics(
    session_id: str,
    first_user: str,
    final_response: str,
    prompt_language: Optional[str] = None,
) -> tuple[str, Optional[Dict[str, int]]]:
    if prompt_language is None:
        try:
            prompt_language = session_manager.get_session_prompt_language(session_id)
        except Exception:
            prompt_language = "zh-CN"
    title_template = (
        load_prompt_template("title_generator", "en")
        if normalize_prompt_language(prompt_language) == "en"
        else load_prompt_template("title_generator")
    )
    title_prompt = title_template.format(
        first_user=first_user,
        final_response=final_response or "",
    )
    def _usable_title(result: Dict[str, Any]) -> bool:
        raw = str(result.get("text") or "").strip()
        normalized = _normalize_generated_session_title(raw)
        return bool(
            normalized
            and not _looks_like_local_path_title(normalized)
            and not _looks_like_reasoning_tag_title(normalized)
            and str(result.get("finish_reason") or "").lower() != "length"
            and str(result.get("status") or "completed").lower() != "incomplete"
            and not str(result.get("refusal") or "").strip()
            and not str(result.get("error") or "").strip()
        )

    result = executor_one_shot_complete(
        [UserMessage(content=title_prompt)],
        session_id=session_id,
        purpose=LLMRequestPurpose.TITLE,
        temperature=0,
        timeout=TITLE_GENERATION_TIMEOUT_SEC,
        response_validator=_usable_title,
        # Title generation is provider-neutral. In particular, never inject a
        # DeepSeek-style `thinking` toggle into a Responses request.
        include_candidate_controls=False,
    )
    raw_title = str(result.get("text") or "").strip()
    candidate = result.get("_myagent_candidate")
    usage = result.get("usage")
    logger.info(
        "生成会话标题返回: session=%s model=%s provider=%s finish_reason=%s content_len=%s usable=true",
        session_id,
        redact_sensitive_tool_text(
            str(candidate.get("model") or "") if isinstance(candidate, dict) else ""
        ),
        str(candidate.get("provider") or "") if isinstance(candidate, dict) else "",
        str(result.get("finish_reason") or "") or None,
        len(raw_title),
    )
    return raw_title, dict(usage) if isinstance(usage, dict) else None


def _fallback_session_title(first_user: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(first_user or ""))
    text = re.sub(r"https?://\S+", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"[A-Za-z]:[\\/]\S+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n\"'`“”‘’《》")
    return _normalize_generated_session_title(text) or "新会话"


def _session_still_exists_for_title(session_id: str) -> bool:
    get_summary = getattr(session_manager, "get_session_summary", None)
    if not callable(get_summary):
        return True
    try:
        return get_summary(session_id) is not None
    except Exception:
        return True


def _run_session_title_generation(
    session_id: str,
    first_user: str,
    final_response: str,
) -> None:
    """Generate and apply a title without participating in the chat run lifecycle."""
    if not _session_still_exists_for_title(session_id):
        return
    if _session_workflow_is_active_for_title(session_id):
        return
    persisted_first, persisted_final = _session_title_ui_inputs(session_id)
    first_user = persisted_first or str(first_user or "").strip()
    final_response = persisted_final or str(final_response or "").strip()
    if not first_user:
        return
    metadata = session_manager._load_metadata(session_id)
    if not _session_title_needs_generation(str(metadata.get("name") or ""), first_user):
        return

    try:
        title, title_usage = _generate_session_title_with_diagnostics(
            session_id,
            first_user,
            final_response,
        )
    except Exception as exc:
        logger.warning("生成会话标题失败: session=%s error=%s", session_id, exc)
        title = _fallback_session_title(first_user)
        title_usage = None

    title = _normalize_generated_session_title(title)
    if not title or _looks_like_local_path_title(title):
        logger.warning("生成会话标题结果不可用，保留当前会话名: %r", title)
        return
    if title_usage:
        logger.info(
            "Session title (executor) tokens: input=%s, output=%s",
            int(title_usage.get("prompt_tokens", 0) or 0),
            int(title_usage.get("completion_tokens", 0) or 0),
        )

    # The user may rename or delete the session while the detached request is
    # running.  Never recreate a deleted session or overwrite a manual rename.
    if not _session_still_exists_for_title(session_id):
        return
    if _session_workflow_is_active_for_title(session_id):
        return
    latest_metadata = session_manager._load_metadata(session_id)
    if not _session_title_needs_generation(
        str(latest_metadata.get("name") or ""),
        first_user,
    ):
        return
    session_manager.set_session_name(session_id, title)


def _session_title_worker() -> None:
    while True:
        session_id, first_user, final_response = _TITLE_GENERATION_QUEUE.get()
        try:
            _run_session_title_generation(session_id, first_user, final_response)
        except Exception:
            logger.exception("后台生成会话标题异常: session=%s", session_id)
        finally:
            with _TITLE_GENERATION_LOCK:
                _TITLE_GENERATION_PENDING.discard(session_id)
            _TITLE_GENERATION_QUEUE.task_done()


def _ensure_session_title_workers_started() -> None:
    global _TITLE_GENERATION_WORKERS_STARTED
    with _TITLE_GENERATION_LOCK:
        if _TITLE_GENERATION_WORKERS_STARTED:
            return
        _TITLE_GENERATION_WORKERS_STARTED = True
        for index in range(TITLE_GENERATION_WORKERS):
            threading.Thread(
                target=_session_title_worker,
                name=f"session-title-{index + 1}",
                daemon=True,
            ).start()


@_runtime_session_path_scope()
def schedule_session_title_generation(state: State) -> bool:
    """Queue title generation once the session has stable title inputs."""
    session_id = str(state.get("session_id") or "").strip()
    if not session_id:
        return False
    if _session_workflow_is_active_for_title(session_id):
        return False
    try:
        metadata = session_manager._load_metadata(session_id)
    except Exception as exc:
        logger.warning("读取会话标题状态失败: session=%s error=%s", session_id, exc)
        return False
    name = str(metadata.get("name") or "").strip()
    if not _session_title_needs_generation(name, ""):
        # An ordinary name may still be the initial user-text placeholder.
        # Compaction and steering mean the current dialogue cannot prove this.
        if len(name) > SESSION_TITLE_MAX_CHARS:
            return False
        prefix_reader = getattr(session_manager, "session_title_user_prefix", None)
        if callable(prefix_reader):
            try:
                prefix = prefix_reader(session_id)
            except Exception:
                logger.debug("Title prefix unavailable for session=%s", session_id, exc_info=True)
                prefix = None
            if prefix and not prefix.startswith(name):
                return False
    first_user, final_response = _session_title_inputs(state)
    if not first_user or not _session_title_needs_generation(name, first_user):
        return False

    with _TITLE_GENERATION_LOCK:
        if session_id in _TITLE_GENERATION_PENDING:
            return False
        _TITLE_GENERATION_PENDING.add(session_id)
    _ensure_session_title_workers_started()
    _TITLE_GENERATION_QUEUE.put(
        (session_id, first_user, final_response)
    )
    return True


def is_session_title_generation_pending(session_id: str) -> bool:
    with _TITLE_GENERATION_LOCK:
        return str(session_id or "").strip() in _TITLE_GENERATION_PENDING


@local_operation("post_final_processing")
def _finish_after_final_sync(state: State, timings: Dict[str, int]) -> State:
    # The title model already runs in the background, but deciding whether to
    # enqueue it can read workflow/metadata files. Keep that work, logging and
    # history finalization off the loop that forwards the committed final.
    started = time.perf_counter()
    with local_step("title_check_after_final"):
        schedule_session_title_generation(state)
    timings["title_check_after_final"] = _timing_ms(started)
    started = time.perf_counter()
    with local_step("history_finish_after_final"):
        state = finish(state)
    timings["finish_after_final"] = _timing_ms(started)
    return state


async def _finish_after_final_off_loop(state: State, timings: Dict[str, int]) -> State:
    started = time.perf_counter()
    # This is awaited selected work, not a detached cleanup task: cancellation
    # must settle its history writer before terminal commit or another turn.
    state = await run_fact_commit(_finish_after_final_sync, state, timings)
    timings["post_final_dispatch_overhead"] = max(
        0, _timing_ms(started)
        - timings["title_check_after_final"] - timings["finish_after_final"],
    )
    return state


def finish(state: State) -> State:
    """最终处理：保存会话并输出最终结果；标题由独立后台任务生成。"""
    state = prepare_final_event(state)

    if state.get("final_printed", False):
        return state

    # 记录 LLM 调用详情及 token 统计（以各步 call 上记录的 usage 为准）
    total_input_tokens = 0
    total_output_tokens = 0
    if state.get("llm_calls"):
        logger.info("=== LLM Call Details ===")
        for index, call in enumerate(state["llm_calls"], 1):
            usage = call.get("usage")
            if usage:
                total_input_tokens += int(usage.get("prompt_tokens", 0) or 0)
                total_output_tokens += int(usage.get("completion_tokens", 0) or 0)

            model = redact_sensitive_tool_text(call.get("model"))
            response = call.get("response") or {}
            if log_safety.payload_enabled():
                logger.info("Model: %s", model)
                logger.info(">>> Agent to LLM:")
                for msg in call.get("request") or []:
                    role = msg.get('role', 'unknown')
                    content = msg.get('content', '')
                    if role in ("user", "user&history"):
                        content = _truncate_xml_content_blocks(content, LOG_TRUNCATE_KEEP_CHARS)
                    else:
                        content = truncate_head_tail(content, LOG_TRUNCATE_KEEP_CHARS)
                    logger.info("  %s: %s", role, content)

                logger.info("<<< LLM Response:")
                if response.get("tool_calls"):
                    logger.info(
                        "  tool_calls: %s",
                        truncate_head_tail(str(response["tool_calls"]), LOG_TRUNCATE_KEEP_CHARS),
                    )
                else:
                    logger.info(
                        "  %s",
                        truncate_head_tail(response.get("content") or '', LOG_TRUNCATE_KEEP_CHARS),
                    )
                logger.info("<<Finish>>")
            else:
                roles = Counter(str(m.get("role", "unknown")) for m in (call.get("request") or []))
                logger.info(
                    "llm_call iter=%s model=%s messages=%s roles=%s content=%s finish=%s tool_calls=%s",
                    index,
                    model,
                    call.get("request_message_count") or len(call.get("request") or []),
                    dict(roles),
                    log_safety.digest(response.get("content") or ""),
                    response.get("finish_reason") or "-",
                    _tool_call_names(response.get("tool_calls")) or "-",
                )
    else:
        logger.info("=== LLM Call Details ===")
        logger.info("(No LLM calls recorded)")

    if state.get("llm_calls"):
        logger.info(
            f"Total tokens: input={total_input_tokens}, output={total_output_tokens}, total={total_input_tokens+total_output_tokens}"
        )
    # 高频计时按 run 聚合后在此收口，避免每个事件一行 JSON。
    flush_local_operation_summary()

    # 终稿：与最后一条 is_assistant_response 同文则只保留一条，标 is_final 并去 is_assistant_response（无重复 agent/llm）
    fr = (state.get("final_response") or "").strip()
    llm2, need_llm = apply_final_dedup_to_messages(state["llm_history"], fr)
    state["llm_history"] = llm2
    _final_ai_kw: Dict[str, Any] = {
        "content": fr,
        "metadata": {"is_final": True},
        "additional_kwargs": build_assistant_additional_kwargs(""),
    }
    if need_llm:
        state["llm_history"].append(AssistantMessage(**_final_ai_kw))
    wm0 = list(state.get("work_messages", []))
    wm2, need_wm = apply_final_dedup_to_messages(wm0, fr)
    state["work_messages"] = wm2
    if need_wm:
        state["work_messages"].append(AssistantMessage(**_final_ai_kw))
    _persist_session_messages_with_model_replace(state, state["llm_history"], "finish")
    state["final_printed"] = True
    return state


# ==================== 流式执行辅助 ====================
def release_session_followup_claim(sid: str, pending_id: str, owner: str, *, committed: bool = False) -> None:
    """A stop during prompt hooks must not leave an unstarted turn claimed."""
    if not pending_id:
        return
    with _STEER_LOCK, _steer_transaction(sid):
        rows = [_normalize_steer_item(row) for row in _load_steer_queue_locked(sid)]
        for row in rows:
            if (row["id"] == pending_id and row.get("after_turn")
                    and row["state"] == "claimed" and row.get("claimed_by") == owner):
                row["state"] = "consumed" if committed else "queued"
                row["claimed_by"] = ""
                row["claimed_at"] = 0
                row["version"] += 1
                row["updated_at"] = time.time()
                _save_steer_queue_locked(sid, _trim_steer_rows(rows))
                break


def _release_pending_queued_turn(state: State) -> None:
    release_session_followup_claim(
        state["session_id"], state.pop("_pending_queued_turn_id", ""),
        str(state.get("_runtime_v2_run_id") or ""),
        committed=state.pop("_queued_turn_committed", False),
    )


@local_operation('queued_turn_handoff', slow_ms=100)
async def _continue_with_queued_turn(state: State, emit, should_stop=None, *, subagent_followup=False) -> bool:
    """Keep the run and transport alive after a complete, persisted answer."""
    sid = state["session_id"]
    if (state.get("_run_error") or state.get("react_limit_reached") or state.get("_queue_continuation_blocked")
            or not state.get("_queue_can_continue", True)
            or not _state_run_has_write_fence(state)
            or (callable(getattr(session_manager, "is_interrupt_requested", None))
                and _state_interrupt_requested(state))
            or (should_stop and should_stop(sid))):
        return False
    if not await _consume_steer_messages(state, emit=emit, after_turn=not subagent_followup):
        return False
    state["_queued_react_iter_offset"] = int(state.get("_current_react_iter") or 0)
    state["final_response"] = ""
    state["final_printed"] = False
    for key in ("_final_event_prepared", "_prompt_turn_cache", "_output_continuation"):
        state.pop(key, None)
    state["final_result_retries"] = state["empty_final_retries"] = 0
    state["repeat_count"] = 0
    state["last_response_content"] = state["last_tool_calls_signature"] = None
    state["reminder_inserted"] = False
    _reset_steer_control(state)
    return True


@local_operation('post_final_handoff', slow_ms=100)
async def _finish_session_end_hooks(state: State, emit, *, mode: str, run_id: str) -> None:
    with local_step('anchor_pending_subagent_results'):
        anchor = getattr(session_manager, 'anchor_pending_subagent_results_for_run', None)
        if callable(anchor):
            anchor(state['session_id'], run_id)
    with local_step('session_end_hook'):
        await _dispatch_state_hook(
            'SessionEnd', state,
            {'matcher_value': mode, 'mode': mode,
             'status': 'failed' if state.get('_run_error') else 'finished'}, emit)


async def astream_events(
    user_input: str,
    session_id: str = None,
    should_stop: Optional[Callable[[str], bool]] = None,
    run_id: Optional[str] = None,
    ui_user_event_type: str = "user",
    ui_user_content: Optional[str] = None,
    context_token_mode: Optional[str] = None,
    user_operation_id: str = "",
    prompt_language: str = "zh-CN",
    user_content: Optional[Any] = None,
    preserve_unread_result: bool = False,
    run_source: str = "",
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    顺序执行 react_node → validate_final（无独立校验 LLM）→ finish，通过队列实时向前端推送事件。
    """
    executor_http_client.interactions.clear()
    im_input = _normalize_run_source(run_source) == "im"
    if im_input:
        from attachments.im import inline_enabled, prepare_im_input
        user_input, user_content = prepare_im_input(user_input, user_content)
        if ui_user_content:
            ui_user_content, _ = prepare_im_input(ui_user_content)
    submitted_user_input = user_input
    pre_run_timings: Dict[str, int] = {}
    run_bootstrap: Optional[Dict[str, Any]] = None
    _t_stream_entry = time.perf_counter()
    runtime_v2_run_id = str(run_id or "").strip() or str(uuid.uuid4())
    logger.info("run_phase astream_entry session=%s run_id=%s", session_id, runtime_v2_run_id)
    init_timings = {}

    # A message can arrive long after the startup pre-warm: the pool drops idle
    # connections after 300 s, and a 310 s gap measured a fresh 371 ms connect.
    # Re-warm on arrival, in a worker thread so it overlaps the prompt build
    # below instead of delaying it, and only when the pool has actually gone
    # cold (no-op otherwise).
    try:
        from agent_harness import schedule_llm_rewarm
        schedule_llm_rewarm()
    except Exception:
        logger.debug("message-time connection re-warm skipped", exc_info=True)

    requested_prompt_language = str(prompt_language or "").strip()
    sid_in = str(session_id or "").strip()
    if sid_in:
        try:
            from session_lifecycle import is_session_deleted

            if is_session_deleted(sid_in):
                raise ValueError(f"Session {sid_in} was deleted")
        except ValueError:
            raise
        except Exception:
            pass
        session_id = sid_in
        if _runtime_v2_is_primary():
            _t_bootstrap = time.perf_counter()
            run_bootstrap = await asyncio.to_thread(_load_runtime_v2_run_bootstrap, session_id)
            key_context = str(run_bootstrap.get("context_summary") or "")
            _pre_api_timing_mark(pre_run_timings, "load_run_bootstrap", _t_bootstrap)
        else:
            key_context = _load_key_context_for_run(session_id)
    else:
        session_id, _, _, _, key_context, _metadata = (
            session_manager.get_or_create_session(session_id)
        )
    init_timings["session_bootstrap"] = _timing_ms(_t_stream_entry)
    _t_pre = time.perf_counter()
    if requested_prompt_language:
        prompt_language = normalize_prompt_language(requested_prompt_language)
    else:
        try:
            prompt_language = session_manager.get_session_prompt_language(session_id)
        except Exception:
            prompt_language = "zh-CN"
    try:
        session_manager.set_session_prompt_language(session_id, prompt_language)
    except Exception:
        logger.debug("Unable to persist prompt language for session=%s", session_id, exc_info=True)
    init_timings["language"] = _timing_ms(_t_pre)
    plugin_command_context = ""
    _t_plugin_dispatch = time.perf_counter()
    try:
        from agent_extensions import dispatch_plugin_command

        # Only slash commands consume a workspace context. Looking up a
        # missing session can otherwise trigger recursive directory discovery.
        is_command = str(user_input or "").startswith("/") and not str(user_input).startswith("//")
        session_root = str(await asyncio.to_thread(session_work_dir, session_id)) if is_command else ""
        command_result = await dispatch_plugin_command(
            user_input,
            {
                "session_id": session_id,
                "run_id": runtime_v2_run_id,
                "project_root": session_root,
                "workspace_root": session_root,
                "app_root": str(PROJECT_ROOT),
                "shared_root": str(WORK_DIR),
                "prompt_language": prompt_language,
            },
        )
        logger.info(
            "run_phase plugin_dispatch_done session=%s ms=%s matched=%s",
            session_id,
            int(max(0.0, (time.perf_counter() - _t_plugin_dispatch) * 1000)),
            bool(command_result.get("matched")),
        )
        if command_result.get("matched"):
            user_input = str(command_result.get("prompt") or "")
            plugin_command_context = str(
                command_result.get("additional_context") or ""
            ).strip()
            if ui_user_content is None:
                ui_user_content = submitted_user_input
    except Exception as exc:
        logger.exception("Plugin command dispatch failed")
        yield {"type": "error", "content": f"Plugin command failed: {exc}"}
        return
    init_timings["plugin_dispatch"] = _timing_ms(_t_plugin_dispatch)
    _t_prompt_hook = time.perf_counter()
    prompt_hook_context = plugin_command_context
    try:
        # UserPromptSubmit runs before the main state/runner exists. Pump its
        # approval events through this generator so the UI can resolve them
        # before any Hook-controlled process starts.
        change_review_turn_id = (
            runtime_v2_run_id
            if str(ui_user_event_type or "") != "user_steer"
            else (_latest_official_user_turn_id(session_id) or runtime_v2_run_id)
        )
        pre_hook_state: Dict[str, Any] = {
            "session_id": session_id,
            "user_input": user_input,
            "stream_events": [],
            "_runtime_v2_run_id": runtime_v2_run_id,
            "_change_review_turn_id": change_review_turn_id,
            "_submitted_user_input": submitted_user_input,
        }
        pre_hook_events: asyncio.Queue = asyncio.Queue()
        prompt_hook_task = asyncio.create_task(
            _dispatch_state_hook(
                "UserPromptSubmit",
                pre_hook_state,
                {
                    "matcher_value": user_input,
                    "input": {"prompt": user_input},
                },
                emit=pre_hook_events.put,
            )
        )
        # Queue completion behind any approvals already emitted. No polling
        # timeout on a quiet hook, and only one pending waiter on cancellation.
        hook_finished = object()
        prompt_hook_task.add_done_callback(lambda _: pre_hook_events.put_nowait(hook_finished))
        try:
            while True:
                pre_hook_event = await pre_hook_events.get()
                if pre_hook_event is hook_finished:
                    break
                yield pre_hook_event
            prompt_hook = await prompt_hook_task
        finally:
            if not prompt_hook_task.done():
                prompt_hook_task.cancel()
                await asyncio.gather(prompt_hook_task, return_exceptions=True)
        logger.info(
            "run_phase prompt_hook_done session=%s ms=%s blocked=%s",
            session_id,
            _timing_ms(_t_prompt_hook),
            bool(getattr(prompt_hook, "blocked", False)),
        )
        if prompt_hook.updated_input is not None:
            user_input = str(
                prompt_hook.updated_input.get("prompt", prompt_hook.updated_input.get("user_input", user_input))
            )
        hook_context = str(prompt_hook.additional_context or "").strip()
        prompt_hook_context = "\n".join(
            item for item in (plugin_command_context, hook_context) if item
        )
        if prompt_hook.blocked or prompt_hook.should_pause or prompt_hook.requires_approval:
            reason = _hook_decision_reason(
                prompt_hook,
                "UserPromptSubmit Hook rejected this prompt.",
            )
            yield {"type": "error", "content": f"Hook stopped the prompt: {reason}"}
            return
    except Exception as exc:
        logger.exception("UserPromptSubmit Hook dispatch failed")
        yield {"type": "error", "content": f"Hook dispatch failed: {exc}"}
        return
    init_timings["prompt_hook"] = _timing_ms(_t_prompt_hook)
    _t_pre = time.perf_counter()
    setup_logging(user_input, session_id or "")
    init_timings["logging"] = _timing_ms(_t_pre)
    _t_history = time.perf_counter()
    if run_bootstrap is not None:
        llm_history_dicts = list(run_bootstrap.get("messages") or [])
    else:
        _t_pre = time.perf_counter()
        llm_history_dicts = _load_model_history_dicts_v2_primary(session_id, reconcile_legacy=True)
        _pre_api_timing_mark(pre_run_timings, "load_model_history", _t_pre)
    _t_pre = time.perf_counter()
    work_messages_dicts = _load_work_history_dicts_for_run(session_id)
    _pre_api_timing_mark(pre_run_timings, "load_work_messages", _t_pre)

    _t_pre = time.perf_counter()
    history_state = {}
    prev_work_messages = [_dict_to_message(m) for m in visible_history(work_messages_dicts, session_id, state=history_state)]
    prev_llm_history = [_dict_to_message(m) for m in visible_history(llm_history_dicts, session_id, state=history_state)]
    _pre_api_timing_mark(pre_run_timings, "decode_histories", _t_pre)
    init_timings["history"] = _timing_ms(_t_history)
    _t_pre = time.perf_counter()
    from attachments.admission import AdmissionContext, admit_content_async
    from attachments import get_attachment_store
    # 内联图片/路径图片的准入要解码并归一化（12MP 约 1.6s），必须离开事件循环。
    admitted_content = await admit_content_async(
        user_content if isinstance(user_content, list) else user_input,
        AdmissionContext(get_attachment_store(WORK_DIR), inline_local=im_input and inline_enabled()),
        scan_paths=True,
        scan_remote=True,
    )
    init_timings["attachment_admission"] = _timing_ms(_t_pre)
    _t_pre = time.perf_counter()
    if str(ui_user_event_type or "") == "user_steer" and _should_tag_user_steer(
        run_source,
        operation_id=user_operation_id,
    ):
        admitted_content = _prepend_user_steer_tag(admitted_content)
    user_message = UserMessage(content=admitted_content)
    context_token_mode = get_context_token_mode(context_token_mode)

    new_work_messages = prev_work_messages + [user_message]
    new_llm_history = prev_llm_history + [user_message]
    if prompt_hook_context:
        prompt_context_message = SystemMessage(
            content=f"[Hook additional context · UserPromptSubmit]\n{prompt_hook_context}"
        )
        new_work_messages.append(prompt_context_message)
        new_llm_history.append(prompt_context_message)
    workflow_note = _workflow_callbacks().call("continuation_message", session_id)
    if workflow_note is not None:
        new_work_messages.append(workflow_note)
        new_llm_history.append(workflow_note)
    state: State = {
        **history_state,
        "dialogue": derive_dialogue_from_assistant_history(new_llm_history),
        "work_messages": new_work_messages,
        "llm_history": new_llm_history,
        "user_input": user_input,
        "final_response": "",
        "stream_events": [],
        "final_printed": False,
        "session_id": session_id,
        "llm_calls": [],
        "key_context": key_context,
        "_runtime_v2_run_id": runtime_v2_run_id,
        "_run_source": _normalize_run_source(run_source),
        "_change_review_turn_id": change_review_turn_id,
        "_submitted_user_input": submitted_user_input,
        "_tool_review_assistant_context": [],
        "_tool_review_user_followups": [],
        "_pre_run_timings": pre_run_timings,
        "_astream_entry_perf": _t_stream_entry,
        "_context_token_mode": context_token_mode,
        "_prompt_language": prompt_language,
    }
    _workflow_callbacks().call("initialize_state", state, prev_work_messages)
    state["_runtime_v2_turn_id"] = str(user_operation_id or "").strip() or runtime_v2_run_id
    _workflow_callbacks().call("capture_dialogue",
        state,
        "user",
        user_message.content,
        kind="question",
    )
    init_timings["initialize_state"] = _timing_ms(_t_pre)

    def acquire_run():
        started = time.perf_counter()
        state["_steer_control"] = _register_steer_run_control(session_id, runtime_v2_run_id)
        init_timings["register_fence"] = _timing_ms(started)
        started = time.perf_counter()
        session_manager.clear_interrupt(session_id, runtime_v2_run_id)
        init_timings["clear_interrupt"] = _timing_ms(started)

    try:
        await run_fact_commit(acquire_run, trace_state=state)
        steer_control = state["_steer_control"]
        _t_pre = time.perf_counter()
        from execution_services.integration import resume_execution
        await resume_execution(session_id)
        init_timings["resume_execution"] = _timing_ms(_t_pre)
    except BaseException:
        if "_steer_control" in state:
            _clear_steer_run_control(session_id, state["_steer_control"])
        raise

    queue: asyncio.Queue = asyncio.Queue()
    consumer_attached = True
    runtime_lifecycle = _RuntimeV2RunLifecycle(
        session_id,
        runtime_v2_run_id,
        "chat",
    )

    process_timing = UiProcessTiming()

    def _set_state(new_state: State) -> None:
        nonlocal state
        state = new_state

    def _detach_consumer() -> None:
        nonlocal consumer_attached
        consumer_attached = False

    emit = _build_stream_event_emitter(
        get_state=lambda: state,
        session_id=session_id,
        run_id=runtime_v2_run_id,
        mode="chat",
        runtime_lifecycle=runtime_lifecycle,
        queue=queue,
        is_consumer_attached=lambda: consumer_attached,
        process_timing=process_timing,
    )
    power_guard = AgentRunPowerGuard()

    async def on_runtime_resume(resume: RuntimeResume) -> None:
        state["_accumulated_suspend_seconds"] = power_guard.monitor.accumulated_suspend_seconds
        stage = str(state.get("_runtime_stage") or "unknown")
        payload = {
            "gap_seconds": round(resume.gap_seconds, 3),
            "suspended_seconds": round(resume.suspended_seconds, 3),
            "accumulated_suspend_seconds": round(power_guard.monitor.accumulated_suspend_seconds, 3),
            "previous_stage": stage,
            "cause": resume.cause,
        }
        logger.warning(
            "runtime_resumed session=%s run_id=%s suspended_seconds=%.3f previous_stage=%s",
            session_id,
            runtime_v2_run_id,
            resume.suspended_seconds,
            stage,
        )
        if resume.cause != "system_sleep":
            # A Python watchdog thread can itself be delayed by GIL/CPU
            # starvation.  That is useful diagnostics, but it is not reliable
            # evidence that the process was externally suspended and must not
            # be presented to the user as a resume event.
            logger.info(
                "runtime_watchdog_delay_suppressed session=%s run_id=%s gap_seconds=%.3f",
                session_id,
                runtime_v2_run_id,
                resume.gap_seconds,
            )
            power_guard.monitor.mark_progress()
            return
        await runtime_lifecycle.commit("runtime_resumed", payload)
        await emit({
            "type": "runtime_resumed",
            "content": (
                "检测到系统睡眠约 %.0f 秒，任务已恢复"
                if resume.cause == "system_sleep"
                else "检测到 Agent 进程暂停约 %.0f 秒，任务已恢复"
            ) % resume.suspended_seconds,
            "ephemeral": True,
            **payload,
        })
        power_guard.monitor.mark_progress()

    async def run_body() -> None:
        nonlocal state
        await power_guard.start(on_runtime_resume)
        _t_metrics = time.perf_counter()
        await run_fact_commit(
            execution_metrics.start_run, session_id, runtime_v2_run_id,
            "chat", user_input, trace_state=state,
        )
        init_timings["start_metrics"] = _timing_ms(_t_metrics)
        _pipeline_timing_log("run_init_timing", session_id, init_timings,
                             run_id=runtime_v2_run_id, wall_ms=_timing_ms(_t_stream_entry))
        state["_run_start_perf"] = time.perf_counter()
        logger.info(
            "run_phase runner_started session=%s since_entry_ms=%s",
            session_id,
            int(max(0.0, (state["_run_start_perf"] - _t_stream_entry) * 1000)),
        )
        # 用户气泡由前端已画；此处只写入与流顺序一致的持久化，供刷新与 SSE 同源
        run_start_timings: Dict[str, int] = {}
        _t_run_start = time.perf_counter()
        run_started_payload: Dict[str, Any] = {"mode": "chat"}
        if state.get("_run_source"):
            run_started_payload["source"] = state["_run_source"]
        await runtime_lifecycle.commit("run_started", run_started_payload)
        from agent_subagent_sync import start_manual_subagent_run
        await start_manual_subagent_run(session_manager, state)
        run_start_timings["mirror_run_started"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log(
            "run_start_step_timing",
            session_id,
            "mirror_run_started",
            run_start_timings["mirror_run_started"],
            run_id=runtime_v2_run_id,
            mode="chat",
        )
        _t_run_start = time.perf_counter()
        user_ui_type = "user_steer" if str(ui_user_event_type or "") == "user_steer" else "user"
        user_ui_event = {"type": user_ui_type, "content": ui_user_content if ui_user_content is not None else user_input}
        if str(user_operation_id or "").strip():
            user_ui_event["operation_id"] = str(user_operation_id).strip()
        from attachments.request_budget import walk_images
        from attachments.content import redact_image_payloads
        user_ui_event["content"] = redact_image_payloads(user_ui_event["content"])
        user_attachments = [block["attachment"] for block in walk_images(user_message.content)]
        if user_attachments:
            user_ui_event["attachments"] = user_attachments
        if user_ui_type == "user_steer":
            user_ui_event["steer"] = True
        if preserve_unread_result:
            user_ui_event["preserve_unread_result"] = True

        def commit_turn():
            with local_step("user_turn_commit"):
                return _runtime_v2_commit_user_turn(
                    state, user_message,
                    ui_content=str(user_ui_event.get("content") or ""),
                    ui_type=user_ui_type,
                    operation_id=str(user_operation_id or "").strip(),
                    ui_metadata={"preserve_unread_result": True} if preserve_unread_result else None,
                )

        atomic_user_turn = await run_fact_commit(commit_turn, trace_state=state)
        if state.pop("_last_user_turn_was_deduplicated", False):
            # The original commit survived, but its inbox acknowledgement
            # did not. Drop the speculative second copy built at startup.
            history = await asyncio.to_thread(_load_runtime_v2_model_history_dicts, session_id)
            restored = [_dict_to_message(message) for message in visible_history(history, session_id, state=state)]
            state["llm_history"] = restored + new_llm_history[len(prev_llm_history) + 1:]
            state["work_messages"] = restored + new_work_messages[len(prev_work_messages) + 1:]
            state["dialogue"] = derive_dialogue_from_assistant_history(state["llm_history"])
        if not atomic_user_turn:
            _runtime_v2_append_model_message(state, user_message)
        user_turn_seq = int(state.get("_runtime_v2_user_turn_seq") or 0)
        if user_ui_type == "user" and user_turn_seq > 0 and consumer_attached:
            user_receipt_payload: Dict[str, Any] = {}
            if str(user_operation_id or "").strip():
                user_receipt_payload["operation_id"] = str(user_operation_id).strip()
            await queue.put({
                "protocol": "runtime_v2",
                "seq": user_turn_seq,
                "runtime_seq": user_turn_seq,
                "session_id": session_id,
                "run_id": runtime_v2_run_id,
                "skip_ui": True,
                "runtime_event": {
                    "type": "user_turn_committed",
                    "seq": user_turn_seq,
                    "payload": user_receipt_payload,
                },
            })
        if str(user_operation_id or "").strip():
            transition_session_steer(
                session_id,
                str(user_operation_id).strip(),
                {"restarting", "claimed", "interrupting", "queued"},
                "consumed",
                consumed_by=runtime_v2_run_id,
                consumed_at=time.time(),
            )
        run_start_timings["append_user_model"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log(
            "run_start_step_timing",
            session_id,
            "append_user_model",
            run_start_timings["append_user_model"],
            run_id=runtime_v2_run_id,
            mode="chat",
        )
        _t_run_start = time.perf_counter()
        await emit({"type": "run_started", "run_id": runtime_v2_run_id, "ephemeral": True})
        run_start_timings["emit_run_started"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log(
            "run_start_step_timing",
            session_id,
            "emit_run_started",
            run_start_timings["emit_run_started"],
            run_id=runtime_v2_run_id,
            mode="chat",
        )
        _t_run_start = time.perf_counter()
        if not atomic_user_turn:
            session_manager.append_ui_event(session_id, user_ui_event)
        run_start_timings["append_user_ui"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log(
            "run_start_step_timing",
            session_id,
            "append_user_ui",
            run_start_timings["append_user_ui"],
            run_id=runtime_v2_run_id,
            mode="chat",
            user_event_type=user_ui_type,
        )
        _t_run_start = time.perf_counter()
        session_start_hook = await _dispatch_state_hook(
            "SessionStart",
            state,
            {"matcher_value": "chat", "mode": "chat"},
            emit,
        )
        if session_start_hook.additional_context:
            _append_hook_context(state, session_start_hook.additional_context, "SessionStart")
        if (
            session_start_hook.blocked
            or session_start_hook.should_pause
            or session_start_hook.requires_approval
        ):
            session_start_reason = _hook_decision_reason(
                session_start_hook,
                "SessionStart Hook stopped the run.",
            )
            await _workflow_callbacks().call_async("pause", state, session_start_reason, emit)
            raise RuntimeError(session_start_reason)
        run_start_timings["session_start_hook"] = _timing_ms(_t_run_start)
        _t_run_start = time.perf_counter()
        await _workflow_callbacks().call_async("completion_boundary", state, emit)
        run_start_timings["completion_boundary"] = _timing_ms(_t_run_start)
        _t_run_start = time.perf_counter()
        state["_start_status_perf"] = _t_run_start
        await emit({"type": "status", "content": "New Agent Loop Start"})
        run_start_timings["emit_start_status"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log(
            "run_start_step_timing",
            session_id,
            "emit_start_status",
            run_start_timings["emit_start_status"],
            run_id=runtime_v2_run_id,
            mode="chat",
        )
        _pipeline_timing_log(
            "run_start_timing",
            session_id,
            run_start_timings,
            run_id=runtime_v2_run_id,
            entry_to_status_ms=round((state["_start_status_perf"] - _t_stream_entry) * 1000),
            user_event_type=user_ui_type,
        )
        state = await _run_react_and_final_pipeline(
            state,
            set_state=_set_state,
            session_id=session_id,
            run_id=runtime_v2_run_id,
            mode="chat",
            emit=emit,
            should_stop=should_stop,
        )

    async for item in _stream_managed_agent_run(
        run_body=run_body,
        get_state=lambda: state,
        session_id=session_id,
        run_id=runtime_v2_run_id,
        mode="chat",
        continuation=False,
        runtime_lifecycle=runtime_lifecycle,
        power_guard=power_guard,
        steer_control=steer_control,
        emit=emit,
        queue=queue,
        should_stop=should_stop,
        is_consumer_attached=lambda: consumer_attached,
        detach_consumer=_detach_consumer,
    ):
        yield item


async def astream_events_continuation(
    session_id: str,
    should_stop: Optional[Callable[[str], bool]] = None,
    require_pending_subagents: bool = True,
    recovery_reason: str = "",
    run_id: Optional[str] = None,
    prompt_language: Optional[str] = None,
    continuation_source: str = "subagent",
    run_source: str = "",
    subagent_batch: Optional[List[str]] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Continue an existing Agent run without appending a user bubble.

    ``continuation_source`` keeps optional workflows, interrupted-run recovery,
    and subagent continuation distinct in the user-visible start status.
    """
    executor_http_client.interactions.clear()

    sid = (session_id or "").strip()
    if not sid:
        return
    if require_pending_subagents and not session_manager.can_continue_after_subagents(sid):
        return

    session_id = sid
    if prompt_language:
        prompt_language = normalize_prompt_language(prompt_language)
    else:
        try:
            prompt_language = normalize_prompt_language(
                session_manager.get_session_prompt_language(session_id)
            )
        except Exception:
            prompt_language = "zh-CN"
    key_context = _load_key_context_for_run(session_id)
    continuation_source = str(continuation_source or "subagent").strip().lower()
    is_workflow_continuation = continuation_source not in {"", "recovery", "subagent"}
    is_recovery_continuation = continuation_source == "recovery"
    setup_logging(
        f"[workflow-continuation:{continuation_source}]" if is_workflow_continuation else (
            "[recovery-continuation]" if is_recovery_continuation else "[subagent-continuation]"
        ),
        session_id,
    )
    pre_run_timings: Dict[str, int] = {}
    _t_pre = time.perf_counter()
    if _runtime_v2_is_primary():
        runtime_v2_llm_history_dicts = _load_runtime_v2_model_history_dicts(session_id)
        if not runtime_v2_llm_history_dicts:
            logger.warning(
                "Runtime V2 continuation skipped because model projection is empty: session=%s",
                session_id,
            )
            return
        llm_history_dicts = runtime_v2_llm_history_dicts
    else:
        session_manager.reconcile_llm_work_to_ui_user_count(session_id)
        llm_history_dicts = _load_model_history_dicts_v2_primary(session_id, reconcile_legacy=False)
    _pre_api_timing_mark(pre_run_timings, "load_model_history", _t_pre)
    _t_pre = time.perf_counter()
    work_messages_dicts = _load_work_history_dicts_for_run(session_id)
    _pre_api_timing_mark(pre_run_timings, "load_work_messages", _t_pre)

    _t_pre = time.perf_counter()
    history_state = {}
    prev_work_messages = [_dict_to_message(m) for m in visible_history(work_messages_dicts, session_id, state=history_state)]
    prev_llm_history = [_dict_to_message(m) for m in visible_history(llm_history_dicts, session_id, state=history_state)]
    _pre_api_timing_mark(pre_run_timings, "decode_histories", _t_pre)
    prior_work_messages_for_judge = list(prev_work_messages)

    if str(recovery_reason or "").strip():
        recovery_note = SystemMessage(content=(
            "[Runtime recovery] The previous run stopped unexpectedly and is now resuming. "
            "Continue from the persisted state. Before repeating any write, external side effect, "
            "message send, purchase, or destructive action whose completion is uncertain, first "
            "inspect or verify whether it already succeeded. Do not duplicate an uncertain side effect."
        ))
        prev_work_messages.append(recovery_note)
        prev_llm_history.append(recovery_note)

    workflow_note = _workflow_callbacks().call("continuation_message", session_id)
    if workflow_note is not None:
        prev_work_messages.append(workflow_note)
        prev_llm_history.append(workflow_note)

    user_input = ""
    for msg in reversed(prev_llm_history):
        if isinstance(msg, UserMessage):
            user_input = msg.content
            break

    runtime_v2_run_id = str(run_id or "").strip() or str(uuid.uuid4())

    state: State = {
        **history_state,
        "dialogue": derive_dialogue_from_assistant_history(prev_llm_history),
        "work_messages": prev_work_messages,
        "llm_history": prev_llm_history,
        "user_input": user_input,
        "final_response": "",
        "stream_events": [],
        "final_printed": False,
        "session_id": session_id,
        "llm_calls": [],
        "key_context": key_context,
        "_runtime_v2_run_id": runtime_v2_run_id,
        "_run_source": _normalize_run_source(run_source) or _latest_chat_run_source(session_id),
        "_subagent_batch": subagent_batch,
        "_change_review_turn_id": _latest_official_user_turn_id(session_id) or runtime_v2_run_id,
        "_tool_review_assistant_context": [],
        "_tool_review_user_followups": [],
        "_pre_run_timings": pre_run_timings,
        "_prompt_language": prompt_language,
    }
    _workflow_callbacks().call(
        "initialize_state", state, prior_work_messages_for_judge
    )
    steer_control = _register_steer_run_control(session_id, runtime_v2_run_id)
    state["_steer_control"] = steer_control
    try:
        session_manager.clear_interrupt(session_id, runtime_v2_run_id)
    except BaseException:
        _clear_steer_run_control(session_id, steer_control)
        raise

    queue: asyncio.Queue = asyncio.Queue()
    consumer_attached = True
    runtime_lifecycle = _RuntimeV2RunLifecycle(
        session_id,
        runtime_v2_run_id,
        "continuation",
    )

    process_timing = UiProcessTiming()

    def _set_state(new_state: State) -> None:
        nonlocal state
        state = new_state

    def _detach_consumer() -> None:
        nonlocal consumer_attached
        consumer_attached = False

    emit = _build_stream_event_emitter(
        get_state=lambda: state,
        session_id=session_id,
        run_id=runtime_v2_run_id,
        mode="continuation",
        runtime_lifecycle=runtime_lifecycle,
        queue=queue,
        is_consumer_attached=lambda: consumer_attached,
        process_timing=process_timing,
    )
    power_guard = AgentRunPowerGuard()

    async def on_runtime_resume(resume: RuntimeResume) -> None:
        state["_accumulated_suspend_seconds"] = power_guard.monitor.accumulated_suspend_seconds
        stage = str(state.get("_runtime_stage") or "unknown")
        payload = {
            "gap_seconds": round(resume.gap_seconds, 3),
            "suspended_seconds": round(resume.suspended_seconds, 3),
            "accumulated_suspend_seconds": round(power_guard.monitor.accumulated_suspend_seconds, 3),
            "previous_stage": stage,
            "cause": resume.cause,
        }
        logger.warning(
            "runtime_resumed session=%s run_id=%s suspended_seconds=%.3f previous_stage=%s",
            session_id,
            runtime_v2_run_id,
            resume.suspended_seconds,
            stage,
        )
        if resume.cause != "system_sleep":
            logger.info(
                "runtime_watchdog_delay_suppressed session=%s run_id=%s gap_seconds=%.3f mode=continuation",
                session_id,
                runtime_v2_run_id,
                resume.gap_seconds,
            )
            power_guard.monitor.mark_progress()
            return
        await runtime_lifecycle.commit("runtime_resumed", payload)
        await emit({
            "type": "runtime_resumed",
            "content": (
                "System resumed after approximately %.0f seconds of sleep"
                if resume.cause == "system_sleep"
                else "Agent process resumed after approximately %.0f seconds"
            ) % resume.suspended_seconds,
            "ephemeral": True,
            **payload,
        })
        power_guard.monitor.mark_progress()

    async def run_body() -> None:
        nonlocal state
        await power_guard.start(on_runtime_resume)
        execution_metrics.start_run(
            session_id,
            runtime_v2_run_id,
            "continuation",
            str(state.get("user_input") or ""),
        )
        state["_run_start_perf"] = time.perf_counter()
        run_start_timings: Dict[str, int] = {}
        _t_run_start = time.perf_counter()
        run_started_payload: Dict[str, Any] = {"mode": "continuation"}
        if state.get("_run_source"):
            run_started_payload["source"] = state["_run_source"]
        if continuation_source:
            run_started_payload["continuation_source"] = continuation_source
        await runtime_lifecycle.commit("run_started", run_started_payload)
        from agent_subagent_sync import start_manual_subagent_run
        await start_manual_subagent_run(session_manager, state)
        run_start_timings["mirror_run_started"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log("run_start_step_timing", session_id, "mirror_run_started", run_start_timings["mirror_run_started"], run_id=runtime_v2_run_id, mode="continuation")
        _t_run_start = time.perf_counter()
        await emit({"type": "run_started", "ephemeral": True})
        run_start_timings["emit_run_started"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log("run_start_step_timing", session_id, "emit_run_started", run_start_timings["emit_run_started"], run_id=runtime_v2_run_id, mode="continuation")
        session_start_hook = await _dispatch_state_hook(
            "SessionStart",
            state,
            {"matcher_value": "continuation", "mode": "continuation"},
            emit,
        )
        if session_start_hook.additional_context:
            _append_hook_context(state, session_start_hook.additional_context, "SessionStart")
        if (
            session_start_hook.blocked
            or session_start_hook.should_pause
            or session_start_hook.requires_approval
        ):
            session_start_reason = _hook_decision_reason(
                session_start_hook,
                "SessionStart Hook stopped continuation.",
            )
            await _workflow_callbacks().call_async("pause", state, session_start_reason, emit)
            raise RuntimeError(session_start_reason)

        await _workflow_callbacks().call_async("completion_boundary", state, emit)
        if is_workflow_continuation:
            await _workflow_callbacks().call_async("before_continue", state, emit)
        _t_run_start = time.perf_counter()
        await emit({
            "type": "status",
            "content": "Workflow continuation started" if is_workflow_continuation else (
                "任务已恢复，流程重启" if is_recovery_continuation else "Subagent Continuation Start"
            ),
            "ephemeral": True,
        })
        run_start_timings["emit_start_status"] = _timing_ms(_t_run_start)
        _pipeline_step_timing_log("run_start_step_timing", session_id, "emit_start_status", run_start_timings["emit_start_status"], run_id=runtime_v2_run_id, mode="continuation")
        _pipeline_timing_log(
            "run_start_timing",
            session_id,
            run_start_timings,
            run_id=runtime_v2_run_id,
            mode="continuation",
        )
        state = await _run_react_and_final_pipeline(
            state,
            set_state=_set_state,
            session_id=session_id,
            run_id=runtime_v2_run_id,
            mode="continuation",
            emit=emit,
            should_stop=should_stop,
        )

    async for item in _stream_managed_agent_run(
        run_body=run_body,
        get_state=lambda: state,
        session_id=session_id,
        run_id=runtime_v2_run_id,
        mode="continuation",
        continuation=True,
        runtime_lifecycle=runtime_lifecycle,
        power_guard=power_guard,
        steer_control=steer_control,
        emit=emit,
        queue=queue,
        should_stop=should_stop,
        is_consumer_attached=lambda: consumer_attached,
        detach_consumer=_detach_consumer,
    ):
        yield item
