"""把 Core 与事件转接装成一个对 Adapter 友好的门面。

v2 增强（第 13 / 14 章）：
  1. 0.4s 合并窗按 `(通道, 会话, 发送者)` 隔离合并（不同人绝不混拼）；
     多条合并时按 `【1】【2】` 编号、附件跟在所属消息后、保留全部 `attachments` 与 `merged_message_ids`；
     斜杠命令跳过合并窗立即执行。
  2. 忙时持久化排队（`queue.json`）：群聊异人触发 `busy` 时自动入队并立即回排位回执，
     当前轮结束后自动出队继续；超 30 分钟或重试 3 次作废并告知。
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any

from .commands import parse_command
from .models import Attachment, ChannelId, ConversationRef, Inbound, Principal
from .relay import EventRelay
from .runtime import HandleResult, TransportRuntime
from .storage import JsonStore

LOG = logging.getLogger("sugar_assistant.service")

QUEUE_TTL_SEC = 1800.0  # 14.4 排队超过 30 分钟作废
QUEUE_MAX_RETRIES = 3   # 14.4 最多重试 3 次


def _serialize_inbound(inbound: Inbound) -> dict[str, Any]:
    return {
        "channel": inbound.channel.channel,
        "account": inbound.channel.account,
        "chat_id": inbound.conversation.chat_id,
        "kind": inbound.conversation.kind,
        "thread_id": inbound.conversation.thread_id,
        "user_id": inbound.sender.user_id,
        "display": inbound.sender.display,
        "message_id": inbound.message_id,
        "text": inbound.text,
        "attachments": [att.to_wire() for att in inbound.attachments],
        "reply_to": inbound.reply_to,
        "received_at": inbound.received_at,
        "quoted_text": inbound.quoted_text,
        "quoted_sender": inbound.quoted_sender,
        "quoted_time": inbound.quoted_time,
        "mentions": list(inbound.mentions),
        "is_mention_all": inbound.is_mention_all,
        "merged_message_ids": list(inbound.merged_message_ids),
        "raw": inbound.raw if isinstance(inbound.raw, dict) else {},
        "queued_at": time.time(),
        "attempts": 0,
    }


def _deserialize_inbound(row: dict[str, Any]) -> Inbound:
    attachments = [
        Attachment(
            kind=item.get("kind", "file"),
            path=str(item.get("path") or ""),
            size=int(item.get("size") or 0),
            name=str(item.get("name") or ""),
            file_key=str(item.get("fileKey") or ""),
            message_id=str(item.get("messageId") or ""),
            downloaded=bool(item.get("downloaded")),
            mime=str(item.get("mime") or ""),
            url=str(item.get("url") or ""),
            transcript=str(item.get("transcript") or ""),
            duration_ms=int(item.get("durationMs") or item.get("duration_ms") or 0),
        )
        for item in (row.get("attachments") or [])
        if isinstance(item, dict)
    ]
    return Inbound(
        channel=ChannelId(str(row.get("channel") or ""), str(row.get("account") or "default")),
        conversation=ConversationRef(
            chat_id=str(row.get("chat_id") or ""),
            kind=row.get("kind") or "p2p",
            thread_id=row.get("thread_id"),
        ),
        sender=Principal(str(row.get("channel") or ""), str(row.get("user_id") or ""), str(row.get("display") or "")),
        message_id=str(row.get("message_id") or ""),
        text=str(row.get("text") or ""),
        attachments=attachments,
        reply_to=row.get("reply_to"),
        received_at=float(row.get("received_at") or time.time()),
        quoted_text=str(row.get("quoted_text") or ""),
        quoted_sender=str(row.get("quoted_sender") or ""),
        quoted_time=str(row.get("quoted_time") or ""),
        mentions=list(row.get("mentions") or []),
        is_mention_all=bool(row.get("is_mention_all")),
        merged_message_ids=list(row.get("merged_message_ids") or []),
        raw=row.get("raw") if isinstance(row.get("raw"), dict) else {},
    )


MAX_PARKED_ATTACHMENTS = 20


class SugarAssistantService:
    def __init__(
        self,
        runtime: TransportRuntime,
        *,
        relay_timeout: float = 0.0,
        turn_budget_sec: float | None = None,
        turn_max_tool_calls: int | None = None,
        merge_window_ms: int = 0,
        attachment_merge_window_ms: int = 0,
        auto_reply_attachments: bool = True,
        queue_path: str = "",
    ) -> None:
        self.runtime = runtime
        self.relay = EventRelay(
            runtime,
            watchdog_seconds=relay_timeout,
            turn_budget_sec=turn_budget_sec,
            turn_max_tool_calls=turn_max_tool_calls,
        )
        self._tasks: set[asyncio.Task] = set()
        self.merge_window = max(0, int(merge_window_ms)) / 1000.0
        self.attachment_merge_window = max(0, int(attachment_merge_window_ms)) / 1000.0
        self.auto_reply_attachments = bool(auto_reply_attachments)
        self._buffers: dict[str, dict] = {}
        self._parked: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._relay_tasks: dict[str, asyncio.Task] = {}
        self._bg_listener: Any = None
        self._queue_store: JsonStore | None = None
        if queue_path:
            self._queue_store = JsonStore(queue_path)
        else:
            ops_path = getattr(getattr(runtime.ops, "_store", None), "path", "")
            if ops_path:
                self._queue_store = JsonStore(os.path.join(os.path.dirname(ops_path), "queue.json"))

    # ------------------------------------------------------------------ 入站
    @staticmethod
    def _batch_key(inbound: Inbound) -> str:
        return f"{inbound.channel.channel}:{inbound.conversation.chat_id}:{inbound.sender.user_id}"

    @staticmethod
    def _is_pure_attachment(inbound: Inbound) -> bool:
        """纯附件消息（图片/文件等，无正文且不含语音指令），适合进入附件合并等待窗或停靠等文字指令。"""
        if not inbound.attachments or (inbound.text or "").strip():
            return False
        # 语音消息本身就是口述指令，不进 10 秒附件等待窗，应立即下载并转文字执行
        if any(att.kind == "voice" for att in inbound.attachments):
            return False
        return True

    async def handle(self, inbound: Inbound) -> HandleResult:
        # 13.4 命令与卡片按钮回调不参与合并窗口，立即执行（防连点两题被拼成一条或额外等）
        key = self._batch_key(inbound)
        is_card_action = bool(isinstance(inbound.raw, dict) and inbound.raw.get("cardAction"))
        cmd = parse_command(inbound.text)
        if is_card_action or cmd:
            if cmd and cmd.kind == "new":
                self._claim_parked(key)
            return await self._dispatch_one(inbound)

        # 13.1.1 纯附件消息：优先并入已打开的 0.4s 文字缓冲；否则按配置进入停靠等待窗（默认 10s）或无限期等文字指令
        if self._is_pure_attachment(inbound):
            if key in self._buffers:
                self._buffers[key]["items"].append(inbound)
                return HandleResult(ok=True, status="buffered")
            if (not self.auto_reply_attachments) or self.attachment_merge_window > 0:
                return self._park_attachment(key, inbound)

        # 普通文字（或图文混合）：若同一发送者此前停靠了纯附件，立即认领并拼到本条之前合成一轮
        parked_items = self._claim_parked(key)
        if self.merge_window:
            return await self._handle_batched(inbound, prepend=parked_items)
        if parked_items:
            merged = self._merge_items([*parked_items, inbound])
            self.runtime._log(
                "attachment_merge_claimed",
                conversation=key,
                parked=len(parked_items),
                message_ids=[it.message_id for it in [*parked_items, inbound]],
            )
            return await self._dispatch_one(merged)
        return await self._dispatch_one(inbound)

    def _park_attachment(self, key: str, inbound: Inbound) -> HandleResult:
        """停靠纯附件批次：连发多附件会重置计时器；关闭 auto_reply_attachments 时不设定时器，等文字指令一并认领。"""
        existing = self._parked.get(key)
        items: list[Inbound] = []
        if existing is not None:
            old_task = existing.get("task")
            if old_task is not None and not old_task.done():
                old_task.cancel()
            items = list(existing.get("items") or [])
        items.append(inbound)
        if len(items) > MAX_PARKED_ATTACHMENTS:
            items = items[-MAX_PARKED_ATTACHMENTS:]

        task: asyncio.Task | None = None
        wait_sec = self.attachment_merge_window
        if self.auto_reply_attachments and wait_sec > 0:
            task = asyncio.create_task(self._flush_parked(key, wait_sec))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        self._parked[key] = {"items": items, "task": task, "parked_at": time.time()}
        self.runtime._log(
            "attachment_parked",
            conversation=key,
            count=len(items),
            wait_ms=round(wait_sec * 1000) if task is not None else 0,
            auto_reply=self.auto_reply_attachments,
        )
        return HandleResult(ok=True, status="parked")

    def _claim_parked(self, key: str) -> list[Inbound]:
        """认领并清空该发送者的停靠附件批次（同时取消等待定时器）。"""
        entry = self._parked.pop(key, None)
        if not entry:
            return []
        old_task = entry.get("task")
        if old_task is not None and not old_task.done():
            old_task.cancel()
        return list(entry.get("items") or [])

    async def _flush_parked(self, key: str, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._parked.get(key)
            if not entry or entry.get("task") is not asyncio.current_task():
                return
            self._parked.pop(key, None)
            items = list(entry.get("items") or [])
            if not items:
                return
            try:
                inbound = self._merge_items(items)
                self.runtime._log(
                    "attachment_park_flushed",
                    conversation=key,
                    count=len(items),
                    message_ids=[it.message_id for it in items],
                )
                await self._dispatch_one(inbound)
            except Exception:
                LOG.exception("停靠附件到期处理失败（key=%s）", key)
                self.runtime._log("flush_error", conversation=key)

    async def _dispatch_one(self, inbound: Inbound) -> HandleResult:
        result = await asyncio.to_thread(self.runtime.handle_inbound, inbound)
        # 14.1-14.3 忙时持久化排队并立即回排位回执
        if result.status == "busy" and result.session_id:
            pos = self._enqueue_busy(result.session_id, inbound)
            reply = f"上一条还在跑，已为你排在第 {pos} 位，完成后立即处理。"
            await asyncio.to_thread(self.runtime.reply_now, inbound, reply)
            return HandleResult(ok=True, status="queued", session_id=result.session_id, reply=reply, level=result.level)
        if not result.ok and result.status not in {"duplicate", "ignored"}:
            LOG.warning("入站未处理：status=%s reason=%s", result.status, result.reason or "-")
        if result.reply:
            await asyncio.to_thread(self.runtime.reply_now, inbound, result.reply)
        if result.ok and result.session_id:
            if result.status == "prompt":
                existing = self._relay_tasks.get(result.session_id)
                if existing is None or existing.done():
                    self._spawn_relay(result.session_id)
            elif result.status != "command":
                self._spawn_relay(result.session_id)
        return result

    async def _handle_batched(self, inbound: Inbound, *, prepend: list[Inbound] | None = None) -> HandleResult:
        """13.1-13.5 按 `(通道, 会话, 发送者)` 在窗口内合并，不同人不混拼。"""
        key = self._batch_key(inbound)
        batch_items = [*(prepend or []), inbound]
        buffer = self._buffers.get(key)
        if buffer is not None:
            buffer["items"].extend(batch_items)
            return HandleResult(ok=True, status="buffered")
        buffer = {"items": batch_items}
        self._buffers[key] = buffer
        task = asyncio.create_task(self._flush_buffer(key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return HandleResult(ok=True, status="buffered")

    async def _flush_buffer(self, key: str) -> None:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            await self._flush_locked(key)

    @staticmethod
    def _merge_items(items: list[Inbound]) -> Inbound:
        first = items[0]
        if len(items) == 1:
            return first
        parts: list[str] = []
        all_attachments: list[Attachment] = []
        all_mentions: list[dict] = []
        all_ids: list[str] = []
        all_quoted_atts: list[dict] = []
        for idx, item in enumerate(items, start=1):
            all_ids.append(item.message_id)
            all_mentions.extend(item.mentions or [])
            if isinstance(item.raw, dict) and isinstance(item.raw.get("quotedAttachments"), list):
                all_quoted_atts.extend(item.raw["quotedAttachments"])
            seg_lines: list[str] = []
            if item.text:
                seg_lines.append(f"【{idx}】{item.text}")
            elif item.attachments:
                seg_lines.append(f"【{idx}】")
            for att in item.attachments or []:
                all_attachments.append(att)
                # 13.3 附件跟在所属消息后面，保持图文对应；只写文件名/类型，绝不把
                # 尚未归拢的 data/inbound/<channel>/ 本机绝对路径拼进用户正文
                seg_lines.append(f"（附件：{att.name or att.kind}）")
            if seg_lines:
                parts.append("\n".join(seg_lines))
        merged = dict(first.__dict__)
        merged_raw = dict(first.raw) if isinstance(first.raw, dict) else {}
        # 群聊先发纯文件（无 @）再补「@助手 帮我看下」时，必须保留后续消息的 botMentioned / self / 名称 / 引用信息
        if any(bool((it.raw or {}).get("botMentioned")) for it in items if isinstance(it.raw, dict)):
            merged_raw["botMentioned"] = True
        if any(bool((it.raw or {}).get("self")) for it in items if isinstance(it.raw, dict)):
            merged_raw["self"] = True
        for rk in ("chatName", "peerName", "quotedSender", "quotedSenderId", "quotedTime"):
            if not merged_raw.get(rk):
                for it in items:
                    if isinstance(it.raw, dict) and it.raw.get(rk):
                        merged_raw[rk] = it.raw[rk]
                        break
        if all_quoted_atts:
            merged_raw["quotedAttachments"] = all_quoted_atts
        merged["raw"] = merged_raw
        if not merged.get("reply_to"):
            for it in items:
                if it.reply_to:
                    merged["reply_to"] = it.reply_to
                    break
        if not merged.get("quoted_text"):
            for it in items:
                if it.quoted_text:
                    merged["quoted_text"] = it.quoted_text
                    break
        if not merged.get("quoted_sender"):
            for it in items:
                if it.quoted_sender:
                    merged["quoted_sender"] = it.quoted_sender
                    break
        if not merged.get("quoted_time"):
            for it in items:
                if it.quoted_time:
                    merged["quoted_time"] = it.quoted_time
                    break
        merged["is_mention_all"] = any(it.is_mention_all for it in items)
        merged["text"] = "\n\n".join(parts)
        merged["attachments"] = all_attachments
        merged["mentions"] = all_mentions
        merged["merged_message_ids"] = all_ids
        return Inbound(**merged)

    async def _flush_locked(self, key: str) -> None:
        try:
            await asyncio.sleep(self.merge_window)
            buffer = self._buffers.pop(key, None)
            if not buffer:
                return
            items = buffer["items"]
            inbound = self._merge_items(items)
            self.runtime._log("merge", conversation=key, count=len(items),
                              message_ids=[item.message_id for item in items])
            await self._dispatch_one(inbound)
        except Exception:
            LOG.exception("合并消息处理失败（key=%s）", key)
            self.runtime._log("flush_error", conversation=key)

    # ------------------------------------------------------------------ 忙时持久化队列
    def _enqueue_busy(self, session_id: str, inbound: Inbound) -> int:
        if self._queue_store is None:
            return 1
        row = _serialize_inbound(inbound)

        def mutate(data: dict) -> int:
            queues = data.setdefault("queues", {})
            items = queues.setdefault(session_id, [])
            items.append(row)
            return len(items)

        return int(self._queue_store.update(mutate) or 1)

    def _pop_busy(self, session_id: str) -> dict[str, Any] | None:
        if self._queue_store is None:
            return None

        def mutate(data: dict) -> dict[str, Any] | None:
            queues = data.setdefault("queues", {})
            items = queues.get(session_id) or []
            if not items:
                return None
            head = items.pop(0)
            if not items:
                queues.pop(session_id, None)
            return head

        return self._queue_store.update(mutate)

    async def _drain_busy_queue(self, session_id: str) -> None:
        while True:
            row = self._pop_busy(session_id)
            if row is None:
                return
            inbound = _deserialize_inbound(row)
            queued_at = float(row.get("queued_at") or 0)
            attempts = int(row.get("attempts") or 0)
            if queued_at and (time.time() - queued_at) > QUEUE_TTL_SEC:
                await asyncio.to_thread(self.runtime.reply_now, inbound, "排队超过 30 分钟已自动作废，请重新发送。")
                continue
            if attempts >= QUEUE_MAX_RETRIES:
                await asyncio.to_thread(self.runtime.reply_now, inbound, "排队消息多次尝试失败已作废，请重新发送。")
                continue
            result = await asyncio.to_thread(self.runtime.handle_inbound, inbound)
            if result.status == "busy":
                row["attempts"] = attempts + 1
                self._requeue_front(session_id, row)
                return
            if result.reply:
                await asyncio.to_thread(self.runtime.reply_now, inbound, result.reply)
            if result.ok and result.session_id:
                self._spawn_relay(result.session_id)
                return

    def _requeue_front(self, session_id: str, row: dict[str, Any]) -> None:
        if self._queue_store is None:
            return

        def mutate(data: dict) -> None:
            queues = data.setdefault("queues", {})
            items = queues.setdefault(session_id, [])
            items.insert(0, row)

        self._queue_store.update(mutate)

    # ------------------------------------------------------------------ 事件转接
    def _spawn_relay(self, session_id: str) -> None:
        previous = self._relay_tasks.get(session_id)
        if previous is not None and not previous.done():
            previous.cancel()
        self._relay_tasks[session_id] = task = asyncio.create_task(
            self._relay(session_id), name=f"sugar-relay-{session_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(
            lambda _t: self._relay_tasks.pop(session_id, None) if self._relay_tasks.get(session_id) is _t else None
        )

    async def _relay(self, session_id: str) -> None:
        delivered_before = self.relay.delivered
        try:
            reason = await self.relay.consume(session_id)
            sent_this_turn = self.relay.delivered - delivered_before
            if reason == "timeout":
                LOG.debug("会话 %s 的订阅看门狗超时结束", session_id)
            if reason in {"timeout", "finished"}:
                pending_op = self.runtime.ops.active_by_session(session_id)
                if pending_op is not None:
                    self.runtime._log("relay_ended", session_id=session_id, reason=reason, op_id=pending_op.id)
                    end_status = "expired" if (reason == "timeout" or sent_this_turn <= 0) else "done"
                    self.runtime._log(
                        "delivery",
                        session_id=session_id,
                        status="expired" if end_status == "expired" else "skipped",
                        message_kind="final",
                        detail=f"事件流结束（reason={reason}）",
                    )
                    self.runtime._finalize_session_ops(
                        session_id,
                        end_status,
                        op=pending_op,
                        clear_checkpoint=(end_status == "done"),
                    )
            if sent_this_turn == 0:
                LOG.info("会话 %s 这一轮没有消息转发到通道（reason=%s）", session_id[:8], reason)
        except Exception as exc:
            LOG.warning("会话 %s 的事件订阅失败：%s", session_id, exc)
            detail = str(exc)[:200]
            self.runtime._log("relay_error", session_id=session_id, detail=detail)
            self.runtime._log(
                "delivery",
                session_id=session_id,
                status="failed",
                message_kind="final",
                detail=detail,
            )
            self.runtime._finalize_session_ops(session_id, "failed")
        finally:
            try:
                await self._drain_busy_queue(session_id)
            except Exception as exc:
                LOG.warning("会话 %s 排队出队失败：%s", session_id, exc)

    async def resume_queued(self) -> int:
        """14.3 宿主重启后自动恢复消费 queue.json 中未过期的排队消息。"""
        if self._queue_store is None:
            return 0
        queues = (self._queue_store.read().get("queues") or {})
        resumed = 0
        for session_id in list(queues.keys()):
            if queues.get(session_id):
                task = asyncio.create_task(self._drain_busy_queue(session_id), name=f"sugar-resume-{session_id[:8]}")
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                resumed += 1
        return resumed

    def attach_background_listener(self) -> bool:
        """10.5.4 / 10.5.5 / 16.7 监听宿主事件总线，捕获定时任务与子代理后台唤醒的终态并补推 IM。"""
        if self._bg_listener is not None:
            return True
        try:
            from session_event_bus import add_event_listener  # type: ignore
        except Exception:
            return False

        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        def _on_bus_event(session_id: str, event: dict) -> None:
            if not isinstance(event, dict):
                return
            kind = str(event.get("type") or "")
            if kind not in {"final", "assistant_final_committed", "run_failed", "error"}:
                return
            # 闸门 ①：正在由实时 relay 消费的会话直接跳过，绝不重复推送
            active = self._relay_tasks.get(session_id)
            if active is not None and not active.done():
                return
            ev_copy = dict(event)
            target_loop = loop
            if target_loop is None or not target_loop.is_running():
                try:
                    target_loop = asyncio.get_running_loop()
                except RuntimeError:
                    target_loop = None

            def _run_bg() -> None:
                self.runtime.handle_background_event(
                    session_id,
                    ev_copy,
                    realtime_active=bool(
                        self._relay_tasks.get(session_id) and not self._relay_tasks[session_id].done()
                    ),
                )

            if target_loop is not None and target_loop.is_running():
                target_loop.call_soon_threadsafe(lambda: asyncio.create_task(asyncio.to_thread(_run_bg)))
            else:
                import threading

                threading.Thread(target=_run_bg, name="sugar-bg-push", daemon=True).start()

        add_event_listener(_on_bus_event)
        self._bg_listener = _on_bus_event
        return True

    # ------------------------------------------------------------------ 生命周期
    async def close(self) -> None:
        if self._bg_listener is not None:
            try:
                from session_event_bus import remove_event_listener  # type: ignore

                remove_event_listener(self._bg_listener)
            except Exception:
                pass
            self._bg_listener = None
        for entry in list(self._parked.values()):
            task = entry.get("task")
            if task is not None and not task.done():
                task.cancel()
        self._parked.clear()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()


async def start_channels(adapters: dict, sink) -> list[tuple[str, str]]:
    """逐个启动通道；单个通道起不来只记录，不拖垮插件。"""
    failures: list[tuple[str, str]] = []
    for name, adapter in adapters.items():
        try:
            await adapter.start(sink)
        except Exception as exc:
            LOG.warning("通道 %s 启动失败：%s", name, exc)
            failures.append((name, str(exc)))
    return failures
