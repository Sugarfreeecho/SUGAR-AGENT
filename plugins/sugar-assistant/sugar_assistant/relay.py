"""宿主事件 → Core 的转接层（合体 v2 行为契约）。

核心能力：
  * 14.5 无硬时长上限 + 900 秒无输出看门狗（每有新进展自动续命）；
  * 7.2 开局消息回执（仅首步无正文直接调工具时补发 ≤20 字短回执）；
  * 2.5 / 3.5 出站分层预算：私聊中间说明 ≤2 条；群聊中间说明 ≤1 条、结论 ≤500 字摘要；
  * 2.6 空回复兜底、中间与最终去重；
  * 8.3 群聊严禁发审批卡（仅私聊投递或留一句提示，60s 静默取消）、180s 私聊审批超时自动拒。
"""
from __future__ import annotations

import asyncio
import logging
import random
import time

from .prompts import Option, Question, build_prompt
from .runtime import TransportRuntime

LOG = logging.getLogger("sugar_assistant.relay")

TERMINAL = {"final", "error", "run_failed", "run_interrupted", "run_finished"}
DEFAULT_WATCHDOG_SEC = 900.0
MAX_PRIVATE_PROGRESS = 0  # 默认 0 = 私聊不限制中途回复条数
MAX_GROUP_PROGRESS = 2    # 默认群聊中途回复 ≤2 条
GROUP_FINAL_SUMMARY_LIMIT = 500

_OPENING_TEMPLATES = (
    "{who}收到，正在处理。",
    "{who}收到，这就去查。",
    "{who}收到，马上看下。",
)


class EventRelay:
    def __init__(
        self,
        runtime: TransportRuntime,
        *,
        timeout: float | None = None,
        watchdog_seconds: float | None = None,
        poll_slice: float = 5.0,
        question_source=None,
        group_summary_limit: int = GROUP_FINAL_SUMMARY_LIMIT,
    ) -> None:
        self.runtime = runtime
        # 14.5 默认 900s 无输出看门狗；兼容旧参数 timeout
        self.watchdog_seconds = float(
            watchdog_seconds if watchdog_seconds is not None
            else (timeout if timeout is not None else DEFAULT_WATCHDOG_SEC)
        )
        self.timeout = self.watchdog_seconds
        self.poll_slice = max(0.01, float(poll_slice))
        self._question_source = question_source or _default_question_source
        self.group_summary_limit = int(group_summary_limit)
        self.delivered = 0
        self._pending_progress = ""
        self._turn_state: dict[str, dict] = {}
        self._expanded_cache: dict[str, str] = {}

    def _state(self, session_id: str) -> dict:
        return self._turn_state.setdefault(session_id, {
            "has_spoken": False,
            "opening_ack_sent": False,
            "progress_count": 0,
            "last_progress": "",
            "pending_llm": None,  # (text, run_id, source) 暂存顶层 llm_response，待确认后续仍有工具/步骤再发出
        })

    def _flush_pending_llm(self, session_id: str, *, in_group: bool) -> None:
        state = self._state(session_id)
        pending = state.get("pending_llm")
        if not pending:
            return
        state["pending_llm"] = None
        text, run_id, source = pending
        self._emit_progress(session_id, text, run_id=run_id, source=source, in_group=in_group)

    def _reset_turn(self, session_id: str) -> None:
        self._turn_state.pop(session_id, None)
        self._pending_progress = ""

    def _is_group(self, session_id: str) -> bool:
        key = self.runtime.sessions.current_conversation(session_id)
        return bool(key and self.runtime.sessions.kind_of(key) == "group")

    async def consume(self, session_id: str, *, replay_recent: bool = False) -> str:
        """消费一条会话的事件流，基于无输出看门狗（无硬时长上限）。"""
        subscribe = getattr(self.runtime.host, "subscribe", None)
        if subscribe is None:
            raise RuntimeError("宿主桥没有 subscribe（无法接收事件）")
        stream = subscribe(session_id, replay_recent=replay_recent)
        seen_approvals: set[str] = set()
        loop = asyncio.get_running_loop()
        started = loop.time()
        last_activity = started
        first_seen = False
        poll_slice = min(self.poll_slice, max(0.01, self.watchdog_seconds))
        next_task: asyncio.Task | None = None
        try:
            while True:
                # 周期检查审批/提问超时（60s 群聊静默取消 / 180s 私聊自动拒）
                self.runtime.expire_prompts()
                idle = loop.time() - last_activity
                remaining = self.watchdog_seconds - idle
                if remaining <= 0:
                    # 14.5 看门狗触发：真正卡死才中止，并记录 timeout 断点供用户回「继续」续跑
                    if getattr(self.runtime, "checkpoints", None) is not None:
                        self.runtime.checkpoints.mark_interrupted(session_id, reason="timeout")
                    if self.watchdog_seconds >= 30:
                        try:
                            self.runtime.host.interrupt(session_id)
                        except Exception:
                            pass
                        self.runtime.on_host_event(
                            session_id,
                            "长时间无新输出，已自动停下；如需继续请回复「继续」。",
                            kind="error",
                            event_id=f"watchdog:{session_id}:{int(time.time())}",
                        )
                    self._reset_turn(session_id)
                    return "timeout"
                # 切勿用 asyncio.wait_for 直接包 stream.__anext__()：超时取消会把
                # CancelledError 抛进异步生成器（subscribe_session_events），触发其 finally
                # 把订阅从事件总线摘除，下一拍立即 StopAsyncIteration 静默丢回复。
                if next_task is None:
                    next_task = asyncio.ensure_future(stream.__anext__())
                done, _ = await asyncio.wait({next_task}, timeout=min(poll_slice, remaining))
                if not done:
                    continue
                task = next_task
                next_task = None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    self._reset_turn(session_id)
                    return "finished"
                if not isinstance(event, dict):
                    continue
                # 收到任何有效事件即刷新无输出看门狗
                last_activity = loop.time()
                if not first_seen:
                    first_seen = True
                    LOG.info("relay 首个事件 %.2fs session=%s", last_activity - started, session_id[:8])
                ended = self.handle_event(session_id, event, seen_approvals)
                if ended:
                    self._reset_turn(session_id)
                    return ended
        finally:
            if next_task is not None:
                if not next_task.done():
                    next_task.cancel()
                    try:
                        await next_task
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                    except Exception:
                        pass
                elif not next_task.cancelled():
                    try:
                        next_task.exception()
                    except Exception:
                        pass
            closer = getattr(stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:
                    pass

    def handle_event(self, session_id: str, event: dict, seen_approvals: set[str] | None = None) -> str:
        """同步处理单个事件；返回非空字符串表示这一轮结束。"""
        kind = str(event.get("type") or "")
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        source = str(event.get("source") or payload.get("source") or "")
        # 10.5.4 桌面端/WebUI 发起的轮次不推送到 IM
        if source in {"desktop", "webui"}:
            return "ignored" if kind in TERMINAL else ""

        state = self._state(session_id)
        in_group = self._is_group(session_id)

        # 7.2 开局消息回执：仅当「模型首步直接调工具、此前零正文」时补一句 ≤20 字短回执；
        # 若此前模型已产出顶层 llm_response，则此处确认它属于「中途回复」并立即发出（不再补冗余开局回执）
        if kind in {"tool_start", "tool_call", "tool_call_started", "tool_pending"}:
            self._flush_pending_llm(session_id, in_group=in_group)
            if not state["has_spoken"] and not state["opening_ack_sent"]:
                state["opening_ack_sent"] = True
                sender_name = self.runtime._last_sender_name.get(session_id, "")
                who = f"{sender_name}，" if sender_name else ""
                ack_text = random.choice(_OPENING_TEMPLATES).format(who=who)[:20]
                self.runtime.on_host_event(
                    session_id, ack_text, kind="ack",
                    event_id=f"open-ack:{event.get('run_id') or session_id}",
                )
                self.delivered += 1
            return ""

        if kind in {"final", "assistant_final_committed"}:
            text = str(event.get("content") or payload.get("content") or "")
            meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            if kind == "assistant_final_committed" and not meta.get("is_final", True):
                state["pending_llm"] = None
                self._emit_progress(session_id, text.strip(), run_id=str(event.get("run_id") or ""),
                                    source=source, in_group=in_group)
                return ""
            stripped = text.strip()
            # 若此前暂存的顶层 llm_response 与最终回复不同，先补发它作为过程回复；若一致则直接走完整 final 通道（保留群摘要与附件抽取）
            pending = state.get("pending_llm")
            state["pending_llm"] = None
            if pending and pending[0] and pending[0] != stripped:
                self._emit_progress(session_id, pending[0], run_id=pending[1], source=pending[2], in_group=in_group)
            # 2.6 中间说明已说过一模一样的内容，不重复发第二遍
            if stripped and stripped == (state["last_progress"] or self._pending_progress):
                self._reset_turn(session_id)
                return "final"
            # 2.6 空正文兜底：不发空气泡
            if not stripped:
                if not state["has_spoken"]:
                    text = "这轮没有产出结果（模型返回为空）。"
                else:
                    self._reset_turn(session_id)
                    return "final"
            # 3.5 群聊结论精简（超 500 字给结论摘要并提示可展开）
            if in_group and self.group_summary_limit > 0 and len(text) > self.group_summary_limit:
                self._expanded_cache[session_id] = text
                if hasattr(self.runtime, "_expanded_replies"):
                    self.runtime._expanded_replies[session_id] = text
                cut = text[:self.group_summary_limit].rstrip()
                text = f"{cut}…\n\n（群内已精简展示，共 {len(self._expanded_cache[session_id])} 字，如需展开请直接说「展开」）"
            self.runtime.on_host_event(session_id, text, kind="final",
                                       event_id=str(event.get("run_id") or ""), source=source)
            self._reset_turn(session_id)
            self.delivered += 1
            return "final"

        # 宿主实时事件总线发的顶层 llm_response：先暂存，待紧随工具调用/交互/下一轮文本时确认为过程回复立即发出；
        # 若紧随 final 则直接交给 final 路径（不破坏群聊 500 字精简和附件自动抽取）
        if kind == "llm_response":
            text = str(event.get("content") or payload.get("content") or "").strip()
            if text:
                if state.get("pending_llm") and state["pending_llm"][0] != text:
                    self._flush_pending_llm(session_id, in_group=in_group)
                state["pending_llm"] = (text, str(event.get("run_id") or ""), source)
            return ""

        if kind == "run_finished":
            self._reset_turn(session_id)
            return "finished"
        if kind in {"error", "run_failed"}:
            text = str(event.get("content") or event.get("error") or "运行失败")
            self.runtime.on_host_event(session_id, text, kind="error",
                                       event_id=str(event.get("run_id") or ""), source=source)
            self._reset_turn(session_id)
            self.delivered += 1
            return "error"
        if kind == "run_interrupted":
            self.runtime.on_host_event(session_id, "已中止。", kind="error", source=source)
            self._reset_turn(session_id)
            self.delivered += 1
            return "interrupted"
        if kind == "tool_approval_required":
            self._flush_pending_llm(session_id, in_group=in_group)
            self._register_approval(session_id, event, seen_approvals)
            return ""
        if kind in {"question_requested", "interaction_requested"}:
            self._flush_pending_llm(session_id, in_group=in_group)
            self._register_question(session_id, payload)
            return ""
        return ""

    # ------------------------------------------------------------------ 内部
    def _emit_progress(self, session_id: str, text: str, *, run_id: str, source: str, in_group: bool) -> None:
        """实时通道中途回复推送：受 runtime.push_intermediate 与私聊/群聊条数上限控制（0=不限，默认私聊不限、群聊 ≤2）。"""
        if not bool(getattr(self.runtime, "push_intermediate", True)):
            return
        state = self._state(session_id)
        if not text or text == (state["last_progress"] or self._pending_progress):
            return
        max_progress = (
            int(getattr(self.runtime, "max_group_progress", MAX_GROUP_PROGRESS))
            if in_group
            else int(getattr(self.runtime, "max_private_progress", MAX_PRIVATE_PROGRESS))
        )
        if max_progress > 0 and state["progress_count"] >= max_progress:
            return
        self.runtime.on_host_event(
            session_id,
            text,
            kind="progress",
            event_id=f"prog:{run_id}:{state['progress_count']}",
            source=source,
        )
        state["has_spoken"] = True
        state["progress_count"] += 1
        state["last_progress"] = text
        self._pending_progress = text
        self.delivered += 1
    def _register_approval(self, session_id: str, event: dict, seen: set[str] | None) -> None:
        approval_id = str(event.get("approval_id") or "")
        if not approval_id or (seen is not None and approval_id in seen):
            return
        if seen is not None:
            seen.add(approval_id)
        title = str(event.get("title") or event.get("tool") or "工具调用")
        detail = str(event.get("message") or "")
        tool_key = str(event.get("tool") or title)

        # 8.3.5 同操作本轮已被拒，直接自动拒绝，不再重复弹窗
        if self.runtime.is_rejected_approval(session_id, tool_key):
            submit = getattr(self.runtime.host, "resolve_prompt", None)
            if callable(submit):
                try:
                    dummy = build_prompt(kind="approval", session_id=session_id, prompt_id=approval_id)
                    submit(dummy, {"decision": "deny"})
                except Exception:
                    pass
            return

        in_group = self._is_group(session_id)
        # 8.3.2 发卡前先判审批白名单（私聊若发信人不在审批白名单内，直接拒并说明，不发无效卡）
        if not in_group and self.runtime.approval_principals:
            conv_key = self.runtime.sessions.current_conversation(session_id)
            binding = self.runtime.sessions.get(conv_key) if conv_key else None
            sender_key = binding.principal if binding else ""
            user_id = sender_key.split(":", 1)[1] if ":" in sender_key else sender_key
            if sender_key and not self.runtime.can_approve(sender_key, user_id=user_id):
                submit = getattr(self.runtime.host, "resolve_prompt", None)
                if callable(submit):
                    try:
                        dummy = build_prompt(kind="approval", session_id=session_id, prompt_id=approval_id)
                        submit(dummy, {"decision": "deny"})
                    except Exception:
                        pass
                self.runtime.on_host_event(
                    session_id,
                    f"操作「{title}」需要审批权限，当前账号不在审批白名单内，已自动拒绝。",
                    kind="status",
                    event_id=f"approval-denied:{approval_id}",
                )
                return
        prompt = build_prompt(
            kind="approval",
            session_id=session_id,
            prompt_id=approval_id,
            approval_options=[
                Option("allow_once", "同意（只这一次）"),
                Option("deny", "拒绝"),
                Option("allow_session", "始终允许（仅本会话同类操作）"),
            ],
            in_group=in_group,
            tool_key=tool_key,
        )
        prompt.questions = []
        self.runtime.prompts.add(prompt)

        body = prompt.render() + (f"\n\n{title}" + (f"：{detail}" if detail else ""))
        card = {
            "title": "需要你确认一个操作",
            "body": f"{title}" + (f"\n{detail}" if detail else ""),
            "options": [
                {"label": "同意", "value": "1"},
                {"label": "拒绝", "value": "2"},
                {"label": "始终允许（本会话）", "value": "3"},
            ],
        }

        # 8.3.3 / 8.3.6 群聊严禁把审批卡（含敏感命令/路径）发到群里
        if in_group:
            if self.runtime.owner_chat_id:
                self.runtime.on_host_event(
                    session_id, body, kind="prompt",
                    event_id=f"approval:{approval_id}", card=card, to_chat=self.runtime.owner_chat_id,
                )
            # 群里只留一句不含详情的短提示
            self.runtime.on_host_event(
                session_id, "有操作需要授权确认，请到私聊或桌面端界面处理。",
                kind="status", event_id=f"approval-group-hint:{approval_id}",
            )
            return

        self.runtime.on_host_event(session_id, body, kind="prompt",
                                   event_id=f"approval:{approval_id}", card=card)

    def _register_question(self, session_id: str, payload: dict | None = None) -> None:
        rows = [payload] if isinstance(payload, dict) and payload.get("questions") else []
        if not rows:
            try:
                rows = self._question_source(session_id)
            except Exception as exc:
                LOG.warning("读取待答提问失败：%s", exc)
                return
        seen = getattr(self.runtime, "_seen_questions", None)
        if seen is None:
            seen = set()
            self.runtime._seen_questions = seen
        in_group = self._is_group(session_id)
        for row in rows or []:
            interaction_id = str(row.get("interaction_id") or "")
            if not interaction_id or interaction_id in seen:
                continue
            questions = [
                Question(
                    question_id=str(item.get("question_id") or f"q{i + 1}"),
                    header=str(item.get("header") or ""),
                    text=str(item.get("question") or item.get("text") or ""),
                    options=[
                        Option(str(opt.get("option_id")), str(opt.get("label") or opt.get("text") or opt.get("option_id")))
                        for opt in (item.get("options") or [])
                    ],
                    multi_select=bool(item.get("multi_select")),
                )
                for i, item in enumerate(row.get("questions") or [])
            ]
            if not questions:
                continue
            op = self.runtime.ops.by_session(session_id)
            initiator = (
                getattr(self.runtime, "_last_sender_key", {}).get(session_id, "")
                or (op.principal if op is not None else "")
            )
            prompt = build_prompt(kind="question", session_id=session_id,
                                  prompt_id=interaction_id, questions=questions,
                                  in_group=in_group, initiator=initiator)
            self.runtime.prompts.add(prompt)
            seen.add(interaction_id)
            card = None
            if questions and all(q.options for q in questions):
                sections = []
                for qi, q in enumerate(questions, start=1):
                    head = f"Q{qi}／{len(questions)} {q.header}" if len(questions) > 1 else (q.header or "需要你选择")
                    sections.append({
                        "body": f"**{head}**\n{q.text}",
                        "options": [
                            {"label": f"{oi}. {opt.label}", "value": f"q{qi}:{oi}"}
                            for oi, opt in enumerate(q.options, start=1)
                        ],
                    })
                card = {"title": questions[0].header or "需要你选择", "sections": sections}
            self.runtime.on_host_event(session_id, prompt.render(), kind="prompt",
                                       event_id=f"question:{interaction_id}", card=card)


def _default_question_source(session_id: str) -> list[dict]:
    from human_interaction import get_human_interaction_service  # type: ignore

    return get_human_interaction_service().list(session_id, status="pending")
