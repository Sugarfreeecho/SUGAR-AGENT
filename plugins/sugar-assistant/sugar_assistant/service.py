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
        mentions=list(row.get("mentions") or []),
        is_mention_all=bool(row.get("is_mention_all")),
        merged_message_ids=list(row.get("merged_message_ids") or []),
        raw=row.get("raw") if isinstance(row.get("raw"), dict) else {},
    )


class SugarAssistantService:
    def __init__(
        self,
        runtime: TransportRuntime,
        *,
        relay_timeout: float = 900.0,
        merge_window_ms: int = 0,
        queue_path: str = "",
    ) -> None:
        self.runtime = runtime
        self.relay = EventRelay(runtime, watchdog_seconds=relay_timeout)
        self._tasks: set[asyncio.Task] = set()
        self.merge_window = max(0, int(merge_window_ms)) / 1000.0
        self._buffers: dict[str, dict] = {}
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
    async def handle(self, inbound: Inbound) -> HandleResult:
        # 13.4 命令与卡片按钮回调不参与 0.4s 合并窗口，立即执行（防连点两题被拼成一条或额外等 0.4s）
        is_card_action = bool(isinstance(inbound.raw, dict) and inbound.raw.get("cardAction"))
        if self.merge_window and not is_card_action and not parse_command(inbound.text):
            return await self._handle_batched(inbound)
        return await self._dispatch_one(inbound)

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
            self._spawn_relay(result.session_id)
        return result

    async def _handle_batched(self, inbound: Inbound) -> HandleResult:
        """13.1-13.5 按 `(通道, 会话, 发送者)` 在窗口内合并，不同人不混拼。"""
        key = f"{inbound.channel.channel}:{inbound.conversation.chat_id}:{inbound.sender.user_id}"
        buffer = self._buffers.get(key)
        if buffer is not None:
            buffer["items"].append(inbound)
            return HandleResult(ok=True, status="buffered")
        buffer = {"items": [inbound]}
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
        for idx, item in enumerate(items, start=1):
            all_ids.append(item.message_id)
            all_mentions.extend(item.mentions or [])
            seg_lines: list[str] = []
            if item.text:
                seg_lines.append(f"【{idx}】{item.text}")
            elif item.attachments:
                seg_lines.append(f"【{idx}】")
            for att in item.attachments or []:
                all_attachments.append(att)
                # 13.3 附件跟在所属消息后面，保持图文对应
                if att.downloaded and att.path:
                    seg_lines.append(f"（附件：{att.name or att.kind} -> {att.path}）")
                else:
                    seg_lines.append(f"（附件：{att.name or att.kind}）")
            if seg_lines:
                parts.append("\n".join(seg_lines))
        merged = dict(first.__dict__)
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
        task.add_done_callback(lambda _t: self._relay_tasks.pop(session_id, None))

    async def _relay(self, session_id: str) -> None:
        try:
            reason = await self.relay.consume(session_id)
            if reason == "timeout":
                LOG.debug("会话 %s 的订阅看门狗超时结束", session_id)
            if reason in {"timeout", "finished"}:
                pending_op = self.runtime.ops.by_session(session_id)
                if pending_op is not None and pending_op.status == "running":
                    self.runtime._log("relay_ended", session_id=session_id, reason=reason, op_id=pending_op.id)
            if self.relay.delivered == 0:
                LOG.info("会话 %s 这一轮没有消息转发到通道（reason=%s）", session_id[:8], reason)
        except Exception as exc:
            LOG.warning("会话 %s 的事件订阅失败：%s", session_id, exc)
            self.runtime._log("relay_error", session_id=session_id, detail=str(exc)[:200])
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
