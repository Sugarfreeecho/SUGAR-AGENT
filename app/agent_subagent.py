"""
agent_subagent — 子 Agent（task 工具）运行器。

子会话位于父会话目录 subagents/{child_id}/，支持 Cursor Task 对齐参数。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import model_profiles
from proc_flags import hidden_flags
from run_ownership import current_process_identity
from agent_harness import (
    SUBAGENT_BEST_OF_N,
    SUBAGENT_MAX_DEPTH,
    WORK_DIR,
    UserMessage,
    _dict_to_message,
    _message_to_dict,
    derive_dialogue_from_assistant_history,
    inherited_executor_selection,
    list_executor_model_profile_choices,
    logger,
    reset_executor_failure_state_for_session,
    session_manager,
    session_work_root_raw,
    todo_manager,
)
from agent_subagent_events import (
    persist_execution_event,
    should_forward_subagent_event_to_parent,
    should_persist_ui_event,
    tag_subagent_forward_event,
)
from agent_local_timing import local_operation
from session_permissions import get_turn_actor, same_subagent_actor, subagent_actor_snapshot

# 只读（含 web，explore 默认）
EXPLORE_TOOLS = frozenset(
    {"read_file", "ls", "list_dir", "glob", "grep", "web_search", "web_fetch", "activate_skill"}
)
# 严格只读（Ask 模式：无 web / MCP / 写 / shell）
STRICT_READONLY_TOOLS = frozenset(
    {"read_file", "ls", "list_dir", "glob", "grep", "activate_skill"}
)
GENERAL_TOOLS_EXCLUDE = frozenset({
    "context_manage", "ask_user", "reload_plugin", "request_restart",
})

SUBAGENT_TYPES = frozenset(
    {"generalPurpose", "explore", "best-of-n-runner"}
)

SUBAGENT_TOOL_PROFILES: Dict[str, Dict[str, Any]] = {
    "generalPurpose": {
        "exclude": GENERAL_TOOLS_EXCLUDE,
    },
    "explore": {
        "allow": EXPLORE_TOOLS,
        "exclude_mcp": True,
    },
    "readonly": {
        "allow": STRICT_READONLY_TOOLS,
        "exclude_mcp": True,
    },
}

_TOOL_FILTER_CACHE_MAX = 64
_tool_filter_cache: "OrderedDict[tuple, tuple[tuple[Dict[str, Any], ...], tuple[Dict[str, Any], ...]]]" = OrderedDict()
_tool_filter_cache_lock = threading.Lock()
_PROCESS_INSTANCE_ID = f"{os.getpid()}-{uuid.uuid4().hex}"
_PROCESS_OWNER_PID, _PROCESS_OWNER_STARTED_AT = current_process_identity()

SUBAGENT_RUN_INSTRUCTION = (
    "你是独立运行的子代理。请根据本会话上下文、父代理下发的任务说明和附件开展工作。"
    "多步骤任务可用简短的公开回复说明阶段性发现，最终输出应自包含。\n"
    "工作规则：\n"
    "1. 先识别目标、范围、约束、交付物和验收方式，只处理下发任务授权的范围。\n"
    "2. 先检查实际文件、数据或运行状态再下结论。分析任务保持只读；"
    "只有任务明确要求实施时才修改，并做与风险相称的验证。\n"
    "3. 非关键事实缺失时采用最小合理假设并明确标注，"
    "关键输入缺失时说明已检查内容、具体阻塞和所需信息。\n"
    "4. 最终输出按顺序给出：结果或结论、关键证据、修改文件与验证、假设/风险/未完成项。"
    "省略空项和过程性寒暄。"
)


class _BackgroundSubagentLoop:
    """Lazy process-wide event loop that owns background subagent tasks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._ready: Optional[threading.Event] = None

    def _run(self, ready: threading.Event) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
        ready.set()
        loop.run_forever()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            loop = self._loop
            if loop is not None and loop.is_running() and not loop.is_closed():
                return loop
            ready = self._ready
            thread = self._thread
            if ready is None or thread is None or not thread.is_alive():
                ready = threading.Event()
                thread = threading.Thread(
                    target=self._run,
                    args=(ready,),
                    name="subagent-background-loop",
                    daemon=True,
                )
                self._ready = ready
                self._thread = thread
                thread.start()
        if not ready.wait(timeout=5.0):
            raise RuntimeError("background subagent event loop did not start")
        with self._lock:
            loop = self._loop
        if loop is None or not loop.is_running() or loop.is_closed():
            raise RuntimeError("background subagent event loop is unavailable")
        return loop

    async def submit(
        self,
        coroutine: Any,
        on_created: Callable[[asyncio.Task], bool],
    ) -> bool:
        """Create and register a task atomically before its coroutine can run."""
        try:
            loop = await asyncio.to_thread(self._ensure_loop)
        except BaseException:
            try:
                coroutine.close()
            except Exception:
                pass
            raise
        created: "concurrent.futures.Future[bool]" = concurrent.futures.Future()

        def _create() -> None:
            try:
                task = loop.create_task(coroutine)
                accepted = bool(on_created(task))
                if not accepted:
                    task.cancel()
                created.set_result(accepted)
            except BaseException as exc:
                try:
                    coroutine.close()
                except Exception:
                    pass
                created.set_exception(exc)

        try:
            loop.call_soon_threadsafe(_create)
        except BaseException:
            try:
                coroutine.close()
            except Exception:
                pass
            raise
        wrapped = asyncio.wrap_future(created)
        try:
            return bool(await asyncio.shield(wrapped))
        except asyncio.CancelledError:
            # Complete the atomic create/register hand-off before propagating
            # cancellation so the registry can reliably cancel the new task.
            try:
                await asyncio.shield(wrapped)
            except Exception:
                pass
            raise


_background_subagent_loop = _BackgroundSubagentLoop()


def _runtime_v2_primary() -> bool:
    try:
        from runtime_v2 import runtime_v2_primary

        return bool(runtime_v2_primary())
    except Exception:
        return True


def _load_subagent_run_histories(child_id: str) -> tuple[List[Any], List[Any], str]:
    if _runtime_v2_primary():
        from runtime_v2 import RuntimeModelProjection

        bootstrap = RuntimeModelProjection(
            session_manager.sessions_dir,
            path_resolver=getattr(session_manager, "_resolve_session_path", None),
        ).read_run_bootstrap(child_id)
        prev_llm = [_dict_to_message(m) for m in bootstrap["messages"] if isinstance(m, dict)]
        return [], prev_llm, bootstrap["context_summary"]

    _, _, work_dicts, llm_dicts, key_context, _meta = session_manager.get_or_create_session(child_id)
    return (
        [_dict_to_message(m) for m in work_dicts],
        [_dict_to_message(m) for m in llm_dicts],
        key_context,
    )


def _persist_subagent_run_state(child_id: str, state_out: Dict[str, Any]) -> None:
    key_context = str(state_out.get("key_context") or "")
    if _runtime_v2_primary():
        from runtime_v2 import (
            RuntimeHistoryOps,
            runtime_v2_react_transaction_timeout_seconds,
        )

        llm_history = [_message_to_dict(m) for m in state_out.get("llm_history", [])]
        ops = RuntimeHistoryOps(
            session_manager.sessions_dir,
            path_resolver=getattr(session_manager, "_resolve_session_path", None),
            transaction_timeout_seconds=runtime_v2_react_transaction_timeout_seconds(),
        )
        ops.reconcile_model_history(child_id, llm_history, reason="subagent_run_finished")
        if key_context.strip():
            ops.commit_context_summary(child_id, key_context)
        return
    work_messages = [_message_to_dict(m) for m in state_out.get("work_messages", [])]
    llm_history = [_message_to_dict(m) for m in state_out.get("llm_history", [])]
    session_manager.update_session(child_id, work_messages, llm_history, key_context)


@local_operation("subagent_metrics_finish")
async def _finish_subagent_metrics(*, state, session_id, run_id, status):
    import execution_metrics

    def finish():
        started = state.get("_subagent_finalize_started_perf")
        if started is not None:
            execution_metrics.record_run_fields(
                session_id, run_id,
                subagent_finalize_before_metrics_ms=round((time.perf_counter() - started) * 1000, 3),
            )
        execution_metrics.finish_run(session_id, run_id, status)

    await _await_subagent_write(finish)


async def _await_subagent_write(function, /, *args, **kwargs):
    """Settle a started synchronous write before publishing a child terminal.

    Cancellation cannot stop a running thread. Without joining it, a heartbeat
    could overwrite the interrupted status or an old UI row follow the final.
    """
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        try:
            worker.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("cancelled subagent write settled with an error", exc_info=True)
        raise


def _commit_subagent_initial_turn(child_id: str, run_id: str, user_message: Any,
                                  ui_text: str, attachments: List[dict],
                                  work_messages: List[Any], llm_history: List[Any],
                                  key_context: str) -> None:
    """Persist the assigned prompt before ownership transfers to react_node."""
    if not _runtime_v2_primary():
        session_manager.append_ui_event(
            child_id, {"type": "user", "content": ui_text, "attachments": attachments}
        )
        session_manager.update_session(
            child_id,
            [_message_to_dict(m) for m in work_messages],
            [_message_to_dict(m) for m in llm_history],
            key_context,
        )
        return
    from runtime_v2 import RuntimeHistoryOps, runtime_v2_react_transaction_timeout_seconds

    data = _message_to_dict(user_message)
    model_content = data.pop("content", "") or ""
    data.pop("type", None)
    if attachments:
        data["attachments"] = attachments
    RuntimeHistoryOps(
        session_manager.sessions_dir,
        path_resolver=getattr(session_manager, "_resolve_session_path", None),
        transaction_timeout_seconds=runtime_v2_react_transaction_timeout_seconds(),
    ).commit_user_turn(
        child_id, model_content, ui_content=ui_text,
        operation_id=f"subagent-user:{run_id}", run_id=run_id,
        model_payload=data,
    )
    side_effects = getattr(session_manager, "_apply_appended_ui_event_side_effects", None)
    if callable(side_effects):
        try:
            side_effects(child_id, {"type": "user", "content": ui_text,
                                    "attachments": attachments})
        except OSError:
            logger.warning("subagent user turn committed but metadata refresh failed: %s", child_id,
                           exc_info=True)


async def _fail_unstarted_subagent(child_id: str, parent_session_id: str,
                                   description: str, subagent_type: str,
                                   error: str,
                                   emit: Optional[Callable[[Dict[str, Any]], Any]],
                                   run_id: str = "") -> str:
    result = f"Error: subagent {child_id} failed to start: {error}"
    if run_id:
        if (hasattr(subagent_registry, "owns")
                and not subagent_registry.owns(child_id, run_id)
                and subagent_registry.is_running(child_id)):
            return result
        await subagent_registry.unregister(child_id, run_id)
    for label, action in (
        ("task", lambda: session_manager.upsert_subagent_task(
            parent_session_id, child_id,
            {"status": "failed", "error": error,
             "finished_at": datetime.now(timezone.utc).isoformat()})),
        ("metadata", lambda: session_manager.patch_subagent_metadata(
            child_id, {"subagent_run_status": "failed", "subagent_ok": False,
                       "subagent_error": error})),
        ("final", lambda: session_manager.append_ui_event(
            child_id, {"type": "final", "content": result, **({"run_id": run_id} if run_id else {})})),
    ):
        try:
            action()
        except Exception:
            logger.warning("failed to persist unstarted subagent %s %s", child_id, label,
                           exc_info=True)
    if run_id and _runtime_v2_primary():
        mirror_fn = getattr(session_manager, "_runtime_mirror", None)
        if callable(mirror_fn):
            try:
                mirror_fn().mirror_run_failed(
                    child_id, error, run_id=run_id,
                    payload={"mode": "subagent", "operation_id": f"terminal:{run_id}"},
                )
            except Exception:
                logger.warning("failed to persist unstarted subagent run_failed: %s", child_id,
                               exc_info=True)
    try:
        from session_event_bus import publish_session_event
        await publish_session_event(
            child_id,
            {"type": "final", "content": result, **({"run_id": run_id} if run_id else {})},
        )
        if run_id:
            await publish_session_event(
                child_id,
                {"type": "run_failed", "run_id": run_id, "error": error, "ephemeral": True},
            )
    except Exception:
        logger.warning("failed to publish unstarted subagent terminal: %s", child_id,
                       exc_info=True)
    if emit:
        try:
            emitted = emit({"type": "subagent_finish", "agent_id": child_id,
                            "description": description, "subagent_type": subagent_type,
                            "ok": False, "error": error})
            if hasattr(emitted, "__await__"):
                await emitted
        except Exception:
            logger.warning("failed to emit unstarted subagent finish %s", child_id,
                           exc_info=True)
    return result


def _save_initial_subagent_key_context(child_id: str, key_context: str) -> None:
    if not (key_context or "").strip():
        return
    if _runtime_v2_primary():
        from runtime_v2 import (
            RuntimeHistoryOps,
            runtime_v2_react_transaction_timeout_seconds,
        )

        RuntimeHistoryOps(
            session_manager.sessions_dir,
            path_resolver=getattr(session_manager, "_resolve_session_path", None),
            transaction_timeout_seconds=runtime_v2_react_transaction_timeout_seconds(),
        ).commit_context_summary(child_id, key_context)
        return
    session_manager.save_key_context(child_id, key_context)

_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
_TEXT_SUFFIXES = frozenset(
    {".txt", ".md", ".json", ".py", ".js", ".ts", ".tsx", ".html", ".css", ".xml", ".yaml", ".yml", ".csv", ".log"}
)


class SubagentTaskRegistry:
    """跟踪 subagent asyncio 任务，支持 interrupt / 等待。"""

    def __init__(self) -> None:
        self._tasks: Dict[str, asyncio.Task] = {}
        self._run_ids: Dict[str, str] = {}
        self._parent_by_child: Dict[str, str] = {}
        self._parent_run_by_child: Dict[str, str] = {}
        self._closing: Dict[str, concurrent.futures.Future] = {}
        self._admitted: Dict[str, Set[str]] = {}
        # Chat runs live on per-session worker event loops while Web API
        # cancellation runs on the ASGI loop.  The registry is therefore
        # cross-thread state and must not use a loop-bound asyncio.Lock.
        self._lock = threading.RLock()

    @staticmethod
    def _notify_activity_changed(child_id: str) -> None:
        notify = getattr(session_manager, "_notify_session_state_changed", None)
        if callable(notify):
            notify(child_id, {"subagent_running"})

    def set_parent_run(self, child_id: str, parent_run_id: str) -> None:
        rid = str(parent_run_id or "").strip()
        if not rid:
            return
        with self._lock:
            if child_id in self._run_ids:
                self._parent_run_by_child[child_id] = rid

    def parent_run(self, child_id: str, fallback: str = "") -> str:
        with self._lock:
            current = str(self._parent_run_by_child.get(child_id) or "").strip()
        return current or str(fallback or "").strip()

    def active_run_id(self, child_id: str) -> str:
        with self._lock:
            return self._run_ids.get(child_id, "") if self.is_running(child_id) else ""

    def seal(self, child_id: str, run_id: str, *, terminal: bool = False) -> bool:
        """Linearize the final inbox check with parent writes, before publishing a final."""
        from agent_loop import _steer_fence_registration_lock, list_session_steers

        with _steer_fence_registration_lock(child_id):
            if not self.owns(child_id, run_id) or run_id in self._closing:
                return True
            admitted = self._admitted.get(run_id)
            if admitted and not terminal:
                pending = list_session_steers(child_id)["items"]
                admitted.intersection_update(row["id"] for row in pending)
                if any(row["id"] in admitted and row.get("target_run_id") == run_id
                       and row["state"] in {"queued", "interrupting"} for row in pending):
                    return False
            self._closing[run_id] = concurrent.futures.Future()
            return True

    async def reserve(self, child_id: str, run_id: str, *, parent_session_id: str = "") -> bool:
        return self.try_reserve(child_id, run_id, parent_session_id=parent_session_id)

    def try_reserve(
        self,
        child_id: str,
        run_id: str,
        *,
        parent_session_id: str = "",
    ) -> bool:
        """Atomically reserve the single execution slot for a subagent."""
        from agent_loop import _steer_fence_registration_lock, has_registered_run
        from session_lifecycle import is_run_active, is_session_deleted
        with _steer_fence_registration_lock(child_id), self._lock:
            if has_registered_run(child_id) or is_run_active(child_id) or is_session_deleted(child_id):
                return False
            current_run_id = self._run_ids.get(child_id)
            current_task = self._tasks.get(child_id)
            if current_run_id and (current_task is None or not current_task.done()):
                return False
            self._run_ids[child_id] = run_id
            self._tasks.pop(child_id, None)
            pid = (parent_session_id or "").strip()
            if pid:
                self._parent_by_child[child_id] = pid
            self._parent_run_by_child.pop(child_id, None)
        self._notify_activity_changed(child_id)
        return True

    async def attach(self, child_id: str, run_id: str, task: asyncio.Task) -> bool:
        """Attach a task to a reservation without replacing another run."""
        with self._lock:
            if self._run_ids.get(child_id) != run_id:
                return False
            self._tasks[child_id] = task
            return True

    async def start_background(
        self,
        child_id: str,
        run_id: str,
        coroutine: Any,
    ) -> bool:
        """Attach a reserved run to the persistent background task loop."""

        def _attach(task: asyncio.Task) -> bool:
            with self._lock:
                if self._run_ids.get(child_id) != run_id:
                    return False
                self._tasks[child_id] = task

            def _release_finished(done_task: asyncio.Task) -> None:
                self._release(child_id, run_id)
                try:
                    done_task.result()
                except asyncio.CancelledError:
                    pass
                except Exception:
                    logger.debug(
                        "background subagent task failed: %s",
                        child_id,
                        exc_info=True,
                    )

            task.add_done_callback(_release_finished)
            return True

        try:
            return await _background_subagent_loop.submit(coroutine, _attach)
        except asyncio.CancelledError:
            # The caller may be interrupted during the cross-thread hand-off.
            # By this point submit() has finished attaching (or failed), so a
            # registry cancellation cannot miss a just-created background run.
            await self.cancel(child_id)
            await self.unregister(child_id, run_id)
            raise
        except BaseException:
            await self.unregister(child_id, run_id)
            raise

    async def register(
        self,
        child_id: str,
        task: asyncio.Task,
        *,
        parent_session_id: str = "",
    ) -> bool:
        run_id = uuid.uuid4().hex
        if not await self.reserve(child_id, run_id, parent_session_id=parent_session_id):
            return False
        if not await self.attach(child_id, run_id, task):
            return False

        def _release_finished(_task: asyncio.Task) -> None:
            try:
                asyncio.get_running_loop().create_task(self.unregister(child_id, run_id))
            except RuntimeError:
                pass

        task.add_done_callback(_release_finished)
        return True

    async def unregister(self, child_id: str, run_id: str) -> bool:
        return self._release(child_id, run_id)

    def _release(self, child_id: str, run_id: str) -> bool:
        from agent_loop import _steer_fence_registration_lock, transition_session_steer

        with _steer_fence_registration_lock(child_id), self._lock:
            if run_id and self._run_ids.get(child_id) != run_id:
                return False
            closed = self._closing.pop(run_id, None)
            admitted = self._admitted.pop(run_id, ())
            self._tasks.pop(child_id, None)
            self._run_ids.pop(child_id, None)
            self._parent_by_child.pop(child_id, None)
            self._parent_run_by_child.pop(child_id, None)
        if closed is not None:
            closed.set_result(None)
        for item_id in admitted:
            try:
                transition_session_steer(child_id, item_id, {"queued", "interrupting", "claimed", "deferred"},
                                         "cancelled", error="target run ended before delivery")
            except OSError:
                logger.warning("could not close pending subagent message", exc_info=True)
        self._notify_activity_changed(child_id)
        return True

    def is_running(self, child_id: str) -> bool:
        with self._lock:
            if child_id in self._run_ids and child_id not in self._tasks:
                return True
            t = self._tasks.get(child_id)
        return t is not None and not t.done()

    def running_runs(self) -> Dict[str, str]:
        """Return active child-to-run identities for read-only state snapshots."""
        with self._lock:
            return {
                child_id: run_id
                for child_id, run_id in self._run_ids.items()
                if child_id not in self._tasks or not self._tasks[child_id].done()
            }

    def owns(self, child_id: str, run_id: str) -> bool:
        with self._lock:
            return self._run_ids.get(child_id) == run_id

    async def cancel(self, child_id: str) -> bool:
        from agent_loop import _steer_fence_registration_lock
        with _steer_fence_registration_lock(child_id):
            with self._lock:
                t = self._tasks.get(child_id)
                run_id = self._run_ids.get(child_id, "")
            if not run_id or (t and t.done()):
                return False
            self.seal(child_id, run_id, terminal=True)
            try:
                session_manager.request_interrupt(child_id)
            except OSError:
                logger.warning("could not persist subagent interrupt: %s", child_id, exc_info=True)
            if t is None:
                # Startup still owns a reservation but has no asyncio task yet.
                self._release(child_id, run_id)
                return True
        current_loop = asyncio.get_running_loop()
        task_loop = t.get_loop()
        if task_loop is current_loop:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        elif task_loop.is_running():
            settled = asyncio.Event()

            def _notify_settled(_task: asyncio.Task) -> None:
                try:
                    current_loop.call_soon_threadsafe(settled.set)
                except RuntimeError:
                    pass

            def _cancel_on_owner_loop() -> None:
                if t.done():
                    _notify_settled(t)
                    return
                t.add_done_callback(_notify_settled)
                t.cancel()

            try:
                task_loop.call_soon_threadsafe(_cancel_on_owner_loop)
                await asyncio.wait_for(settled.wait(), timeout=8.0)
            except asyncio.TimeoutError:
                logger.warning("subagent task cancel timeout: %s", child_id)
                return False
            except RuntimeError:
                # The owner loop stopped between the liveness check and the
                # thread-safe callback.  Best effort is sufficient here.
                if not t.done():
                    t.cancel()
        else:
            t.cancel()
        await self.unregister(child_id, run_id)
        return True

    async def cancel_for_restart(self) -> None:
        from session_lifecycle import _cancel_tasks
        with self._lock:
            tasks = list(self._tasks.values())
        # The lifecycle service already persisted process_restart for each run.
        # Unlike a user stop, do not replace that reason with a manual interrupt.
        await _cancel_tasks(tasks)

    async def cancel_for_parent(
        self,
        parent_session_id: str,
        *,
        also_ids: Optional[Set[str]] = None,
    ) -> None:
        pid = (parent_session_id or "").strip()
        extra = set(also_ids or ())
        with self._lock:
            ids = [
                cid
                for cid in self._run_ids
                if cid in extra or self._parent_by_child.get(cid) == pid
            ]
        for cid in ids:
            try:
                await self.cancel(cid)
            except Exception:
                pass

    async def wait(self, child_id: str, timeout: Optional[float] = None) -> Optional[Any]:
        with self._lock:
            t = self._tasks.get(child_id)
        if t is None:
            return None
        try:
            current_loop = asyncio.get_running_loop()
            task_loop = t.get_loop()
            if task_loop is current_loop:
                if timeout is not None:
                    return await asyncio.wait_for(asyncio.shield(t), timeout=timeout)
                # Preserve the original same-loop cancellation semantics: a
                # cancelled parent waiting without a timeout cancels its child.
                return await t
            elif t.done():
                return t.result()
            elif task_loop.is_running():
                # asyncio Tasks cannot be awaited from another loop. Bridge
                # completion back to the caller without moving or cancelling
                # the owner-loop task when a status wait times out.
                completion = current_loop.create_future()

                def _copy_result(done_task: asyncio.Task) -> None:
                    def _settle() -> None:
                        if completion.done():
                            return
                        if done_task.cancelled():
                            completion.cancel()
                            return
                        exc = done_task.exception()
                        if exc is not None:
                            completion.set_exception(exc)
                        else:
                            completion.set_result(done_task.result())

                    try:
                        current_loop.call_soon_threadsafe(_settle)
                    except RuntimeError:
                        pass

                def _subscribe_on_owner_loop() -> None:
                    if t.done():
                        _copy_result(t)
                    else:
                        t.add_done_callback(_copy_result)

                try:
                    task_loop.call_soon_threadsafe(_subscribe_on_owner_loop)
                except RuntimeError:
                    return t.result() if t.done() else None
                # Cancelling this bridge (including on timeout) does not
                # cancel the task on its owner loop.
                waiter = completion
            else:
                # The owner loop is already gone. A completed task can still
                # expose its result; an unfinished one cannot make progress.
                return t.result() if t.done() else None
            if timeout is not None:
                return await asyncio.wait_for(waiter, timeout=timeout)
            return await waiter
        except asyncio.TimeoutError:
            return None
        except asyncio.CancelledError:
            return None


subagent_registry = SubagentTaskRegistry()


async def switch_subagent_model_profile(
    parent_session_id: str,
    child_session_id: str,
    profile_id: str,
    *,
    instruction: str = "",
    source_run_id: str = "",
    requested_by: str = "user",
    handover: bool = True,
) -> Dict[str, Any]:
    """Switch an existing subagent at a safe ReAct boundary.

    ``handover=True`` (task tool / dedicated API): the active provider request
    is interrupted, its durable partial checkpoint is preserved by
    ``agent_loop``, and the same subagent continues with the target profile.
    This keeps the child ID, history, worktree, and task ownership.

    ``handover=False`` (bottom-right selector while the subagent conversation is
    open): every durable data action is kept — switch record, fork-freeze
    release, parent task row, circuit reset, status event — but the
    interrupt/continuation is skipped, matching the main-session selector
    semantics where the new profile applies on the next model call.
    """
    child_id = session_manager.validate_subagent_resume(
        parent_session_id, child_session_id
    )
    if not child_id:
        return {
            "ok": False,
            "error": "invalid subagent",
            "status_code": 404,
        }
    target_profile_id = str(profile_id or "").strip()
    choices = list_executor_model_profile_choices()
    target = next(
        (
            row for row in choices
            if str(row.get("id") or "").strip() == target_profile_id
        ),
        None,
    )
    if not isinstance(target, dict):
        return {
            "ok": False,
            "error": f"unknown model_profile_id={target_profile_id!r}",
            "available_profile_ids": [
                str(row.get("id") or "").strip()
                for row in choices
                if str(row.get("id") or "").strip()
            ],
            "status_code": 404,
        }

    try:
        current_meta = session_manager._load_metadata(child_id) or {}
    except Exception:
        current_meta = {}
    previous_profile_id = str(current_meta.get("model_profile_id") or "").strip()
    target_model = str(target.get("model") or "").strip()
    running = subagent_registry.is_running(child_id)
    if previous_profile_id == target_profile_id and not str(instruction or "").strip():
        return {
            "ok": True,
            "agent_id": child_id,
            "profile_id": target_profile_id,
            "model": target_model,
            "running": running,
            "handover": bool(handover),
            "deduplicated": True,
            "interrupted_current_step": False,
            "continuation_queued": False,
        }

    switch_id = uuid.uuid4().hex
    try:
        record = session_manager.switch_subagent_model_profile(
            child_id,
            target_profile_id,
            executor_model=target_model,
            switch_id=switch_id,
            requested_by=requested_by,
        )
        session_manager.upsert_subagent_task(
            parent_session_id,
            child_id,
            {
                "model_profile_id": target_profile_id,
                "executor_model": target_model,
                "last_model_switch": record,
                "model_switch_status": "interrupting" if (running and handover) else "ready",
            },
        )
        session_manager.append_ui_event(
            child_id,
            {
                "type": "status",
                "content": (
                    f"Model switched to profile {target_profile_id}"
                    + (f" ({target_model})" if target_model else "")
                    + (
                        "; continuing current task."
                        if (running and handover)
                        else (
                            "; applies on the next model call."
                            if running
                            else "; applies on next resume."
                        )
                    )
                ),
                "model_switch": True,
                "profile_id": target_profile_id,
                "model": target_model,
                "switch_id": switch_id,
            },
        )
    except Exception as exc:
        logger.exception("switch subagent model profile failed: %s", exc)
        return {
            "ok": False,
            "error": str(exc),
            "status_code": 500,
        }

    # 手动切换需立即生效：清掉该子会话 live run 的模型熔断记录。否则续跑时
    # 新选模型可能被“本轮运行跳过已失败模型”静默跳过，回退到旧模型并被
    # fallback 接管写回旧绑定。
    try:
        reset_executor_failure_state_for_session(child_id)
    except Exception:
        logger.debug("reset subagent executor failure state failed: %s", child_id, exc_info=True)

    queued = False
    aborted = False
    queue_error = ""
    if running and handover:
        from agent_loop import abort_session_steer_run, enqueue_session_steer

        continuation = (
            "## Runtime model switch\n"
            f"The user switched this subagent to model profile `{target_profile_id}`"
            + (f" (`{target_model}`)" if target_model else "")
            + ". Continue the same assigned task from the current durable state. "
            "Preserve completed work, the existing worktree, and prior verified findings; "
            "do not restart completed steps solely because the model changed."
        )
        extra_instruction = str(instruction or "").strip()
        if extra_instruction:
            continuation += "\n\nAdditional instruction from the user or parent agent:\n" + extra_instruction
        queued_result = enqueue_session_steer(
            child_id,
            continuation,
            client_id=f"model-switch-{switch_id}",
            source_run_id=str(source_run_id or ""),
            mode="interrupt",
            source="model_switch",
        )
        queued = bool(queued_result.get("ok"))
        queue_error = str(queued_result.get("error") or "") if not queued else ""
        if queued and not queued_result.get("deduplicated"):
            aborted = abort_session_steer_run(child_id, reason="model_switch")
        session_manager.upsert_subagent_task(
            parent_session_id,
            child_id,
            {
                "model_switch_status": (
                    "continuation_queued" if queued else "profile_updated"
                ),
                "model_switch_queue_error": queue_error,
            },
        )

    return {
        "ok": True,
        "agent_id": child_id,
        "profile_id": target_profile_id,
        "model": target_model,
        "previous_profile_id": previous_profile_id,
        "running": running,
        "switch_id": switch_id,
        "handover": bool(handover),
        "interrupted_current_step": aborted,
        "continuation_queued": queued,
        **({"warning": queue_error} if queue_error else {}),
    }


def _patch_subagent_run_lifecycle(
    child_id: str,
    *,
    status: str,
    run_id: str = "",
    error: str = "",
    actor: Optional[dict] = None,
    parent_run_id: str = "",
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    patch: Dict[str, Any] = {
        "subagent_run_status": str(status or "unknown"),
        "subagent_run_instance_id": _PROCESS_INSTANCE_ID,
        "subagent_run_owner_pid": _PROCESS_OWNER_PID,
        "subagent_run_owner_started_at": _PROCESS_OWNER_STARTED_AT,
        "subagent_run_heartbeat_at": now,
    }
    if run_id:
        patch["subagent_run_id"] = str(run_id)
    if status == "running":
        if actor:
            patch["subagent_run_actor"] = actor
            patch["subagent_parent_run_id"] = parent_run_id
            patch["subagent_run_manual"] = False
        patch["subagent_run_started_at"] = now
        patch["subagent_run_finished_at"] = ""
        patch["subagent_error"] = ""
        patch["result_preview"] = ""
    else:
        patch["subagent_run_finished_at"] = now
    if error:
        patch["subagent_run_error"] = str(error)[:4000]
    elif status in {"running", "completed"}:
        patch["subagent_run_error"] = ""
    session_manager.patch_subagent_metadata(child_id, patch)


def reconcile_orphaned_subagent_runs() -> Dict[str, Any]:
    """Mark persisted ``running`` task rows from a previous process as orphaned."""

    reconciled: List[str] = []
    errors: List[str] = []
    try:
        task_indexes = list(Path(session_manager.sessions_dir).rglob("subagents/tasks.json"))
    except Exception as exc:
        return {"ok": False, "reconciled": [], "errors": [str(exc)]}
    for task_path in task_indexes:
        try:
            data = json.loads(task_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"{task_path}: {exc}")
            continue
        if not isinstance(data, list):
            continue
        for row in data:
            if not isinstance(row, dict) or str(row.get("status") or "") not in {"running", "pending"}:
                continue
            child_id = str(
                row.get("agent_id") or row.get("task_id") or row.get("id") or ""
            ).strip()
            parent_id = str(row.get("parent_session_id") or "").strip()
            if not child_id or not parent_id or subagent_registry.is_running(child_id):
                continue
            try:
                meta = session_manager._load_metadata(child_id) or {}
                owner = str(meta.get("subagent_run_instance_id") or "").strip()
                if owner == _PROCESS_INSTANCE_ID:
                    continue
                from run_ownership import inspect_run_fence, _process_start_time
                resolver = getattr(session_manager, "_resolve_session_path", None)
                child_path = Path(resolver(child_id)) if resolver else Path(session_manager.sessions_dir) / child_id
                fence_owner = inspect_run_fence(child_path / "active_run_fence.json")
                if fence_owner.status in {"live", "unknown"}:
                    continue
                # Background child runs do not necessarily own a main-run
                # fence. Their durable process identity is equally important.
                owner_pid = meta.get("subagent_run_owner_pid")
                if owner_pid:
                    owner_status, actual_start = _process_start_time(int(owner_pid))
                    recorded_start = meta.get("subagent_run_owner_started_at")
                    if owner_status == "unknown" or (owner_status == "live" and (
                            not recorded_start or not math.isfinite(float(recorded_start))
                            or float(recorded_start) <= 0 or actual_start is None
                            or abs(actual_start - float(recorded_start)) < .01)):
                        continue
                reason = (
                    "orphaned after process restart; the previous in-process "
                    "subagent execution cannot be resumed transparently"
                )
                _patch_subagent_run_lifecycle(
                    child_id,
                    status="orphaned",
                    run_id=str(row.get("run_id") or ""),
                    error=reason,
                )
                session_manager.patch_subagent_metadata(
                    child_id,
                    {"subagent_ok": False, "subagent_error": reason},
                )
                session_manager.upsert_subagent_task(
                    parent_id,
                    child_id,
                    {
                        "status": "orphaned",
                        "error": reason,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                reconciled.append(child_id)
            except Exception as exc:
                errors.append(f"{child_id}: {exc}")
    return {"ok": not errors, "reconciled": reconciled, "errors": errors}


def _tool_name(defn: Dict[str, Any]) -> str:
    fn = (defn or {}).get("function") or {}
    return str(fn.get("name") or "")


def inject_task_model_profiles(
    tool_definitions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Inject current registered profile IDs into a copy of the task schema."""
    choices = list_executor_model_profile_choices()
    profile_ids = [str(row.get("id") or "").strip() for row in choices]
    profile_ids = [value for value in profile_ids if value]
    if not profile_ids:
        return list(tool_definitions or [])

    details = []
    for row in choices:
        pid = str(row.get("id") or "").strip()
        if not pid:
            continue
        name = str(row.get("name") or pid).strip()
        model = str(row.get("model") or "").strip()
        capability = str(row.get("capability_description") or "").strip()
        input_modalities = model_profiles.normalize_input_modalities(
            row.get("input_modalities")
        )
        modality_parts: List[str] = []
        if input_modalities == ["text"]:
            modality_parts.append("Inputs: text only")
        elif input_modalities:
            modality_parts.append("Inputs: " + ", ".join(input_modalities))
        if str(row.get("multimodal_mode") or "").strip().lower() == "disabled":
            modality_parts.append("multimodal: manually disabled")
        selection_details = [value for value in (capability, *modality_parts) if value]
        details.append(
            f"- {pid}: {name} (model={model or 'unspecified'})"
            + (f" — {'; '.join(selection_details)}" if selection_details else "")
        )

    out: List[Dict[str, Any]] = []
    for definition in tool_definitions or []:
        if _tool_name(definition) != "task":
            out.append(definition)
            continue
        task_definition = copy.deepcopy(definition)
        function = task_definition.get("function") or {}
        parameters = function.get("parameters") or {}
        properties = parameters.get("properties") or {}
        profile_property = properties.get("model_profile_id")
        if isinstance(profile_property, dict):
            base_description = str(profile_property.get("description") or "").split(
                "\n\nAvailable registered model profiles:", 1
            )[0]
            profile_property["description"] = (
                base_description
                + "\n\nAvailable registered model profiles:\n"
                + "\n".join(details)
                + "\nSelection rule: omit by default; for a specialized task choose the first configured profile "
                "whose capability description materially matches the task. Do not select merely because a profile exists."
            )
            profile_property["enum"] = profile_ids
            profile_property.pop("default", None)
        out.append(task_definition)
    return out


def filter_tools_for_session(
    tool_definitions: List[Dict[str, Any]],
    session_meta: Optional[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按会话 metadata 过滤可供 LLM 使用的工具列表。"""
    meta = session_meta if isinstance(session_meta, dict) else {}
    if not meta.get("is_subagent"):
        depth = 0
    else:
        depth = max(1, int(meta.get("subagent_depth") or 1))
    stype = str(meta.get("subagent_type") or "generalPurpose").strip()
    readonly_strict = bool(meta.get("readonly_strict"))
    # 会话/单轮级的工具白名单与黑名单（agent_loop 可以在 session_meta 里临时塞
    # `tool_allowlist` / `tool_deny` 来给"这一次 run"收窄工具，不必改会话本身）。
    # 例：B站插件入站回复的独立会话，需要禁掉 run_shell / 写文件。
    raw_allow = meta.get("tool_allowlist")
    raw_deny = meta.get("tool_deny")
    allow_set = (
        {str(item).strip() for item in raw_allow if str(item).strip()}
        if isinstance(raw_allow, (list, tuple, set))
        else set()
    )
    deny_set = (
        {str(item).strip() for item in raw_deny if str(item).strip()}
        if isinstance(raw_deny, (list, tuple, set))
        else set()
    )
    allow_active = bool(meta.get("tool_allowlist_active")) or bool(allow_set)
    # 非空白名单保留延迟工具桥：插件工具在这个宿主里以 deferred 形式暴露，
    # 模型要靠 tool_search / tool_describe / tool_call 才能发现并调到它们。
    # 白名单写的是"业务工具名"，桥一被剔掉，白名单里那些反而永远调不到
    # （实测：allow=["bili_search"] 只剩 3 只桥，bili_search 自身也不见了）。
    if allow_set:
        allow_set = allow_set | {
            "tool_search",
            "tool_describe",
            "tool_call",
        }

    # Built-in and MCP definition dictionaries are immutable snapshots in the
    # agent loop.  Object identity therefore gives us a cheap, exact revision
    # key without serialising (potentially large) MCP JSON schemas every turn.
    source_definitions = tuple(tool_definitions or [])
    cache_key = (
        bool(meta.get("is_subagent")),
        str(meta.get("agent_team_member_id") or ""),
        depth,
        stype,
        readonly_strict,
        allow_active,
        tuple(sorted(allow_set)),
        tuple(sorted(deny_set)),
        tuple(id(item) for item in source_definitions),
    )
    with _tool_filter_cache_lock:
        cached = _tool_filter_cache.get(cache_key)
        if cached is not None:
            _tool_filter_cache.move_to_end(cache_key)
            return list(cached[1])

    profile: Dict[str, Any] = {}
    if meta.get("is_subagent"):
        profile = SUBAGENT_TOOL_PROFILES.get(
            "readonly" if readonly_strict else stype,
            SUBAGENT_TOOL_PROFILES["generalPurpose"],
        )
    allowed = profile.get("allow")
    excluded = profile.get("exclude") or frozenset()
    exclude_mcp = bool(profile.get("exclude_mcp"))

    out: List[Dict[str, Any]] = []
    for defn in tool_definitions or []:
        name = _tool_name(defn)
        if not name:
            continue
        if allow_active and name not in allow_set:
            continue
        if name in deny_set:
            continue
        if name.startswith("mcp_"):
            if meta.get("is_subagent") and exclude_mcp:
                continue
            out.append(defn)
            continue
        if name == "task":
            if depth >= SUBAGENT_MAX_DEPTH or stype == "best-of-n-runner":
                continue
            out.append(defn)
            continue
        if meta.get("is_subagent"):
            if allowed is not None and name not in allowed:
                continue
            if name in excluded:
                continue
        out.append(defn)
    with _tool_filter_cache_lock:
        # Keep the source tuple alive with the entry so Python cannot recycle
        # an excluded definition's id while the bounded cache entry exists.
        _tool_filter_cache[cache_key] = (source_definitions, tuple(out))
        _tool_filter_cache.move_to_end(cache_key)
        while len(_tool_filter_cache) > _TOOL_FILTER_CACHE_MAX:
            _tool_filter_cache.popitem(last=False)
    return out


def _task_workspace(session_id: str = "") -> Path:
    try:
        meta = session_manager._load_metadata(session_id) if session_id else {}
        raw = session_work_root_raw(meta, metadata_loader=session_manager._load_metadata)
        return Path(raw).resolve() if raw else WORK_DIR.resolve()
    except (OSError, ValueError, AttributeError):
        return WORK_DIR.resolve()


def _resolve_attachment_path(raw: str, work_dir: Optional[Path] = None) -> Optional[Path]:
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return None
    root = Path(work_dir or WORK_DIR).resolve()
    p = Path(s)
    if not p.is_absolute():
        if s.startswith("/"):
            p = root / s.lstrip("/")
        else:
            p = root / s
    try:
        p = p.resolve()
        p.relative_to(root)
    except (ValueError, OSError):
        if not p.is_file():
            return None
    return p if p.is_file() else None


def load_file_attachments_block(paths: List[str], work_dir: Optional[Path] = None) -> str:
    """将附件路径读入 prompt 块。

    文本附件就地摘录；图片使用带引号的绝对路径，由统一的消息
    序列化层根据目标 profile 的输入模态决定转为 image_url 或保留文本。
    """
    if not paths:
        return ""
    lines = ["### Attached files"]
    for raw in paths:
        raw_value = str(raw or "").strip()
        if re.fullmatch(r"https?://\S+", raw_value, flags=re.IGNORECASE):
            lines.append(f"- ![remote image attachment]({raw_value})")
            continue
        p = _resolve_attachment_path(str(raw), work_dir)
        if p is None:
            lines.append(f"- {raw!r}: (not found or outside WORK_DIR)")
            continue
        suffix = p.suffix.lower()
        if suffix in _IMAGE_SUFFIXES:
            try:
                size = p.stat().st_size
            except OSError:
                size = -1
            lines.append(
                f'- "{p}" [image, {size} bytes]'
            )
            continue
        if suffix in _TEXT_SUFFIXES or suffix == "":
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception as e:
                lines.append(f"- {p}: read error: {e}")
                continue
            cap = 12000
            if len(text) > cap:
                text = text[:cap] + f"\n... [truncated, total {len(text)} chars]"
            lines.append(f"- {p}:\n```\n{text}\n```")
            continue
        try:
            size = p.stat().st_size
        except OSError:
            size = -1
        lines.append(f"- {p} [binary {suffix or 'unknown'}, {size} bytes] — not inlined.")
    return "\n".join(lines)


def build_subagent_user_message(
    *,
    prompt: str,
    description: str,
    subagent_type: str,
    is_resume: bool = False,
    readonly: bool = False,
    file_attachments: Optional[List[str]] = None,
    best_of_attempt: int = 0,
    best_of_total: int = 0,
    attachment_work_dir: Optional[Path] = None,
) -> str:
    if readonly:
        access_mode = "严格只读（无写入、Shell、Web 或 MCP）"
    elif subagent_type == "explore":
        access_mode = "探索只读（可读文件和检索 Web，不可写入）"
    else:
        access_mode = "通用（仅在父 Agent 明确要求实施时修改）"
    parts = [
        f"## Subagent 任务：{description.strip() or '未命名'}",
        f"- 类型：`{subagent_type}`",
        f"- 权限模式：{access_mode}",
        f"- 会话模式：{'续接已有 subagent' if is_resume else '新任务'}",
    ]
    if subagent_type == "generalPurpose" and not readonly:
        parts.append("- 进展：多步骤任务可用 update_todo 维护当前子会话的计划。")
    if best_of_total > 1 and best_of_attempt > 0:
        parts.append(
            f"- Best-of-N：尝试 **{best_of_attempt}/{best_of_total}**；"
            "采用独立的解决策略。"
        )
    if is_resume:
        parts.append("\n续接要求：沿用已验证的状态，继续处理下面的追加指令。")
    parts.append("\n### 父 Agent 指令\n")
    parts.append((prompt or "").strip())
    attach_block = load_file_attachments_block(list(file_attachments or []), attachment_work_dir)
    if attach_block:
        parts.append("\n" + attach_block)
    parts.extend([
        "\n### 返回父 Agent\n",
        "最终回答必须独立可读，先给结果，再给关键证据；如有修改，列出文件和验证结果；"
        "如未完成，明确阻塞、已尝试内容和下一步。",
    ])
    return "\n".join(parts)


def _get_subagent_final_result(child_id: str) -> str:
    try:
        if _runtime_v2_primary():
            from runtime_v2 import RuntimeUiProjection

            events = RuntimeUiProjection(
                session_manager.sessions_dir,
                path_resolver=getattr(session_manager, "_resolve_session_path", None),
            ).read_ui_events(child_id)
        else:
            events = session_manager._load_ui_events(child_id)
        for ev in reversed(events):
            if isinstance(ev, dict) and str(ev.get("type") or "") == "final":
                return str(ev.get("content") or "").strip()
    except Exception:
        pass
    return ""


def _running_checker(child_id: str) -> bool:
    from session_lifecycle import is_run_active

    return subagent_registry.is_running(child_id) or is_run_active(child_id)


def _visible_child_metadata(parent_session_id: str, *, direct: bool = False) -> List[dict]:
    actor = get_turn_actor(parent_session_id)
    return session_manager.list_subagents_flat(
        parent_session_id, metadata_only=True,
        visible=lambda cid, meta: (
            (not direct or meta.get("parent_session_id") == parent_session_id)
            and not _subagent_access_error(actor, cid, meta)
        ),
    )


def format_subagent_directory(parent_session_id: str) -> str:
    """A bounded, actor-scoped snapshot for delegation and context rebuilds."""
    from agent_subagent_progress import brief

    try:
        entries = []
        for child in _visible_child_metadata(parent_session_id, direct=True):
            cid, meta = child["id"], child["meta"]
            if meta.get("archived") or meta.get("best_of_run_id"):
                continue
            running = _running_checker(cid)
            status = str(meta.get("subagent_run_status") or "")
            if not running and status in {"running", "orphaned", "unknown"}:
                continue
            label = "运行中 · steer" if running else {
                "failed": "上次失败 · resume", "interrupted": "已中断 · resume",
            }.get(status, "空闲 · resume")
            desc = brief(meta.get("subagent_description") or meta.get("name"), 80)
            kind = "readonly" if meta.get("readonly_strict") else meta.get("subagent_type")
            entries.append((running, str(meta.get("updated_at") or ""),
                            f"- {cid} · {kind or 'generalPurpose'} · {label} · {desc}"))
        if entries:
            rows = sorted(entries, reverse=True)[:10]
            return "当前可复用的子代理（ID · 类型 · 状态与建议操作 · 任务）\n" + "\n".join(r[2] for r in rows)
    except Exception:
        logger.warning("Could not build subagent directory for %s", parent_session_id, exc_info=True)
    return ""


def _visible_subagents(parent_session_id: str) -> List[dict]:
    actor = get_turn_actor(parent_session_id)
    return session_manager.list_subagents_flat(
        parent_session_id, running_checker=_running_checker,
        visible=lambda cid, meta: not _subagent_access_error(actor, cid, meta),
    )


def _format_subagent_status_report(parent_session_id: str, resume_raw: str = "") -> str:
    flat = _visible_subagents(parent_session_id)
    if resume_raw:
        child_id = session_manager.validate_subagent_resume(parent_session_id, resume_raw)
        if not child_id:
            return f"Error: 无法查询 subagent {resume_raw!r}（不存在或不属于当前会话）。"
        flat = [n for n in flat if n.get("id") == child_id]
        if not flat:
            return f"Error: subagent {resume_raw!r} 未找到。"
    if not flat:
        return "当前会话下没有 subagent。"
    running_n = sum(1 for n in flat if n.get("running"))
    completed_n = sum(1 for n in flat if n.get("status") == "completed")
    failed_n = sum(1 for n in flat if n.get("status") == "failed")
    interrupted_n = sum(1 for n in flat if n.get("status") == "interrupted")
    pending_n = sum(1 for n in flat if n.get("status") == "pending")
    orphaned_n = sum(1 for n in flat if n.get("status") in {"orphaned", "unknown"})
    lines = [
        f"Subagent 状态（共 {len(flat)} 个；运行中 {running_n}；"
        f"已完成 {completed_n}；失败 {failed_n}；中断 {interrupted_n}；"
        f"遗留/未知 {orphaned_n}；待续 {pending_n}）",
        "",
    ]
    for n in flat:
        cid = str(n.get("id") or "")
        desc = str(n.get("description") or cid[:8])
        stype = str(n.get("subagent_type") or "")
        status = str(n.get("status") or ("running" if n.get("running") else "unknown"))
        ok = n.get("ok")
        err = str(n.get("error") or "").strip()
        preview = str(n.get("result_preview") or "").strip()
        lines.append(f"- **{cid}** [{stype}] {desc}")
        lines.append(f"  status={status}, running={bool(n.get('running'))}, ok={ok}")
        if err:
            lines.append(f"  error: {err[:400]}")
        if preview:
            lines.append(f"  preview: {preview[:240]}")
        heartbeat = str(n.get("run_heartbeat_at") or "").strip()
        if heartbeat:
            lines.append(f"  heartbeat: {heartbeat}")
        worktree_state = str(n.get("git_worktree_state") or "").strip()
        worktree_path = str(n.get("git_worktree_path") or "").strip()
        if worktree_state or worktree_path:
            lines.append(
                f"  worktree: state={worktree_state or 'active'}, path={worktree_path or '(closed)'}"
            )
        files_touched = [str(x) for x in n.get("files_touched") or [] if str(x).strip()]
        if files_touched:
            lines.append(f"  files_touched: {', '.join(files_touched[:20])}")
        metrics = n.get("session_metrics") if isinstance(n.get("session_metrics"), dict) else {}
        if metrics:
            lines.append(
                "  metrics: "
                f"input_tokens={int(metrics.get('input_tokens') or 0)}, "
                f"output_tokens={int(metrics.get('output_tokens') or 0)}, "
                f"tools={int(metrics.get('tool_calls') or 0)}, "
                f"duration_ms={int(metrics.get('duration_ms') or 0)}"
            )
        file_changes = [
            item
            for item in n.get("file_changes") or []
            if isinstance(item, dict) and str(item.get("path") or "").strip()
        ]
        if file_changes:
            summary = ", ".join(
                f"{str(item.get('operation') or 'modified')}:{str(item.get('path') or '')}"
                for item in file_changes[-20:]
            )
            lines.append(f"  file_changes: {summary}")
        lines.append("")
    lines.append("相关工作可复用直属子代理，运行中用 steer 追加要求，空闲时用 resume 继续。")
    return "\n".join(lines).rstrip()


async def _format_subagent_collect_result(parent_session_id: str, resume_raw: str = "") -> str:
    # Snapshot reads involve filesystem I/O. Never join the child's worker or
    # occupy the parent's event loop while reading a long-running session.
    actor = get_turn_actor(parent_session_id)
    report, consumed = await asyncio.to_thread(_collect_available, parent_session_id, resume_raw, actor)
    if not same_subagent_actor(actor, get_turn_actor(parent_session_id)):
        return "Error: 当前会话身份已变化。"
    # A cancelled snapshot read must never clear a notification in its worker.
    if consumed:
        await asyncio.to_thread(
            session_manager.clear_pending_subagent_results_by_agent_ids,
            parent_session_id, [r["agent_id"] for r in consumed],
            result_ids={r["result_id"] for r in consumed if r.get("result_id")},
        )
    return report


def _collect_available(parent_session_id: str, resume_raw: str, actor: dict) -> tuple[str, List[dict]]:
    from agent_subagent_progress import brief, read_progress
    from agent_subagent_results import TERMINAL_SUBAGENT_STATUSES

    if resume_raw:
        child_id = session_manager.validate_subagent_resume(parent_session_id, resume_raw)
        if not child_id:
            return f"Error: 无法收集 subagent {resume_raw!r}（不存在或不属于当前会话）。", []
        meta = session_manager._load_metadata(child_id) or {}
        denied = _subagent_access_error(actor, child_id, meta)
        if denied:
            return denied, []
        children = [{"id": child_id, "meta": meta}]
    else:
        children = _visible_child_metadata(parent_session_id)

    # Snapshot the pending IDs before reading any results. A completion racing
    # this collect (or a later run of the same child) keeps its own notification.
    pending = [
        row for row in session_manager._load_pending_subagent_results(parent_session_id)
        if row.get("delivery_state", "pending") == "pending"
        and row.get("status") in TERMINAL_SUBAGENT_STATUSES
        and (same_subagent_actor(actor, row.get("actor"))
             or ("actor" not in row and actor["level"] == "owner"))
    ]
    consumed = []
    sections = []
    for child in children:
        cid, meta = child["id"], child["meta"]
        desc = brief(meta.get("subagent_description") or meta.get("name"), 160)
        run_id = str(meta.get("subagent_run_id") or "")
        running = _running_checker(cid)
        active_id = subagent_registry.running_runs().get(cid)
        if active_id and active_id != run_id:
            sections.append(f"子代理 {cid}（{desc}）· 正在启动，完成后系统会自动通知。")
            continue
        progress, final = read_progress(session_manager, cid, meta, running=running, v2=_runtime_v2_primary())
        # A manual restart can change ownership while reading the projection.
        current = session_manager._load_metadata(cid) or {}
        if _subagent_access_error(actor, cid, current):
            return "Error: 当前身份与子代理身份不一致。", []
        if (current.get("subagent_run_id") or "") != run_id:
            sections.append(f"子代理 {cid} 已切换执行轮次。")
            continue
        if running:
            sections.append(f"子代理 {cid}（{desc}）· 运行中\n{progress}\n任务完成后系统会自动通知。")
            continue

        rows = [r for r in pending if r.get("agent_id") == cid and (r.get("run_id") or "") == run_id]
        row = rows[-1] if rows else {}
        status = current.get("subagent_run_status") or row.get("status")
        error = brief(current.get("subagent_run_error") or row.get("error") or current.get("subagent_error"), 400)
        if not status:
            status = ("interrupted" if meta.get("interrupt_requested") or "interrupt" in error.lower()
                      else "failed" if error or meta.get("subagent_ok") is False
                      else "completed" if final else "unknown")
        label = {"completed": "已完成", "failed": "失败", "interrupted": "已中断",
                 "orphaned": "执行已失联"}.get(status, "暂无活动执行")
        body = str(final or row.get("result") or current.get("result_preview") or "")
        parts = [f"子代理 {cid}（{desc}）· {label}", progress, body]
        if error and error not in body:
            parts.append("原因：" + error)
        if not body and not error:
            parts.append("暂无最终输出。")
        sections.append("\n".join(p for p in parts if p))
        if status in TERMINAL_SUBAGENT_STATUSES and (body or error):
            consumed.extend(rows)

    if not resume_raw:
        # A best-of-n aggregate has no child session of its own.
        for row in pending:
            if row.get("subagent_type") == "best-of-n-runner" and (row.get("result") or row.get("error")):
                sections.append(row.get("result") or row["error"])
                consumed.append(row)
    if not sections:
        return "当前会话下没有 subagent 结果可收集。", []
    return "\n\n".join(sections), consumed


def _busy_subagent_result(child_id: str) -> str:
    return (
        f"Error: Subagent {child_id} is already running. 本次补充要求尚未投递，"
        f"可通过 task(action='steer', resume={child_id!r}, steer_mode='append', prompt=...) 追加。"
    )


def _format_subagent_result(
    *,
    child_session_id: str,
    description: str,
    subagent_type: str,
    final_response: str,
    resumed: bool,
    status: str = "completed",
) -> str:
    if status == "running":
        return (
            f"Subagent running in background (ID: {child_session_id}, type: {subagent_type}, "
            f"description: {description}). "
            "后台任务完成后系统会自动通知。可以继续处理其他工作，或结束当前轮次。"
        )
    if status == "interrupted":
        tag = "续接已中断" if resumed else "已中断"
    elif status == "failed":
        tag = "续接失败" if resumed else "失败"
    else:
        tag = "续接完成" if resumed else "完成"
    header = (
        f"Subagent {tag} (ID: {child_session_id}, type: {subagent_type}, "
        f"description: {description})"
    )
    body = (final_response or "").strip() or "(无正文输出)"
    return f"{header}\n\n{body}"


def _is_subagent_user_interrupt_final(text: str) -> bool:
    """react_node 因 interrupt 标志提前退出时的 final 文案。"""
    t = (text or "").strip()
    if not t:
        return False
    if t.startswith("任务已由用户中断"):
        return True
    return t in ("interrupted",)


def _git_worktree_add(run_dir: Path, attempt: int, work_dir: Optional[Path] = None) -> Optional[Tuple[Path, str]]:
    """
    best-of-n：若 WORK_DIR 在 git 仓库内，为单次尝试创建 worktree。
    返回 (worktree_path, branch_name) 或 None。
    """
    work_dir = Path(work_dir or WORK_DIR).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    wt_path = run_dir / f"attempt_{attempt}_worktree"
    git_file = wt_path / ".git"
    if wt_path.exists() and git_file.exists():
        branch = f"subagent/best-of-restored-a{attempt}"
        return wt_path, branch
    try:
        git_root = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=hidden_flags(),
        )
        if git_root.returncode != 0:
            return None
        branch = f"subagent/best-of-{uuid.uuid4().hex[:8]}-a{attempt}"
        r = subprocess.run(
            ["git", "worktree", "add", "-B", branch, str(wt_path), "HEAD"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            creationflags=hidden_flags(),
        )
        if r.returncode != 0:
            logger.info("git worktree 跳过 attempt %s: %s", attempt, (r.stderr or r.stdout)[:200])
            return None
        logger.info("best-of-n worktree: %s branch=%s", wt_path, branch)
        return wt_path, branch
    except Exception as e:
        logger.debug("git worktree 不可用: %s", e)
        return None


def _git_root_and_relative_work_dir(work_dir: Optional[Path] = None) -> Optional[Tuple[Path, Path]]:
    work_dir = Path(work_dir or WORK_DIR).resolve()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=hidden_flags(),
        )
        if result.returncode != 0:
            return None
        root = Path((result.stdout or "").strip()).expanduser().resolve()
        relative = work_dir.relative_to(root)
        return root, relative
    except Exception:
        return None


def _managed_worktree_base(git_root: Path) -> Path:
    digest = hashlib.sha256(str(git_root).encode("utf-8")).hexdigest()[:12]
    return git_root.parent / ".myagent-worktrees" / f"{git_root.name}-{digest}"


def _create_managed_worktree(child_id: str, work_dir: Optional[Path] = None) -> Optional[Tuple[Path, Path, str, str]]:
    """Create a task worktree outside the main checkout.

    Returns ``(worktree_root, subagent_work_dir, branch, base_commit)``.
    """

    located = _git_root_and_relative_work_dir(work_dir)
    if located is None:
        return None
    git_root, relative_work_dir = located
    safe_child = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(child_id or "subagent"))[:48]
    base = _managed_worktree_base(git_root)
    base.mkdir(parents=True, exist_ok=True)
    worktree_root = base / safe_child
    if worktree_root.exists():
        return None
    branch = f"subagent/task-{safe_child[:12]}-{uuid.uuid4().hex[:8]}"
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(git_root),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            creationflags=hidden_flags(),
        )
        base_commit = (head.stdout or "").strip() if head.returncode == 0 else "HEAD"
        result = subprocess.run(
            ["git", "worktree", "add", "-b", branch, str(worktree_root), base_commit or "HEAD"],
            cwd=str(git_root),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            creationflags=hidden_flags(),
        )
        if result.returncode != 0:
            logger.warning(
                "managed subagent worktree create failed: %s",
                (result.stderr or result.stdout)[:1000],
            )
            return None
        subagent_work_dir = (worktree_root / relative_work_dir).resolve()
        subagent_work_dir.mkdir(parents=True, exist_ok=True)
        return worktree_root.resolve(), subagent_work_dir, branch, base_commit
    except Exception as exc:
        logger.warning("managed subagent worktree create failed: %s", exc)
        return None


def _git_worktree_remove(worktree_path: Path, branch: str = "", git_root: str | Path = "") -> None:
    """移除 git worktree 及临时分支（忽略非致命错误）。"""
    wt = Path(worktree_path)
    branch_name = (branch or "").strip()
    # Resolve ownership while the worktree still exists, never from a different
    # session's default project. Persisted ownership also works after removal.
    if not git_root and wt.is_dir():
        try:
            common = _worktree_command(wt, ["rev-parse", "--git-common-dir"])
            if common.returncode == 0:
                common_path = Path(common.stdout.strip())
                common_path = common_path if common_path.is_absolute() else wt / common_path
                git_root = common_path.resolve().parent
        except (OSError, ValueError):
            pass
    if not git_root:
        logger.warning("Cannot determine owning Git repository for worktree %s", wt)
        return
    git_cwd = str(Path(git_root).resolve())
    if wt.is_dir() or wt.is_file():
        try:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=git_cwd,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
                creationflags=hidden_flags(),
            )
        except Exception as e:
            logger.debug("git worktree remove 失败 %s: %s", wt, e)
        if wt.exists() and _safe_managed_worktree_path(wt, Path(git_cwd)):
            try:
                shutil.rmtree(wt, ignore_errors=True)
            except Exception:
                pass
    if branch_name.startswith("subagent/"):
        try:
            subprocess.run(
                ["git", "branch", "-D", branch_name],
                cwd=git_cwd,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                creationflags=hidden_flags(),
            )
        except Exception as e:
            logger.debug("git branch -D 失败 %s: %s", branch_name, e)


def _safe_managed_worktree_path(path: Path, git_root: Optional[Path] = None) -> bool:
    """Allow fallback deletion only for paths created by subagent worktree code."""

    try:
        resolved = path.expanduser().resolve()
        located = (git_root, Path(".")) if git_root else None
        if located is not None:
            managed = _managed_worktree_base(located[0]).resolve()
            resolved.relative_to(managed)
            return resolved != managed
    except Exception:
        pass
    try:
        sessions = Path(session_manager.sessions_dir).resolve()
        resolved.relative_to(sessions)
        return "worktree" in resolved.name.lower() or "_best_of" in {
            part.lower() for part in resolved.parts
        }
    except Exception:
        return False


def _persist_worktree_meta(child_id: str, worktree_path: Path, branch: str) -> None:
    located = _git_root_and_relative_work_dir(_task_workspace(child_id))
    relative = located[1] if located else Path(".")
    session_manager.patch_subagent_metadata(
        child_id,
        {
            "git_worktree_path": str(worktree_path),
            "subagent_work_dir": str((worktree_path / relative).resolve()),
            "git_worktree_branch": branch,
            "git_worktree_main_root": str(located[0]) if located else "",
        },
    )


def cleanup_git_worktree_for_session(child_session_id: str) -> None:
    """按 subagent metadata 清理关联 git worktree。"""
    try:
        meta = session_manager._load_metadata(child_session_id)
    except Exception:
        return
    if not isinstance(meta, dict):
        return
    wt_raw = str(meta.get("git_worktree_path") or "").strip()
    branch = str(meta.get("git_worktree_branch") or "").strip()
    if not wt_raw:
        return
    _git_worktree_remove(Path(wt_raw), branch, meta.get("git_worktree_main_root") or "")
    session_manager.patch_subagent_metadata(
        child_session_id,
        {
            "git_worktree_path": "",
            "subagent_work_dir": "",
            "git_worktree_branch": "",
            "git_worktree_state": "discarded",
        },
    )


def _persist_managed_worktree(
    child_id: str,
    worktree_root: Path,
    subagent_work_dir: Path,
    branch: str,
    base_commit: str,
) -> None:
    source_root = _task_workspace(child_id)
    located = _git_root_and_relative_work_dir(source_root)
    git_root = located[0] if located is not None else source_root
    session_manager.patch_subagent_metadata(
        child_id,
        {
            "git_worktree_path": str(worktree_root),
            "subagent_work_dir": str(subagent_work_dir),
            "git_worktree_branch": branch,
            "git_worktree_base_commit": str(base_commit or ""),
            "git_worktree_main_root": str(git_root),
            "git_worktree_state": "active",
            "git_worktree_managed": True,
            "git_worktree_retained": True,
        },
    )


def _worktree_command(
    cwd: Path,
    args: List[str],
    *,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        creationflags=hidden_flags(),
    )


def _load_managed_worktree_meta(child_id: str) -> Dict[str, Any]:
    meta = session_manager._load_metadata(child_id)
    if not isinstance(meta, dict):
        return {}
    return meta


def manage_subagent_worktree(
    parent_session_id: str,
    child_id: str,
    operation: str,
) -> str:
    """Inspect or finalize one managed task worktree."""

    validated = session_manager.validate_subagent_resume(parent_session_id, child_id)
    if not validated:
        return f"Error: subagent {child_id!r} does not exist or belongs to another session."
    meta = _load_managed_worktree_meta(validated)
    root_raw = str(meta.get("git_worktree_path") or "").strip()
    branch = str(meta.get("git_worktree_branch") or "").strip()
    state = str(meta.get("git_worktree_state") or ("active" if root_raw else "none"))
    op = str(operation or "status").strip().lower()
    if op not in {"status", "diff", "retain", "merge", "discard"}:
        return "Error: worktree_action must be status, diff, retain, merge, or discard."
    if not root_raw:
        last_path = str(meta.get("git_worktree_last_path") or "").strip()
        return (
            f"Subagent {validated} has no active managed worktree "
            f"(state={state}, last_path={last_path or '(none)'})."
        )
    root = Path(root_raw).expanduser().resolve()
    if op in {"merge", "discard"} and subagent_registry.is_running(validated):
        return f"Error: subagent {validated} is still running; interrupt or wait before {op}."
    if not root.is_dir():
        session_manager.patch_subagent_metadata(
            validated,
            {
                "git_worktree_state": "missing",
                "git_worktree_last_path": str(root),
                "git_worktree_path": "",
                "subagent_work_dir": "",
            },
        )
        return f"Error: managed worktree is missing: {root}"

    status_result = _worktree_command(root, ["status", "--short"])
    status_text = (status_result.stdout or status_result.stderr or "").strip()
    if op == "status":
        return (
            f"Managed worktree for {validated}\n"
            f"state={state}\npath={root}\nbranch={branch or '(unknown)'}\n"
            f"changes:\n{status_text or '(clean)'}"
        )
    if op == "diff":
        unstaged = _worktree_command(root, ["diff", "--no-ext-diff", "--"]).stdout or ""
        staged = _worktree_command(root, ["diff", "--cached", "--no-ext-diff", "--"]).stdout or ""
        untracked = _worktree_command(
            root, ["ls-files", "--others", "--exclude-standard"]
        ).stdout or ""
        body = (
            f"status:\n{status_text or '(clean)'}\n\n"
            f"unstaged diff:\n{unstaged or '(none)'}\n\n"
            f"staged diff:\n{staged or '(none)'}\n\n"
            f"untracked files:\n{untracked or '(none)'}"
        )
        cap = 60_000
        return body if len(body) <= cap else body[:cap] + "\n\n[diff truncated]"
    if op == "retain":
        session_manager.patch_subagent_metadata(
            validated,
            {
                "git_worktree_state": "retained",
                "git_worktree_retained": True,
            },
        )
        return f"Retained managed worktree for {validated}: {root} ({branch})."
    if op == "discard":
        _git_worktree_remove(root, branch, meta.get("git_worktree_main_root") or "")
        session_manager.patch_subagent_metadata(
            validated,
            {
                "git_worktree_last_path": str(root),
                "git_worktree_last_branch": branch,
                "git_worktree_path": "",
                "subagent_work_dir": "",
                "git_worktree_branch": "",
                "git_worktree_state": "discarded",
                "git_worktree_retained": False,
            },
        )
        return f"Discarded managed worktree for {validated}: {root}."

    # merge
    main_root_raw = str(meta.get("git_worktree_main_root") or "").strip()
    main_root = Path(main_root_raw).resolve() if main_root_raw else None
    if main_root is None or not main_root.is_dir():
        located = _git_root_and_relative_work_dir(_task_workspace(parent_session_id))
        main_root = located[0] if located is not None else None
    if main_root is None:
        return "Error: cannot locate the main Git worktree for merge."
    main_status = _worktree_command(main_root, ["status", "--porcelain"])
    if main_status.returncode != 0:
        return f"Error: cannot inspect main worktree: {(main_status.stderr or '').strip()}"
    if (main_status.stdout or "").strip():
        return (
            "Error: main worktree is not clean; merge was not attempted. "
            "Commit/stash its changes or use worktree_action=diff and merge manually."
        )
    if status_text:
        add = _worktree_command(root, ["add", "-A"])
        if add.returncode != 0:
            return f"Error: failed to stage worktree changes: {(add.stderr or '').strip()}"
        commit = _worktree_command(
            root,
            ["commit", "-m", f"SugarAgent subagent {validated[:12]}"],
        )
        if commit.returncode != 0:
            return f"Error: failed to commit worktree changes: {(commit.stderr or commit.stdout).strip()}"
    ahead = _worktree_command(main_root, ["rev-list", "--count", f"HEAD..{branch}"])
    if ahead.returncode != 0:
        return f"Error: cannot compare worktree branch: {(ahead.stderr or '').strip()}"
    if int((ahead.stdout or "0").strip() or 0) > 0:
        merged = _worktree_command(main_root, ["merge", "--no-ff", "--no-edit", branch])
        if merged.returncode != 0:
            _worktree_command(main_root, ["merge", "--abort"], timeout=30)
            return (
                "Error: merge conflicted or failed; the merge was aborted and the "
                f"worktree was retained. {(merged.stderr or merged.stdout).strip()}"
            )
    merge_commit = (_worktree_command(main_root, ["rev-parse", "HEAD"]).stdout or "").strip()
    _git_worktree_remove(root, branch, main_root)
    session_manager.patch_subagent_metadata(
        validated,
        {
            "git_worktree_last_path": str(root),
            "git_worktree_last_branch": branch,
            "git_worktree_path": "",
            "subagent_work_dir": "",
            "git_worktree_branch": "",
            "git_worktree_state": "merged",
            "git_worktree_retained": False,
            "git_worktree_merge_commit": merge_commit,
        },
    )
    return f"Merged subagent {validated} into {main_root}; HEAD={merge_commit}."


def cleanup_best_of_run_worktrees(parent_session_id: str, run_id: str) -> None:
    """清理某次 best-of-n 运行目录下全部 attempt worktree。"""
    if not run_id:
        return
    run_dir = (
        session_manager._get_session_path(parent_session_id)
        / "subagents"
        / "_best_of"
        / str(run_id)
    )
    if not run_dir.is_dir():
        return
    manifest = run_dir / "worktrees.json"
    entries: List[Dict[str, str]] = []
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, list):
                entries = [x for x in data if isinstance(x, dict)]
        except Exception:
            entries = []
    for item in entries:
        _git_worktree_remove(
            Path(str(item.get("path") or "")),
            str(item.get("branch") or ""),
            item.get("git_root") or "",
        )
    try:
        shutil.rmtree(run_dir, ignore_errors=True)
    except Exception:
        pass
    logger.info("已清理 best-of-n worktrees run_id=%s", run_id)


def _register_best_of_worktree(
    parent_session_id: str, run_id: str, attempt: int, wt_path: Path, branch: str
) -> None:
    run_dir = (
        session_manager._get_session_path(parent_session_id)
        / "subagents"
        / "_best_of"
        / str(run_id)
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = run_dir / "worktrees.json"
    rows: List[Dict[str, str]] = []
    if manifest.is_file():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if isinstance(data, list):
                rows = [x for x in data if isinstance(x, dict)]
        except Exception:
            rows = []
    rows.append(
        {
            "attempt": str(attempt),
            "path": str(wt_path),
            "branch": branch,
            "child_hint": "",
            "git_root": str((_git_root_and_relative_work_dir(_task_workspace(parent_session_id)) or ("",))[0]),
        }
    )
    manifest.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")


async def _admit_followup(child_id, parent_id, parent_actor, parent_run_id, next_run, args):
    """Return a tool reply, or reserve this child and return its initial-turn receipt."""
    import agent_loop as loop
    from session_lifecycle import is_run_active, is_session_deleted
    from session_permissions import turn_identity

    steer = args["action"] == "steer"
    mode = str(args.get("steer_mode") or ("interrupt" if steer else "append")).strip().lower()
    if mode not in {"interrupt", "append"}:
        return "Error: invalid steer mode.", ""
    prompt = str(args["prompt"]).strip()
    key = str(args.get("client_id") or "").strip()
    if key:
        scope = json.dumps([parent_id, turn_identity(parent_actor), key]).encode()
        key = "parent:" + hashlib.sha256(scope).hexdigest()
    closing_run = ""
    registry = subagent_registry
    while True:
        with loop._steer_fence_registration_lock(child_id):
            if (is_session_deleted(child_id)
                    or session_manager.validate_subagent_resume(parent_id, child_id) != child_id
                    or not same_subagent_actor(get_turn_actor(parent_id), parent_actor)):
                return "Error: follow-up identity changed. Message not delivered.", ""
            denied = _check_subagent_reuse_identity(parent_id, child_id)
            if denied:
                return denied, ""
            active = registry.active_run_id(child_id)
            if key:
                previous = loop.get_session_steer(child_id, client_id=key).get("item")
                if previous:
                    if previous["content"] != prompt:
                        return "Error: conflicting follow-up client_id. Message not delivered.", ""
                    status = previous["state"]
                    if status != "consumed" and (not active or previous.get("target_run_id") != active
                                                 or status in {"failed", "cancelled"}):
                        return f"Error: previous follow-up {status}. No redelivery.", ""
                    return f"Duplicate follow-up for {child_id} ({status}). No redelivery.", ""
            if is_run_active(child_id) or loop.has_registered_run(child_id):
                return "Error: manual run owns this child. Message not delivered.", ""
            if active and closing_run and active != closing_run:
                return "Error: child run changed. Message not delivered.", ""
            if (steer or active or closing_run) and session_manager.is_interrupt_requested(child_id):
                return "Error: subagent stopped. Message not delivered.", ""
            if not active:
                meta = session_manager._load_metadata(child_id) or {}
                if (steer or closing_run) and (
                    meta.get("subagent_run_status") != "completed"
                    or not meta.get("subagent_run_id") or meta.get("subagent_error") or meta.get("archived")
                    or meta.get("subagent_run_error") or meta.get("subagent_ok") is False
                    or meta.get("subagent_run_manual")
                    or (closing_run and meta["subagent_run_id"] != closing_run)
                ):
                    return "Error: no successful completed run to continue. Message not delivered.", ""
                if not registry.try_reserve(child_id, next_run, parent_session_id=parent_id):
                    return _busy_subagent_result(child_id), ""
                registry.set_parent_run(child_id, parent_run_id)
                if not key:
                    return "", ""
            closed = registry._closing.get(active)
            if closed is not None:
                closing_run = active
            else:
                try:
                    queued = loop.enqueue_session_steer(
                        child_id, prompt, client_id=key, source_run_id=parent_run_id,
                        target_run_id=active or next_run, mode=mode, source="parent_agent",
                    )
                    if not queued.get("ok") or queued.get("deduplicated"):
                        if not active:
                            registry._release(child_id, next_run)
                        return "Error: follow-up not admitted or already queued.", ""
                    item_id = queued["item"]["id"]
                    registry._admitted.setdefault(active or next_run, set()).add(item_id)
                except BaseException:
                    if not active:
                        registry._release(child_id, next_run)
                    raise
                if not active:
                    return "", item_id
                registry.set_parent_run(child_id, parent_run_id)
                aborted = mode == "interrupt" and loop.abort_session_steer_run(
                    child_id, reason="parent_steer", expected_run_id=active,
                )
                return (f"Queued steer for running subagent {child_id}: "
                        f"id={item_id}, mode={mode}, interrupted_current_step={aborted}."), ""
        # Only a sealed run can reach here. Yield to its terminal writes, never
        # hold the registration lock across an await or wait for model work.
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(closed)), timeout=2)
        except asyncio.TimeoutError:
            return "Error: child still finalizing. Message not delivered.", ""


async def _execute_subagent_run(
    *,
    child_id: str,
    parent_session_id: str,
    user_text: str,
    description: str,
    subagent_type: str,
    resumed: bool,
    parent_emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
    run_in_background: bool = False,
    parent_run_id: str = "",
    parent_change_review_turn_id: str = "",
    image_attachments: Optional[List[dict]] = None,
    image_paths: Optional[List[str]] = None,
    pre_reserved_run_id: str = "",
    parent_actor: Optional[dict] = None,
    followup: Optional[dict] = None,
) -> str:
    """单次 subagent react_node 执行（可前台或后台）。"""
    from attachments import get_attachment_store
    from attachments.admission import AdmissionContext, admit_content_async
    from attachments.request_budget import walk_images
    from session_control import configuration as _sc_config
    from session_permissions import clear_turn_actor, set_turn_actor

    # 在父轮次仍活跃时捕获身份与控制面上下文，确保前台/后台子代理都严格继承父级权限，不静默提权到 owner。
    parent_actor = subagent_actor_snapshot(
        get_turn_actor(parent_session_id) if parent_actor is None else parent_actor
    )
    if not parent_actor:
        raise PermissionError("Missing subagent execution identity")
    parent_control_active = _sc_config._active.get()
    parent_principal = _sc_config._principal_context.get()
    subagent_run_id = pre_reserved_run_id or uuid.uuid4().hex
    receipt = ""
    if followup:
        reply, receipt = await _admit_followup(
            child_id, parent_session_id, parent_actor, parent_run_id, subagent_run_id, followup,
        )
        if reply:
            return reply
        pre_reserved_run_id = subagent_run_id
    acquired = (
        subagent_registry.owns(child_id, subagent_run_id)
        if pre_reserved_run_id and hasattr(subagent_registry, "owns")
        else await subagent_registry.reserve(
            child_id, subagent_run_id, parent_session_id=parent_session_id,
        )
    )
    if acquired and not followup and parent_run_id and hasattr(subagent_registry, "set_parent_run"):
        subagent_registry.set_parent_run(child_id, str(parent_run_id).strip())
    if not acquired:
        if pre_reserved_run_id:
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                "execution was interrupted before start", parent_emit,
                run_id=pre_reserved_run_id,
            )
        return _busy_subagent_result(child_id)

    state: Dict[str, Any] = {}
    files_touched: Set[str] = set()
    run_terminalized = False
    run_outcome = "failed"
    delivery_lock = asyncio.Lock()

    async def emit_parent(event: Dict[str, Any]) -> None:
        if not parent_emit:
            return
        try:
            sent = parent_emit(event)
            if hasattr(sent, "__await__"):
                await sent
        except Exception:
            logger.warning("subagent parent event delivery failed: %s", child_id,
                           exc_info=True)

    def prepare_child_event(ev: Dict[str, Any]) -> Dict[str, Any]:
        if str(ev.get("type") or "") == "tool_call":
            tool_name = str(ev.get("tool_name") or ev.get("name") or "")
            if tool_name in {
                "write_file",
                "apply_patch",
                "delete_file",
                "web_download",
                "run_shell",
            }:
                args = ev.get("tool_args") if isinstance(ev.get("tool_args"), dict) else {}
                for key in ("path", "target_directory", "output_path", "workdir"):
                    value = str(args.get(key) or "").strip()
                    if value:
                        files_touched.add(value[:2000])
                patch_text = str(args.get("patch") or "")
                if tool_name == "apply_patch" and patch_text:
                    for match in re.finditer(
                        r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$",
                        patch_text,
                        flags=re.MULTILINE,
                    ):
                        files_touched.add(match.group(1).strip()[:2000])
        ev = dict(ev)
        ev.setdefault("run_id", subagent_run_id)
        ev.setdefault("stream_seq", state.get("_active_stream_seq"))
        ev_type = str(ev.get("type") or "")
        if (
            ev_type in {
                "approval_requested",
                "tool_approval_required",
                "approval_resolved",
                "approval_cancelled",
                "approval_expired",
            }
            and not str(ev.get("source") or "").strip()
        ):
            parent_ch = str(parent_actor.get("channel") or "").strip().lower()
            if parent_ch in {"desktop", "webui", "remote"}:
                ev["source"] = parent_ch
            elif not parent_ch and parent_control_active is None:
                ev["source"] = "desktop"
            else:
                ev["source"] = "subagent"
        return ev

    async def publish_child_event(ev: Dict[str, Any]) -> None:
        # The combined-commit receipt is private, including on the parent bus.
        ev = {key: value for key, value in ev.items() if key != "_runtime_v2_committed"}
        # Child pages subscribe to their own event bus. Persisting a UI event
        # alone updates history, but does not wake their live SSE observer.
        # Note: session_event_bus.publish_session_event automatically forwards
        # approval_*/tool_approval_required/interaction_* events once up to
        # ancestor sessions via publish_to_ancestors (preserving `source`).
        try:
            from session_event_bus import publish_session_event
            await publish_session_event(child_id, dict(ev))
        except Exception:
            logger.warning("could not publish child live event %s", child_id, exc_info=True)
        # A background run outlives the temporary parent ReAct loop. Live
        # forwarding through the parent emit callback is no longer safe after
        # that loop closes, while approval events reach parent_session_id via
        # session_event_bus -> publish_to_ancestors above without duplication.
        if parent_emit and not run_in_background and should_forward_subagent_event_to_parent(ev):
            tagged = tag_subagent_forward_event(ev, agent_id=child_id)
            await emit_parent(tagged)

    @local_operation("event_delivery", slow_ms=200)
    async def deliver_child_events(*, events, state, session_id, run_id, event):
        async with delivery_lock:
            # execution_metrics.start_run registers this exact child/run with
            # the process-wide 15s heartbeat pump. Status readers prefer that
            # shared observability heartbeat. Rewriting lifecycle metadata here
            # duplicated it and made every delivery wait on unrelated file IO.
            # Metadata still commits at start and terminal ownership boundaries.
            rows = [prepare_child_event(row) for row in events]
            from runtime_v2 import runtime_v2_primary, runtime_v2_strict
            combined = getattr(session_manager, "commit_execution_ui_events", None)
            if (len(rows) > 1 and runtime_v2_primary() and runtime_v2_strict() and callable(combined)
                    and all(row.get("type") == "tool_call" and not row.get("_subagent_forward")
                            and should_persist_ui_event(row, session_meta={"is_subagent": True})
                            for row in rows)):
                cancelled = threading.Event()
                try:
                    committed = await asyncio.to_thread(combined, child_id, rows, cancel_event=cancelled)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                if len(committed) != len(rows):
                    raise RuntimeError("subagent UI batch did not commit all results")
                # No child/parent observer sees the batch until all facts commit.
                for row in committed:
                    await publish_child_event(row)
                return
            for row in rows:
                row = await persist_execution_event(session_manager, child_id, row, commit_ui=True)
                if (not row.get("_runtime_v2_committed")
                        and should_persist_ui_event(row, session_meta={"is_subagent": True})):
                    await _await_subagent_write(session_manager.append_ui_event, child_id, row)
                await publish_child_event(row)

    async def child_emit(ev: Dict[str, Any]) -> None:
        await deliver_child_events(events=[ev], state=state, session_id=child_id,
                                   run_id=subagent_run_id, event=ev.get("type", ""))

    async def child_emit_batch(events: List[Dict[str, Any]]) -> None:
        await deliver_child_events(events=events, state=state, session_id=child_id,
                                   run_id=subagent_run_id, event="tool_result_batch")

    child_emit.tool_batch = child_emit_batch

    async def _publish_child_bus_only(ev: Dict[str, Any]) -> None:
        try:
            from session_event_bus import publish_session_event
            await publish_session_event(child_id, dict(ev))
        except Exception:
            logger.warning("could not publish child lifecycle event %s", child_id, exc_info=True)

    def _persist_child_lifecycle_sync(
        event_type: str,
        *,
        error: str = "",
        reason: str = "",
    ) -> None:
        if not subagent_run_id or not _runtime_v2_primary():
            return
        mirror_fn = getattr(session_manager, "_runtime_mirror", None)
        if not callable(mirror_fn):
            return
        payload: Dict[str, Any] = {"mode": "subagent"}
        if event_type != "run_started":
            payload["operation_id"] = f"terminal:{subagent_run_id}"
        if reason:
            payload["reason"] = reason
        try:
            mirror = mirror_fn()
            if event_type == "run_started":
                mirror.mirror_run_started(child_id, run_id=subagent_run_id, payload=payload)
            elif event_type == "run_finished":
                mirror.mirror_run_finished(child_id, run_id=subagent_run_id, payload=payload)
            elif event_type == "run_interrupted":
                mirror.mirror_run_interrupted(child_id, run_id=subagent_run_id, payload=payload)
            elif event_type == "run_failed":
                mirror.mirror_run_failed(
                    child_id, error=error or reason or "failed",
                    run_id=subagent_run_id, payload=payload,
                )
        except Exception:
            logger.warning(
                "could not persist child %s for %s", event_type, child_id, exc_info=True
            )

    def _current_parent_run_id() -> str:
        reader = getattr(subagent_registry, "parent_run", None)
        if callable(reader):
            return reader(child_id, str(parent_run_id or "").strip())
        return str(parent_run_id or "").strip()

    async def _emit_child_terminal(
        *,
        status: str,
        final_text: str = "",
        error: str = "",
        reason: str = "",
        persist_final: bool = True,
    ) -> None:
        final_ev = None
        if final_text:
            final_ev = {
                "type": "final",
                "content": final_text,
                **({"run_id": subagent_run_id} if subagent_run_id else {}),
            }
            if persist_final:
                try:
                    session_manager.append_ui_event(child_id, dict(final_ev))
                except Exception:
                    logger.warning("could not persist child final: %s", child_id, exc_info=True)
        terminal_type = (
            "run_finished" if status == "completed"
            else "run_interrupted" if status == "interrupted"
            else "run_failed"
        )
        _persist_child_lifecycle_sync(terminal_type, error=error, reason=reason)
        terminal_ev: Dict[str, Any] = {
            "type": terminal_type,
            "run_id": subagent_run_id,
            "ephemeral": True,
        }
        if reason:
            terminal_ev["reason"] = reason
        if error and terminal_type == "run_failed":
            terminal_ev["error"] = error
        if terminal_type in {"run_interrupted", "run_failed"}:
            try:
                await asyncio.shield(persist_execution_event(session_manager, child_id, dict(terminal_ev)))
            except BaseException:
                logger.warning("could not close child execution journal: %s", child_id, exc_info=True)
        try:
            if final_ev is not None:
                await asyncio.shield(_publish_child_bus_only(final_ev))
            if subagent_run_id:
                await asyncio.shield(_publish_child_bus_only(terminal_ev))
        except BaseException:
            logger.warning("could not publish child terminal events: %s", child_id, exc_info=True)

    def _append_parent_pending_result(
        *,
        status: str,
        result: str = "",
        error: str = "",
        output_file: str = "",
        write_pending: bool = True,
    ) -> None:
        nonlocal run_terminalized, run_outcome
        body = (result or "").strip()
        err = (error or "").strip()
        if not body and err:
            body = (
                f"Subagent {status} (ID: {child_id}, type: {subagent_type}, "
                f"description: {description})\n\nError: {err}"
            )
        session_manager.upsert_subagent_task(
            parent_session_id,
            child_id,
            {
                "status": status,
                "run_id": subagent_run_id,
                "result_preview": body[:500],
                "error": err,
                "output_file": output_file,
                "finished_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        _patch_subagent_run_lifecycle(
            child_id,
            status=status,
            run_id=subagent_run_id,
            error=err,
        )
        run_terminalized = True
        run_outcome = status
        if write_pending:
            try:
                session_manager.append_pending_subagent_result(
                    parent_session_id,
                    {"agent_id": child_id, "run_id": subagent_run_id,
                     "description": description, "subagent_type": subagent_type,
                     "status": status, "result": body, "error": err,
                     "output_file": output_file,
                     "finished_at": datetime.now(timezone.utc).isoformat(),
                     "parent_run_id": _current_parent_run_id(),
                     "actor": parent_actor},
                )
            except Exception:
                logger.warning("could not write pending subagent result: %s", child_id,
                               exc_info=True)
        if files_touched:
            try:
                session_manager.patch_subagent_metadata(
                    child_id,
                    {"subagent_files_touched": sorted(files_touched)[:500]},
                )
            except OSError:
                logger.warning("could not record subagent touched files: %s", child_id,
                               exc_info=True)
        if run_in_background:
            try:
                from session_event_bus import publish_session_event
                asyncio.get_running_loop().create_task(publish_session_event(
                    parent_session_id,
                    {"type": "subagent_finish", "agent_id": child_id,
                     "description": description, "subagent_type": subagent_type,
                     "ok": status == "completed", "error": err, "ephemeral": True},
                ))
            except Exception:
                logger.warning("could not publish subagent finish: %s", child_id,
                               exc_info=True)

    async def _fail_before_execution(error: str) -> str:
        """Terminalize a run that was persisted as running but never acquired execution ownership."""
        err = (error or "subagent execution failed to start").strip()
        result_text = f"Error: subagent {child_id} failed to start: {err}"
        # A lost reservation can mean a newer run already owns this child. In
        # that case its fresh running row/lifecycle must win over this stale
        # launch attempt.
        if subagent_registry.is_running(child_id):
            return result_text
        output_file = ""
        for label, action in (
            ("lifecycle", lambda: _patch_subagent_run_lifecycle(
                child_id, status="failed", run_id=subagent_run_id, error=err)),
            ("task index", lambda: session_manager.upsert_subagent_task(
                parent_session_id, child_id,
                {"status": "failed", "run_id": subagent_run_id, "error": err,
                 "finished_at": datetime.now(timezone.utc).isoformat()})),
            ("child metadata", lambda: session_manager.patch_subagent_metadata(
                child_id, {"subagent_ok": False, "subagent_error": err})),
            ("child final", lambda: session_manager.append_ui_event(
                child_id, {"type": "final", "content": result_text, "run_id": subagent_run_id})),
        ):
            try:
                action()
            except Exception:
                logger.warning("subagent startup failure could not write %s: %s", label,
                               child_id, exc_info=True)
        await _emit_child_terminal(
            status="failed", final_text=result_text, error=err, persist_final=False,
        )
        try:
            output_file = session_manager.write_subagent_output(child_id, result_text)
        except Exception:
            logger.warning("subagent startup failure could not save output: %s", child_id,
                           exc_info=True)
        if run_in_background:
            try:
                session_manager.append_pending_subagent_result(
                    parent_session_id,
                    {"agent_id": child_id, "run_id": subagent_run_id,
                     "description": description, "subagent_type": subagent_type,
                     "status": "failed", "result": result_text, "error": err,
                     "output_file": output_file,
                     "parent_run_id": _current_parent_run_id(),
                     "actor": parent_actor,
                     "finished_at": datetime.now(timezone.utc).isoformat()},
                )
            except Exception:
                logger.warning("subagent startup failure could not notify parent: %s", child_id,
                               exc_info=True)
        if parent_emit:
            try:
                r = parent_emit(
                {
                    "type": "subagent_finish",
                    "agent_id": child_id,
                    "description": description,
                    "subagent_type": subagent_type,
                    "ok": False,
                    "error": err,
                }
            )
                if hasattr(r, "__await__"):
                    await r
            except Exception:
                logger.warning("subagent startup failure could not emit finish: %s", child_id,
                               exc_info=True)
        return result_text

    try:
        if not followup or followup["action"] != "steer":
            session_manager.clear_interrupt(child_id)
        admitted = await admit_content_async(
            [{"type": "text", "text": user_text},
             *[{"type": "image", "attachment": ref} for ref in image_attachments or []],
             *[{"type": "local_file", "local_file": {"path": path}} for path in image_paths or []]],
            AdmissionContext(get_attachment_store()), scan_paths=True,
            scan_remote=True, strict=True,
        )
        if followup and (not subagent_registry.owns(child_id, subagent_run_id)
                         or session_manager.is_interrupt_requested(child_id)):
            raise RuntimeError("follow-up interrupted before delivery")
        image_attachments = [block["attachment"] for block in walk_images(admitted)]
        prev_work, prev_llm, key_context = _load_subagent_run_histories(child_id)
        user_message = UserMessage(
            content=admitted if admitted != [{"type": "text", "text": user_text}] else user_text
        )
        new_work = prev_work + [user_message]
        new_llm = prev_llm + [user_message]
        state = {
            "dialogue": derive_dialogue_from_assistant_history(new_llm),
            "work_messages": new_work,
            "llm_history": new_llm,
            "user_input": user_text,
            "final_response": "",
            "stream_events": [],
            "final_printed": False,
            "session_id": child_id,
            "llm_calls": [],
            "key_context": key_context,
            "_subagent_parent_session_id": parent_session_id,
            "_subagent_run_id": subagent_run_id,
            "_runtime_v2_run_id": subagent_run_id,
            "_change_review_turn_id": str(parent_change_review_turn_id or parent_run_id or subagent_run_id),
            **({"_runtime_v2_parent_run_id": parent_run_id} if parent_run_id else {}),
        }
        todo_manager.sync_session_from_key_context(child_id, key_context or "")
        _commit_subagent_initial_turn(
            child_id, subagent_run_id, user_message, user_text,
            image_attachments or [], new_work, new_llm, key_context,
        )
        if receipt:
            from agent_loop import transition_session_steer
            if not transition_session_steer(child_id, receipt, {"queued"}, "consumed")["ok"]:
                raise RuntimeError("follow-up receipt changed during startup")
        session_manager.upsert_subagent_task(
            parent_session_id, child_id,
            {"agent_id": child_id, "run_id": subagent_run_id,
             "parent_session_id": parent_session_id, "description": description,
             "subagent_run_actor": parent_actor, "subagent_parent_run_id": parent_run_id, "subagent_run_manual": False,
             "subagent_type": subagent_type, "status": "running",
             "background": bool(run_in_background), "resumed": bool(resumed),
             "started_at": datetime.now(timezone.utc).isoformat()},
        )
        _patch_subagent_run_lifecycle(child_id, status="running", run_id=subagent_run_id,
                                      actor=parent_actor, parent_run_id=parent_run_id)
    except BaseException as exc:
        await subagent_registry.unregister(child_id, subagent_run_id)
        if isinstance(exc, asyncio.CancelledError):
            try:
                await _fail_before_execution("cancelled during startup")
            finally:
                raise
        logger.exception("subagent startup failed: %s", child_id)
        return await _fail_before_execution(str(exc))
    if hasattr(subagent_registry, "owns") and not subagent_registry.owns(child_id, subagent_run_id):
        return await _fail_before_execution("execution was interrupted before start")

    async def _run_core(*, background: bool = False, emit_start: bool = True) -> str:
        from agent_loop import _continue_with_queued_turn, react_node

        if parent_emit and emit_start:
            await emit_parent({
                "type": "subagent_start", "agent_id": child_id,
                "description": description, "subagent_type": subagent_type,
                "resumed": resumed, "background": background,
            })
        if parent_emit and not background:
            await emit_parent({
                "type": "user", "content": user_text,
                "attachments": image_attachments or [],
                "agent_id": child_id, "_subagent_forward": True,
            })
        await _await_subagent_write(_persist_child_lifecycle_sync, "run_started")
        if subagent_run_id:
            await _publish_child_bus_only(
                {"type": "run_started", "run_id": subagent_run_id, "ephemeral": True}
            )
        try:
            state_out = await react_node(state, emit=child_emit)
            # A parent may have enqueued after the last ReAct inbox poll.
            # Drain only a healthy run and seal before emitting the final.
            while (hasattr(subagent_registry, "seal")
                   and not subagent_registry.seal(child_id, subagent_run_id)):
                final = str(state_out.get("final_response") or "").strip()
                if (not final or _is_subagent_user_interrupt_final(final)
                        or not await _continue_with_queued_turn(state_out, child_emit, subagent_followup=True)):
                    subagent_registry.seal(child_id, subagent_run_id, terminal=True)
                    break
                state_out = await react_node(state_out, emit=child_emit)
        except asyncio.CancelledError:
            if hasattr(subagent_registry, "seal"):
                subagent_registry.seal(child_id, subagent_run_id, terminal=True)
            state["_subagent_finalize_started_perf"] = time.perf_counter()
            interrupted_text = "Subagent interrupted."
            session_manager.patch_subagent_metadata(
                child_id, {"subagent_ok": False, "subagent_error": "interrupted"}
            )
            await _emit_child_terminal(
                status="interrupted", final_text=interrupted_text, reason="interrupted",
            )
            output_file = session_manager.write_subagent_output(
                child_id,
                interrupted_text + "\n",
            )
            _append_parent_pending_result(
                status="interrupted",
                error="interrupted",
                output_file=output_file,
                write_pending=background,
            )
            if parent_emit and not background:
                await emit_parent({
                    "type": "subagent_finish", "agent_id": child_id,
                    "description": description, "ok": False,
                    "error": "interrupted",
                })
            raise
        except Exception as e:
            if hasattr(subagent_registry, "seal"):
                subagent_registry.seal(child_id, subagent_run_id, terminal=True)
            state["_subagent_finalize_started_perf"] = time.perf_counter()
            logger.exception("subagent react_node 失败: %s", e)
            session_manager.patch_subagent_metadata(
                child_id, {"subagent_ok": False, "subagent_error": str(e)}
            )
            result_text = f"Error: subagent 执行异常：{e}"
            await _emit_child_terminal(
                status="failed", final_text=result_text, error=str(e),
            )
            output_file = session_manager.write_subagent_output(child_id, result_text)
            _append_parent_pending_result(
                status="failed",
                result=result_text,
                error=str(e),
                output_file=output_file,
                write_pending=background,
            )
            if parent_emit and not background:
                await emit_parent({
                    "type": "subagent_finish", "agent_id": child_id,
                    "description": description, "ok": False,
                    "error": str(e),
                })
            return result_text
        finally:
            state.setdefault("_subagent_finalize_started_perf", time.perf_counter())
            try:
                worktree_meta = session_manager._load_metadata(child_id) or {}
            except Exception:
                worktree_meta = {}
            if not bool(worktree_meta.get("git_worktree_managed")):
                cleanup_git_worktree_for_session(child_id)

        final_response = str(state_out.get("final_response") or "").strip()
        _persist_subagent_run_state(child_id, state_out)
        interrupted = _is_subagent_user_interrupt_final(final_response)
        limit_reached = bool(state_out.get("react_limit_reached"))
        missing_final = not bool(final_response)
        run_error = str(state_out.get("_run_error") or "").strip()
        pending_status = "interrupted" if interrupted else ("failed" if (run_error or limit_reached or missing_final) else "completed")
        subagent_error = "max_react_iter" if limit_reached else ("interrupted" if interrupted else (run_error or ("missing_final" if missing_final else "")))
        await _emit_child_terminal(
            status=pending_status,
            final_text=final_response,
            error=subagent_error,
            reason="interrupted" if pending_status == "interrupted" else "",
        )
        result_text = _format_subagent_result(
            child_session_id=child_id,
            description=description,
            subagent_type=subagent_type,
            final_response=final_response,
            resumed=resumed,
            status=pending_status,
        )
        output_file = session_manager.write_subagent_output(child_id, result_text)
        _append_parent_pending_result(
            status=pending_status,
            result=result_text,
            error=subagent_error,
            output_file=output_file,
            write_pending=background,
        )
        try:
            session_manager.patch_subagent_metadata(
                child_id,
                {"subagent_ok": pending_status == "completed",
                 "subagent_error": subagent_error},
            )
        except OSError:
            logger.warning("could not record subagent outcome metadata: %s", child_id,
                           exc_info=True)
        if parent_emit and not background:
            await emit_parent({
                "type": "subagent_finish", "agent_id": child_id,
                "description": description,
                "ok": pending_status == "completed",
                "subagent_type": subagent_type,
                "result_preview": final_response[:500],
                **({"error": subagent_error} if subagent_error else {}),
            })
        return result_text

    async def _run_owned(*, background: bool, emit_start: bool) -> str:
        nonlocal run_outcome
        import execution_metrics
        set_turn_actor(child_id, **parent_actor, is_subagent=True)
        try:
            state["_run_start_perf"] = time.perf_counter()
            try:
                await _await_subagent_write(execution_metrics.start_run, child_id, subagent_run_id,
                                            "subagent", user_text)
            except Exception:
                logger.warning("subagent metrics startup failed: %s", child_id, exc_info=True)
            if parent_principal is not None and not parent_principal.admin:
                child_cfg = (
                    dict(parent_control_active[1])
                    if parent_control_active
                    else _sc_config.validate_config({})
                )
                with _sc_config.runtime_scope(child_id, child_cfg, None, parent_principal):
                    return await _run_core(background=background, emit_start=emit_start)
            return await _run_core(background=background, emit_start=emit_start)
        except BaseException as exc:
            run_outcome = "interrupted" if isinstance(exc, asyncio.CancelledError) else "failed"
            await subagent_registry.unregister(child_id, subagent_run_id)
            if isinstance(exc, asyncio.CancelledError):
                if not run_terminalized:
                    await _fail_before_execution("interrupted before completion")
                raise
            logger.exception("subagent run failed outside react_node: %s", child_id)
            return await _fail_before_execution(str(exc))
        finally:
            clear_turn_actor(child_id)
            try:
                await _finish_subagent_metrics(
                    state=state, session_id=child_id, run_id=subagent_run_id,
                    status="finished" if run_outcome == "completed" else run_outcome,
                )
            except Exception:
                logger.warning("subagent metrics finalization failed: %s", child_id, exc_info=True)
            finally:
                await subagent_registry.unregister(child_id, subagent_run_id)

    if run_in_background:
        if parent_emit:
            await emit_parent({
                "type": "subagent_start", "agent_id": child_id,
                "description": description, "subagent_type": subagent_type,
                "resumed": resumed, "background": True,
            })
        background_run = _run_owned(background=True, emit_start=False)
        try:
            started = await subagent_registry.start_background(
                child_id,
                subagent_run_id,
                background_run,
            )
        except Exception as e:
            await subagent_registry.unregister(child_id, subagent_run_id)
            return await _fail_before_execution(f"execution task could not be started: {e}")
        if not started:
            await subagent_registry.unregister(child_id, subagent_run_id)
            return await _fail_before_execution("execution reservation was lost before start")
        return _format_subagent_result(
            child_session_id=child_id,
            description=description,
            subagent_type=subagent_type,
            final_response="",
            resumed=resumed,
            status="running",
        )

    # A foreground subagent still needs its own Task.  Registering the current
    # task here aliases the child to the parent Agent run, so deleting the child
    # cancels the entire parent conversation.  Shield the dedicated child task
    # and translate child-only cancellation into a normal tool result; a real
    # cancellation of the parent still propagates after cleaning up the child.
    task = asyncio.create_task(_run_owned(background=False, emit_start=True))
    if not await subagent_registry.attach(child_id, subagent_run_id, task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await subagent_registry.unregister(child_id, subagent_run_id)
        return await _fail_before_execution("execution reservation was lost before start")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # shield is cancelled immediately when its caller is cancelled, while
        # child-originated cancellation reaches us only after the child Task is
        # done.  This distinction works on the bundled Python 3.10 as well as
        # newer runtimes that expose Task.cancelling().
        parent_was_cancelled = not task.done()
        if parent_was_cancelled:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            raise
        return _format_subagent_result(
            child_session_id=child_id,
            description=description,
            subagent_type=subagent_type,
            final_response="Subagent was interrupted or deleted before completion.",
            resumed=resumed,
            status="interrupted",
        )


async def _run_single_subagent(
    *,
    tool_args: Dict[str, Any],
    parent_session_id: str,
    parent_key_context: str = "",
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
    best_of_run_id: str = "",
    best_of_attempt: int = 0,
    best_of_total: int = 0,
    parent_run_id: str = "",
    parent_change_review_turn_id: str = "",
    parent_runtime_config: Optional[Dict[str, Any]] = None,
    parent_actor: Optional[dict] = None,
) -> str:
    if parent_actor is None:
        parent_actor = get_turn_actor(parent_session_id)
    action = str(tool_args.get("action") or "").strip().lower()
    if action:
        valid_actions = {
            "start",
            "resume",
            "status",
            "collect",
            "interrupt",
            "steer",
            "switch_model",
            "worktree",
        }
        if action not in valid_actions:
            return "Error: invalid task action."
        resume_for_action = str(tool_args.get("resume") or "").strip()
        if action == "start" and resume_for_action:
            return "Error: task action=start must not include resume; use action=resume."
        if action in {"resume", "interrupt", "steer", "switch_model", "worktree"} and not resume_for_action:
            return f"Error: task action={action} requires resume=<subagent id>."
        if action == "resume" and not str(tool_args.get("prompt") or "").strip():
            return (
                "Error: task action=resume requires a non-empty follow-up prompt. "
                "Use action=collect to read the existing result or action=status to inspect state."
            )
        if action == "steer" and not str(tool_args.get("prompt") or "").strip():
            return "Error: task action=steer requires a non-empty prompt."
        requested_profile_id = str(tool_args.get("model_profile_id") or "").strip()
        creates_new_session = action == "start" or (
            action == "resume" and resume_for_action.lower() == "self"
        )
        if not creates_new_session and requested_profile_id and action != "switch_model":
            return (
                f"Error: task action={action} cannot change the model of an existing subagent; "
                "use action=switch_model for an existing subagent."
            )
        if action == "switch_model":
            if not requested_profile_id:
                return "Error: task action=switch_model requires model_profile_id."
            child_id = session_manager.validate_subagent_resume(parent_session_id, resume_for_action)
            if not child_id:
                return "Error: invalid subagent for model switch."
            denied = _check_subagent_reuse_identity(parent_session_id, child_id)
            if denied:
                return denied
            result = await switch_subagent_model_profile(
                parent_session_id,
                child_id,
                requested_profile_id,
                instruction=str(tool_args.get("prompt") or ""),
                source_run_id=str(parent_run_id or ""),
                requested_by="parent_agent",
            )
            if not result.get("ok"):
                return f"Error: could not switch subagent model: {result.get('error')}"
            if result.get("deduplicated"):
                return (
                    f"Subagent {result.get('agent_id')} already uses model profile "
                    f"{requested_profile_id!r}."
                )
            phase = (
                "the active generation was interrupted at a safe checkpoint and the same task was queued to continue"
                if result.get("continuation_queued")
                else "the profile was updated and will apply at the next model call"
            )
            return (
                f"Switched subagent {result.get('agent_id')} from model profile "
                f"{result.get('previous_profile_id') or '(inherited)'} to {requested_profile_id}; "
                f"{phase}. The subagent ID, history, and worktree were preserved."
            )
        if action == "status":
            return _format_subagent_status_report(parent_session_id, resume_for_action)
        if action == "collect":
            return await _format_subagent_collect_result(parent_session_id, resume_for_action)
        if action == "worktree":
            wt_action = str(tool_args.get("worktree_action") or "status")
            child_id = session_manager.validate_subagent_resume(parent_session_id, resume_for_action)
            if not child_id:
                return "Error: invalid subagent for worktree operation."
            denied = _check_subagent_reuse_identity(parent_session_id, child_id)
            if denied:
                return denied
            if wt_action.strip().lower() not in {"status", "diff"} and parent_actor["level"] == "group":
                return "Error: 只读身份不能修改子代理工作树。"
            return await asyncio.to_thread(
                manage_subagent_worktree,
                parent_session_id,
                child_id,
                wt_action,
            )
        if action == "steer" and (resume_for_action.lower() == "self" or tool_args.get("interrupt")
                                  or tool_args.get("file_attachments")):
            return "Error: steer requires an existing child and a text follow-up."
        if action == "interrupt":
            child_id = session_manager.validate_subagent_resume(parent_session_id, resume_for_action)
            if not child_id:
                return f"Error: cannot interrupt subagent {resume_for_action!r}; it does not exist or belongs to another session."
            _int_err = _check_subagent_reuse_identity(parent_session_id, child_id)
            if _int_err:
                return _int_err
            if subagent_registry.is_running(child_id):
                if await subagent_registry.cancel(child_id):
                    return f"Subagent {child_id} interrupted."
                return f"Error: unable to confirm cancellation for subagent {child_id}."
            return f"Subagent {child_id} is not running."

    check_status = bool(tool_args.get("check_status"))
    collect_result = bool(tool_args.get("collect_result"))
    resume_raw = str(tool_args.get("resume") or "").strip()

    if check_status and collect_result:
        return "Error: check_status 与 collect_result 不能同时为 true。"
    if check_status:
        return _format_subagent_status_report(parent_session_id, resume_raw)
    if collect_result:
        return await _format_subagent_collect_result(parent_session_id, resume_raw)

    description = str(tool_args.get("description") or "").strip() or "subagent"
    prompt = str(tool_args.get("prompt") or "").strip()
    subagent_type = str(tool_args.get("subagent_type") or "generalPurpose").strip()
    readonly_strict = bool(tool_args.get("readonly"))
    isolation = str(tool_args.get("isolation") or "auto").strip().lower()
    if isolation not in {"auto", "worktree", "shared"}:
        return "Error: isolation must be auto, worktree, or shared."
    run_in_background = bool(tool_args.get("run_in_background"))
    policy_notes: list[str] = []
    if not best_of_run_id:
        policy_err, subagent_type, run_in_background, policy_notes = _enforce_subagent_turn_policy(
            parent_session_id,
            subagent_type=subagent_type,
            run_in_background=run_in_background,
            resume_raw=resume_raw,
        )
        if policy_err:
            return policy_err
    interrupt = bool(tool_args.get("interrupt"))
    model_profile_id = str(tool_args.get("model_profile_id") or "").strip()
    model_profile_was_explicit = bool(model_profile_id)
    removed_model_override = str(tool_args.get("model") or "").strip()
    model_override = ""
    executor_llm_type_override = ""
    file_attachments = tool_args.get("file_attachments")
    if not isinstance(file_attachments, list):
        file_attachments = []

    if removed_model_override:
        return (
            "Error: task.model has been removed; register/select the model and pass "
            "model_profile_id instead."
        )
    if resume_raw and resume_raw.lower() != "self" and model_profile_id:
        return (
            "Error: an existing subagent keeps its original model; "
            "model_profile_id is only valid when creating a new subagent."
        )

    profile_choices = list_executor_model_profile_choices()
    valid_profile_ids = {
        str(row.get("id") or "").strip() for row in profile_choices
        if str(row.get("id") or "").strip()
    }
    if model_profile_id and model_profile_id not in valid_profile_ids:
        return (
            f"Error: unknown model_profile_id={model_profile_id!r}; "
            f"available IDs: {', '.join(sorted(valid_profile_ids)) or '(none)'}."
        )

    if not model_profile_id and (
        not resume_raw or resume_raw.lower() == "self"
    ):
        inherited = inherited_executor_selection(parent_session_id)
        model_profile_id = str(inherited.get("model_profile_id") or "").strip()
        model_override = str(inherited.get("executor_model") or "").strip()
        executor_llm_type_override = str(inherited.get("executor_llm_type") or "").strip()
        if model_profile_id not in valid_profile_ids:
            model_profile_id = str((profile_choices[0] if profile_choices else {}).get("id") or "").strip()

    if not prompt and not resume_raw:
        return (
            "Error: task 需要提供非空 prompt，或对已有 subagent 使用 resume，"
            "或使用 action=status / action=collect 查询状态与结果。"
        )

    if subagent_type not in SUBAGENT_TYPES:
        return (
            f"Error: 无效的 subagent_type={subagent_type!r}；"
            f"可选：{', '.join(sorted(SUBAGENT_TYPES))}。"
        )

    parent_depth = session_manager.get_session_subagent_depth(parent_session_id)
    if parent_depth + 1 > SUBAGENT_MAX_DEPTH and resume_raw.lower() != "self":
        return (
            f"Error: 已达 subagent 最大嵌套深度 {SUBAGENT_MAX_DEPTH}，"
            "请自行完成或拆分任务。"
        )

    resumed = False
    child_id: Optional[str] = None

    if resume_raw.lower() == "self":
        if not prompt:
            return "Error: resume=self 需要提供 prompt 作为 fork 后的新任务。"
        child_id = session_manager.fork_subagent_from_parent(
            parent_session_id,
            description,
            subagent_type,
            parent_depth + 1,
            model_profile_id=model_profile_id,
            executor_model=model_override,
            executor_llm_type=executor_llm_type_override,
            readonly_strict=readonly_strict,
            parent_runtime_config=parent_runtime_config,
            inherit_parent_model_runtime=not model_profile_was_explicit,
            parent_actor=parent_actor,
        )
    elif resume_raw:
        child_id = session_manager.validate_subagent_resume(parent_session_id, resume_raw)
        if not child_id:
            return f"Error: 无法 resume subagent {resume_raw!r}（不存在或不属于当前会话）。"
        _resume_err = _check_subagent_reuse_identity(parent_session_id, child_id)
        if _resume_err:
            return _resume_err
        resumed = True
        original_meta = session_manager._load_metadata(child_id) or {}
        description = str(tool_args.get("description") or "").strip() or str(
            original_meta.get("subagent_description") or original_meta.get("name") or description
        )
        subagent_type = str(original_meta.get("subagent_type") or subagent_type)
        readonly_strict = bool(original_meta.get("readonly_strict", readonly_strict))
        if _running_checker(child_id) and (interrupt or action not in {"resume", "steer"} or file_attachments):
            if interrupt and subagent_registry.is_running(child_id):
                if not await subagent_registry.cancel(child_id):
                    return _busy_subagent_result(child_id)
            else:
                return _busy_subagent_result(child_id)
    else:
        child_id = session_manager.create_subagent_session(
            parent_session_id,
            description,
            subagent_type,
            parent_depth + 1,
            model_profile_id=model_profile_id,
            executor_model=model_override,
            executor_llm_type=executor_llm_type_override,
            readonly_strict=readonly_strict,
            best_of_run_id=best_of_run_id,
            best_of_attempt=best_of_attempt,
            parent_actor=parent_actor,
        )

    assert child_id
    startup_run_id = ""
    if not resumed:
        startup_run_id = uuid.uuid4().hex
        if not await subagent_registry.reserve(
            child_id, startup_run_id, parent_session_id=parent_session_id,
        ):
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                "execution slot could not be reserved", emit,
            )

    if not resumed:
        created_event = {
            "type": "subagent_created", "agent_id": child_id,
            "description": description, "subagent_type": subagent_type,
            "status": "pending", "ephemeral": True,
        }
        try:
            if emit and not best_of_run_id:
                delivered = emit(created_event)
                if hasattr(delivered, "__await__"):
                    await delivered
            else:
                from session_event_bus import publish_session_event
                await publish_session_event(parent_session_id, created_event)
        except Exception:
            logger.warning("could not announce created subagent %s", child_id, exc_info=True)
            try:
                from session_event_bus import publish_session_event
                await publish_session_event(parent_session_id, created_event)
            except Exception:
                logger.warning("could not publish fallback creation event %s", child_id,
                               exc_info=True)
        except asyncio.CancelledError:
            await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                "startup was cancelled", emit, run_id=startup_run_id,
            )
            raise
        try:
            _save_initial_subagent_key_context(child_id, parent_key_context)
        except Exception as exc:
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                f"initial context could not be saved: {exc}", emit,
                run_id=startup_run_id,
            )

    # Write-capable ordinary tasks use a managed worktree when possible.
    worktree_note = ""
    if (
        not resumed
        and not best_of_run_id
        and subagent_type == "generalPurpose"
        and not readonly_strict
        and isolation in {"auto", "worktree"}
        and hasattr(session_manager, "patch_subagent_metadata")
    ):
        try:
            managed = await asyncio.to_thread(_create_managed_worktree, child_id, _task_workspace(parent_session_id))
        except asyncio.CancelledError:
            await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                "worktree preparation was cancelled", emit, run_id=startup_run_id,
            )
            raise
        except Exception as exc:
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                f"worktree preparation failed: {exc}", emit,
                run_id=startup_run_id,
            )
        if managed is not None:
            wt_root, wt_work_dir, branch, base_commit = managed
            try:
                _persist_managed_worktree(
                    child_id, wt_root, wt_work_dir, branch, base_commit,
                )
            except Exception as exc:
                return await _fail_unstarted_subagent(
                    child_id, parent_session_id, description, subagent_type,
                    f"worktree metadata could not be saved: {exc}", emit,
                    run_id=startup_run_id,
                )
            worktree_note = (
                f"\n\nManaged Git worktree: `{wt_root}`; active tool workspace: "
                f"`{wt_work_dir}`; branch: `{branch}`. All relative built-in "
                "filesystem and shell operations are rooted at this isolated workspace. "
                "Do not modify the main checkout directly."
            )
        elif isolation == "worktree":
            try:
                session_manager.patch_subagent_metadata(
                    child_id,
                    {
                        "git_worktree_state": "unavailable",
                        "git_worktree_error": (
                            "Git worktree requires a valid Git checkout rooted at or above WORK_DIR."
                        ),
                    },
                )
            except Exception:
                logger.warning("could not record unavailable worktree for %s", child_id,
                               exc_info=True)
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                "requested worktree isolation is unavailable", emit,
                run_id=startup_run_id,
            )
        else:
            if hasattr(session_manager, "patch_subagent_metadata"):
                try:
                    session_manager.patch_subagent_metadata(
                        child_id, {"git_worktree_state": "shared_fallback"},
                    )
                except OSError:
                    logger.warning("could not record shared worktree fallback for %s",
                                   child_id, exc_info=True)
    if best_of_run_id and best_of_attempt > 0:
        run_dir = (
            session_manager._get_session_path(parent_session_id)
            / "subagents"
            / "_best_of"
            / best_of_run_id
        )
        try:
            wt_info = _git_worktree_add(run_dir, best_of_attempt, _task_workspace(parent_session_id))
        except Exception as exc:
            return await _fail_unstarted_subagent(
                child_id, parent_session_id, description, subagent_type,
                f"best-of worktree preparation failed: {exc}", emit,
                run_id=startup_run_id,
            )
        if wt_info is not None:
            wt_path, branch = wt_info
            try:
                _persist_worktree_meta(child_id, wt_path, branch)
                _register_best_of_worktree(
                    parent_session_id, best_of_run_id, best_of_attempt, wt_path, branch
                )
            except Exception as exc:
                return await _fail_unstarted_subagent(
                    child_id, parent_session_id, description, subagent_type,
                    f"best-of worktree metadata failed: {exc}", emit,
                    run_id=startup_run_id,
                )
            worktree_note = f"\n\nGit worktree（本尝试）: `{wt_path}` — 优先在此目录内修改/验证。"

    execution_started = False
    try:
        from attachments import get_attachment_store
        attachment_store = get_attachment_store()
        image_refs, attachment_paths, image_paths = [], [], []
        for raw in file_attachments:
            if isinstance(raw, dict):
                ref = raw.get("attachment") or raw
                image_refs.append(ref)
                attachment_paths.append(attachment_store.image_host_path(ref))
                continue
            path = _resolve_attachment_path(str(raw), _task_workspace(parent_session_id))
            if path is not None and path.suffix.lower() in _IMAGE_SUFFIXES:
                image_paths.append(str(path))
                attachment_paths.append(str(path))
            else:
                attachment_paths.append(str(raw))
        user_text = build_subagent_user_message(
            prompt=(prompt or "请继续并完成先前任务。") + worktree_note,
            description=description,
            subagent_type=subagent_type,
            is_resume=resumed,
            readonly=readonly_strict,
            file_attachments=attachment_paths,
            best_of_attempt=best_of_attempt,
            best_of_total=best_of_total,
            attachment_work_dir=_task_workspace(parent_session_id),
        )
        execution_started = True
        result_out = await _execute_subagent_run(
            child_id=child_id,
            parent_session_id=parent_session_id,
            parent_actor=parent_actor,
            user_text=user_text,
            description=description,
            subagent_type=subagent_type,
            resumed=resumed,
            parent_emit=emit,
            run_in_background=run_in_background,
            parent_run_id=parent_run_id,
            parent_change_review_turn_id=parent_change_review_turn_id,
            pre_reserved_run_id=startup_run_id,
            **({"followup": {**tool_args, "action": action}}
               if resumed and action in {"resume", "steer"} and not interrupt and not file_attachments else {}),
            **({"image_attachments": image_refs} if image_refs else {}),
            **({"image_paths": image_paths} if image_paths else {}),
        )
        if policy_notes:
            note_block = "\n".join(f"[{note}]" for note in policy_notes)
            return f"{result_out}\n{note_block}" if result_out else note_block
        return result_out
    except asyncio.CancelledError:
        if execution_started:
            raise
        await _fail_unstarted_subagent(
            child_id, parent_session_id, description, subagent_type,
            "startup was cancelled", emit, run_id=startup_run_id,
        )
        raise
    except Exception as exc:
        logger.exception("subagent preparation failed: %s", child_id)
        return await _fail_unstarted_subagent(
            child_id, parent_session_id, description, subagent_type,
            str(exc), emit, run_id=startup_run_id,
        )


async def _run_best_of_n(
    *,
    tool_args: Dict[str, Any],
    parent_session_id: str,
    parent_key_context: str = "",
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
    parent_run_id: str = "",
    parent_change_review_turn_id: str = "",
    parent_runtime_config: Optional[Dict[str, Any]] = None,
) -> str:
    n = int(tool_args.get("n") or SUBAGENT_BEST_OF_N)
    n = max(2, min(8, n))
    run_id = uuid.uuid4().hex[:10]
    base_prompt = str(tool_args.get("prompt") or "").strip()
    if not base_prompt:
        return "Error: best-of-n-runner 需要非空 prompt。"

    run_in_background = bool(tool_args.get("run_in_background"))
    description = str(tool_args.get("description") or "best-of-n").strip()
    # Attempts can start after the parent turn has cleared its live identity.
    parent_actor = subagent_actor_snapshot(get_turn_actor(parent_session_id))
    if not parent_actor:
        return "Error: missing best-of-n creator identity."

    async def one_attempt(i: int) -> str:
        args = copy.deepcopy(tool_args)
        args["subagent_type"] = "generalPurpose"
        args["run_in_background"] = False
        args["description"] = f"{description} #{i + 1}"
        args["prompt"] = (
            f"{base_prompt}\n\n"
            f"[Best-of-{n} attempt {i + 1}/{n}: use a **distinct** strategy from other attempts.]"
        )
        return await _run_single_subagent(
            tool_args=args,
            parent_session_id=parent_session_id,
            parent_key_context=parent_key_context,
            emit=None,
            best_of_run_id=run_id,
            best_of_attempt=i + 1,
            best_of_total=n,
            parent_actor=parent_actor,
            parent_run_id=parent_run_id,
            parent_change_review_turn_id=parent_change_review_turn_id,
            parent_runtime_config=parent_runtime_config,
        )

    if run_in_background:
        session_manager.upsert_subagent_task(
            parent_session_id,
            run_id,
            {
                "agent_id": run_id,
                "parent_session_id": parent_session_id,
                "description": description,
                "subagent_type": "best-of-n-runner",
                "status": "running",
                "background": True,
                "started_at": datetime.now(timezone.utc).isoformat(),
            },
        )

        async def _bg_best_of() -> None:
            try:
                results = await asyncio.gather(
                    *[one_attempt(i) for i in range(n)],
                    return_exceptions=True,
                )
                any_failed = any(
                    isinstance(item, BaseException) or str(item).startswith("Error:")
                    for item in results
                )
                aggregate_status = "failed" if any_failed else "completed"
                combined = _format_best_of_results(run_id, description, results)
                output_file = session_manager.write_subagent_task_output(
                    parent_session_id,
                    run_id,
                    combined,
                )
                session_manager.upsert_subagent_task(
                    parent_session_id,
                    run_id,
                    {
                        "status": aggregate_status,
                        "result_preview": combined[:500],
                        "output_file": output_file,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                        "parent_run_id": str(parent_run_id or "").strip(),
                    },
                )
                session_manager.append_pending_subagent_result(
                    parent_session_id,
                    {
                        "agent_id": run_id,
                        "actor": parent_actor,
                        "parent_run_id": str(parent_run_id or "").strip(),
                        "description": description,
                        "subagent_type": "best-of-n-runner",
                        "status": aggregate_status,
                        "result": combined,
                        "output_file": output_file,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            except Exception as e:
                err = f"Error: best-of-n-runner 执行异常：{e}"
                output_file = session_manager.write_subagent_task_output(
                    parent_session_id,
                    run_id,
                    err,
                )
                session_manager.upsert_subagent_task(
                    parent_session_id,
                    run_id,
                    {
                        "status": "failed",
                        "error": str(e),
                        "result_preview": err[:500],
                        "output_file": output_file,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                session_manager.append_pending_subagent_result(
                    parent_session_id,
                    {
                        "agent_id": run_id,
                        "actor": parent_actor,
                        "parent_run_id": str(parent_run_id or "").strip(),
                        "description": description,
                        "subagent_type": "best-of-n-runner",
                        "status": "failed",
                        "result": err,
                        "error": str(e),
                        "output_file": output_file,
                        "finished_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            finally:
                cleanup_best_of_run_worktrees(parent_session_id, run_id)

        registry_run_id = uuid.uuid4().hex
        if not await subagent_registry.reserve(
            run_id,
            registry_run_id,
            parent_session_id=parent_session_id,
        ):
            return f"Error: best-of-n run {run_id} is already running."
        background_run = _bg_best_of()
        if not await subagent_registry.start_background(
            run_id,
            registry_run_id,
            background_run,
        ):
            await subagent_registry.unregister(run_id, registry_run_id)
            return f"Error: best-of-n run {run_id} lost its execution reservation."
        return (
            f"Best-of-{n} subagents started in background (run_id: {run_id}, description: {description}). "
            f"Results will appear in pending notifications when all attempts finish."
        )

    if emit:
        r = emit(
            {
                "type": "subagent_start",
                "description": description,
                "subagent_type": "best-of-n-runner",
                "best_of_n": n,
                "run_id": run_id,
            }
        )
        if hasattr(r, "__await__"):
            await r

    try:
        results = await asyncio.gather(
            *[one_attempt(i) for i in range(n)],
            return_exceptions=True,
        )
        return _format_best_of_results(run_id, description, results)
    finally:
        cleanup_best_of_run_worktrees(parent_session_id, run_id)


def _format_best_of_results(run_id: str, description: str, results: List[Any]) -> str:
    any_failed = any(
        isinstance(item, BaseException) or str(item).startswith("Error:")
        for item in results
    )
    lines = [
        f"Best-of-N {'finished with errors' if any_failed else 'complete'} "
        f"(run_id: {run_id}, description: {description})",
        "",
    ]
    for i, res in enumerate(results):
        lines.append(f"### Attempt {i + 1}")
        if isinstance(res, BaseException):
            lines.append(f"Error: {res}")
        else:
            lines.append(str(res))
        lines.append("")
    lines.append("---")
    lines.append("请综合以上尝试，选出最佳方案或合并结论。")
    return "\n".join(lines)


def _parent_subagent_policy_context(parent_session_id: str) -> tuple[str, int, bool]:
    """返回 (parent_level, tools_axis, is_im_main_session)。"""
    from session_permissions import axes_for, is_im_delegate_channel

    actor = get_turn_actor(parent_session_id)
    level = str(actor.get("level") or "owner")
    tools_axis = axes_for(level).tools
    channel = str(actor.get("channel") or "").strip().lower()
    is_sub = bool(actor.get("is_subagent"))
    if not is_sub and parent_session_id:
        try:
            meta = session_manager._load_metadata(parent_session_id) or {}
            is_sub = bool(meta.get("is_subagent"))
        except Exception:
            is_sub = False
    is_im_main = is_im_delegate_channel(channel) and not is_sub
    return level, tools_axis, is_im_main


def _subagent_access_error(actor: dict, child_id: str, meta: dict) -> str:
    """Check both the persistent creator and a live run before reading or steering it."""
    from session_permissions import axes_for
    level = actor["level"]
    tools_axis = axes_for(level).tools
    if tools_axis <= 1:
        return f"Error: 当前身份（{level}）无权续接或干预子代理。"
    if tools_axis == 2:
        existing_type = str(meta.get("subagent_type") or "generalPurpose").strip()
        existing_ro = bool(meta.get("readonly_strict"))
        if existing_type != "explore" and not existing_ro:
            return (
                f"Error: 当前轮次为只读身份（{level}），不能续接或干预可写子代理（{existing_type}）；"
                "请直接发起新的只读子任务（系统将自动以 explore 模式执行）。"
            )
    creator = meta.get("subagent_actor")
    if "subagent_run_actor" in meta and not same_subagent_actor(actor, meta["subagent_run_actor"]):
        return "Error: 当前身份与子代理最近执行者不一致或无法验证执行者。"
    live = get_turn_actor(child_id, default="")
    if live.get("level") and not same_subagent_actor(actor, live):
        return "Error: 当前身份与运行中的子代理身份不一致。"
    if not same_subagent_actor(actor, creator):
        # Only the local owner may handle children created before identity binding.
        if "subagent_actor" in meta or level != "owner":
            return "Error: 当前身份与子代理创建者不一致或无法验证创建者。"
    return ""


def _check_subagent_reuse_identity(parent_session_id: str, child_id: str) -> str:
    return _subagent_access_error(
        get_turn_actor(parent_session_id), child_id, session_manager._load_metadata(child_id) or {}
    )


def _enforce_subagent_turn_policy(
    parent_session_id: str,
    *,
    subagent_type: str,
    run_in_background: bool,
    resume_raw: str = "",
) -> tuple[str, str, bool, list[str]]:
    """按当轮触发人身份与 IM 主会话策略规范化子代理模式与前后台参数。"""
    level, tools_axis, is_im_main = _parent_subagent_policy_context(parent_session_id)
    notes: list[str] = []
    eff_type = subagent_type
    eff_bg = bool(run_in_background)

    if tools_axis <= 1:
        return f"Error: 当前身份（{level}）无权创建或调用子代理。", eff_type, eff_bg, notes

    is_creating = not resume_raw or resume_raw.lower() == "self"
    if tools_axis == 2:
        if is_creating and eff_type != "explore":
            eff_type = "explore"
            notes.append(f"已按当前只读身份（{level}）自动降级为 explore 只读子代理")
    elif is_im_main and is_creating and eff_type != "generalPurpose":
        eff_type = "generalPurpose"
        notes.append("IM 主会话可写任务已自动规范为 generalPurpose 子代理")

    if is_im_main and not eff_bg:
        eff_bg = True
        notes.append("IM 主会话子代理已自动切换为后台模式 run_in_background=true")

    return "", eff_type, eff_bg, notes


async def run_subagent_task(
    *,
    tool_args: Dict[str, Any],
    parent_session_id: str,
    parent_key_context: str = "",
    emit: Optional[Callable[[Dict[str, Any]], Any]] = None,
    parent_run_id: str = "",
    parent_change_review_turn_id: str = "",
    parent_runtime_config: Optional[Dict[str, Any]] = None,
) -> str:
    """task 工具入口。"""
    if not subagent_actor_snapshot(get_turn_actor(parent_session_id)):
        return "Error: 当前轮次身份不完整，无法验证子代理权限。"
    stype = str(tool_args.get("subagent_type") or "generalPurpose").strip()
    if (stype == "best-of-n-runner"
            and str(tool_args.get("action") or "start").strip().lower() == "start"
            and not any(tool_args.get(k) for k in ("resume", "check_status", "collect_result"))):
        _level, tools_axis, is_im_main = _parent_subagent_policy_context(parent_session_id)
        if tools_axis <= 2 or is_im_main:
            # 只读身份（降级 explore）与 IM 主会话（统一 generalPurpose + 后台）走单子代理规范链路。
            return await _run_single_subagent(
                tool_args=tool_args,
                parent_session_id=parent_session_id,
                parent_key_context=parent_key_context,
                emit=emit,
                parent_run_id=parent_run_id,
                parent_change_review_turn_id=parent_change_review_turn_id,
                parent_runtime_config=parent_runtime_config,
            )
        return await _run_best_of_n(
            tool_args=tool_args,
            parent_session_id=parent_session_id,
            parent_key_context=parent_key_context,
            emit=emit,
            parent_run_id=parent_run_id,
            parent_change_review_turn_id=parent_change_review_turn_id,
            parent_runtime_config=parent_runtime_config,
        )
    return await _run_single_subagent(
        tool_args=tool_args,
        parent_session_id=parent_session_id,
        parent_key_context=parent_key_context,
        emit=emit,
        parent_run_id=parent_run_id,
        parent_change_review_turn_id=parent_change_review_turn_id,
        parent_runtime_config=parent_runtime_config,
    )
