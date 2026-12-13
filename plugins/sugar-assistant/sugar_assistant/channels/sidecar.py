"""子进程 Sidecar 通道（JSON Lines 协议 v2）。

协议（一行一个 JSON），双向：

    sidecar → Core
      {"type":"ready","account":..,"displayName":..}
      {"type":"inbound","peerId":..,"peerName":..,"chatId":..,"groupId":..,"messageId":..,
       "contextToken":..,"text":..,"receivedAt":..,"chatName":..,"self":bool,
       "attachments":[{"kind","path","size","name","fileKey","downloaded","mime","url"}],
       "replyTo":..,"quotedText":..,"mentions":[..],"isMentionAll":bool,"senderMeta":{..}}
      {"type":"sent","id":<req_id>,"ok":true,"status":"sent","serverMessageId":..,"via":..}
      {"type":"sent","id":<req_id>,"ok":false,"status":"failed|retryable|unknown",
       "code":..,"error":".."}
      {"type":"rpc","id":<req_id>,"ok":true,"data":{..},"error":..}

    Core → sidecar
      {"type":"send","id":..,"to":..,"text":..,"contextToken":..,"media":[..],"meta":{..}}
      {"type":"card","id":..,"to":..,"card":{..},"text":..}
      {"type":"react","id":..,"chatId":..,"messageId":..,"phase":"received|done"}
      {"type":"download","id":..,"messageId":..,"fileKey":..,"kind":..,"fileName":..,"targetDir":..}
      {"type":"rpc","id":..,"method":..,"params":{..}}
      {"type":"stop"}
"""
from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..models import (
    Attachment,
    Capabilities,
    ChannelId,
    ConversationRef,
    Delivery,
    Inbound,
    Principal,
    SendOutcome,
    SendResult,
)
from ..nodebin import node_bin
from .base import AdapterError, ChannelAppBase, InboundSink

LOG = logging.getLogger("sugar_assistant.sidecar")

_CURRENT_LOOP = None


@dataclass
class SidecarSpec:
    name: str
    script: str = ""
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    capabilities: Capabilities = field(default_factory=Capabilities)
    send_timeout: float = 20.0
    node: str = ""

    def argv(self) -> list[str]:
        return list(self.command) or [self.node or node_bin(), self.script]


class SidecarChannel(ChannelAppBase):
    """一个通道 = 一个子进程（Python/Node）+ JSON Lines v2 协议。"""

    def __init__(self, spec: SidecarSpec) -> None:
        self.spec = spec
        self.id = spec.name
        self.capabilities = spec.capabilities
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._sink: InboundSink | None = None
        self._loop = None
        self._waiters: dict[str, queue.Queue] = {}
        self._lock = threading.Lock()
        self._seq = 0
        self.started = False
        self.ready = False
        self.last_error = ""
        self.sent = 0
        self.failed = 0
        self.display_name = ""
        self.account = ""
        self.stale_token = False
        self._stop = threading.Event()

    def assistant_display_name(self) -> str:
        return self.display_name

    # ------------------------------------------------------------------ 生命周期
    async def start(self, sink: InboundSink) -> None:
        import asyncio
        global _CURRENT_LOOP

        self._stop.clear()
        self.ready = False
        self._sink = sink
        self._loop = asyncio.get_running_loop()
        _CURRENT_LOOP = self._loop
        env = {**os.environ, **self.spec.env}
        try:
            self._proc = subprocess.Popen(
                self.spec.argv(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
            )
        except FileNotFoundError as exc:
            exe = (self.spec.argv() or [self.spec.node or "node"])[0]
            raise AdapterError(self.id, f"启动 sidecar 失败（找不到 {exe}）：{exc}") from exc
        self._reader = threading.Thread(target=self._read_loop, name=f"sugar-{self.id}-reader", daemon=True)
        self._reader.start()
        threading.Thread(target=self._drain_stderr, name=f"sugar-{self.id}-stderr", daemon=True).start()
        self.started = True

    async def stop(self) -> None:
        self._stop.set()
        proc, self._proc = self._proc, None
        self.started = False
        self.ready = False
        self._waiters.clear()
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(json.dumps({"type": "stop"}) + "\n")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            reader = self._reader
            self._reader = None
            if reader is not None and reader.is_alive():
                reader.join(timeout=1.0)

    # ------------------------------------------------------------------ 入站
    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    self._dispatch(message)
                except Exception as exc:
                    LOG.warning("%s 分发失败：%s", self.id, exc)
        except Exception as exc:
            if not self._stop.is_set():
                self.last_error = f"读取 sidecar 输出失败：{exc}"
                LOG.warning("%s 读循环退出：%s", self.id, exc)

    def _dispatch(self, message: dict) -> None:
        kind = str(message.get("type") or "")
        if kind in {"sent", "rpc"}:
            request_id = str(message.get("id") or "")
            waiter = self._waiters.pop(request_id, None)
            if waiter is not None:
                waiter.put(message)
            return
        if kind == "ready":
            self.ready = True
            self.stale_token = False
            if message.get("displayName"):
                self.display_name = str(message.get("displayName"))
            if message.get("account"):
                self.account = str(message.get("account"))
            LOG.info("%s sidecar 就绪", self.id)
            return
        if kind == "recv":
            LOG.info("%s 入站 message=%s chars=%s chat=%s",
                     self.id, str(message.get("messageId") or "")[-12:],
                     message.get("chars"), str(message.get("chatId") or "")[-8:])
            return
        if kind == "poll":
            LOG.info("%s 轮询 chat=%s items=%s", self.id, message.get("chat"), message.get("items"))
            return
        if kind == "recalled":
            LOG.info("%s 消息撤回 chat=%s message=%s",
                     self.id, str(message.get("chatId") or "")[-8:], str(message.get("messageId") or "")[-12:])
            return
        if kind == "error":
            self.last_error = str(message.get("error") or message.get("message") or "sidecar error")
            if message.get("staleToken") or str(message.get("code") or "") == "-14":
                self.stale_token = True
                self.ready = False
            LOG.warning("%s sidecar 报错：%s", self.id, self.last_error)
            return
        if kind != "inbound":
            return
        inbound = self._to_inbound(message)
        if inbound is None:
            return
        sink, loop = self._sink, self._loop
        if loop is None or loop.is_closed():
            loop = _CURRENT_LOOP
        if sink is None or loop is None:
            return
        import asyncio

        if loop.is_closed() or not loop.is_running():
            self.last_error = "事件循环已关闭，入站消息被丢弃"
            LOG.warning("%s 分发失败：宿主事件循环不可用", self.id)
            return

        asyncio.run_coroutine_threadsafe(sink(inbound), loop)

    def _to_inbound(self, message: dict) -> Inbound | None:
        peer = str(message.get("peerId") or message.get("from") or "")
        text = str(message.get("text") or "")
        chat = str(message.get("chatId") or message.get("groupId") or peer)
        raw_attachments = message.get("attachments") or []
        attachments: list[Attachment] = []
        for item in raw_attachments:
            if not isinstance(item, dict):
                continue
            akind = str(item.get("kind") or "file")
            if akind not in {"image", "file", "voice", "video", "sticker"}:
                akind = "file"
            attachments.append(Attachment(
                kind=akind,  # type: ignore[arg-type]
                path=str(item.get("path") or ""),
                size=int(item.get("size") or 0),
                name=str(item.get("name") or ""),
                file_key=str(item.get("fileKey") or item.get("file_key") or ""),
                message_id=str(item.get("messageId") or message.get("messageId") or ""),
                downloaded=bool(item.get("downloaded", bool(item.get("path")))),
                mime=str(item.get("mime") or ""),
                url=str(item.get("url") or ""),
                transcript=str(item.get("transcript") or ""),
                duration_ms=int(item.get("durationMs") or item.get("duration_ms") or 0),
            ))
        # v2：纯媒体消息（无 text 但有 attachments）允许正常入站
        if not peer or (not text and not attachments):
            return None
        peer_name = str(message.get("peerName") or message.get("senderName") or "")
        mentions = message.get("mentions") if isinstance(message.get("mentions"), list) else []
        sender_meta = message.get("senderMeta") if isinstance(message.get("senderMeta"), dict) else {}
        return Inbound(
            channel=ChannelId(self.id, str(message.get("account") or "default")),
            conversation=ConversationRef(
                chat_id=chat,
                kind="group" if message.get("groupId") else "p2p",
                thread_id=str(message.get("threadId") or "") or None,
            ),
            sender=Principal(self.id, peer, display=peer_name),
            message_id=str(message.get("messageId") or f"{peer}:{message.get('receivedAt') or time.time()}"),
            text=text,
            attachments=attachments,
            reply_to=str(message.get("replyTo") or "") or None,
            quoted_text=str(message.get("quotedText") or ""),
            quoted_sender=str(message.get("quotedSender") or ""),
            quoted_time=str(message.get("quotedTime") or ""),
            mentions=mentions,
            is_mention_all=bool(message.get("isMentionAll")),
            sender_meta=sender_meta,
            raw={
                "contextToken": message.get("contextToken"),
                "self": bool(message.get("self")),
                "chatName": str(message.get("chatName") or ""),
                "peerName": peer_name,
                "cardAction": bool(message.get("cardAction")),
                "botMentioned": bool(message.get("botMentioned", True)),
                "messageType": str(message.get("messageType") or ""),
                "quotedSender": str(message.get("quotedSender") or ""),
                "quotedSenderId": str(message.get("quotedSenderId") or ""),
                "quotedTime": str(message.get("quotedTime") or ""),
                "quotedAttachments": message.get("quotedAttachments") if isinstance(message.get("quotedAttachments"), list) else [],
            },
        )

    # ------------------------------------------------------------------ 通用 RPC
    def request(self, payload: dict, *, timeout: float | None = None) -> dict:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return {"ok": False, "status": "unreachable", "error": "sidecar 未运行"}
        request_id = self._next_id()
        waiter: queue.Queue = queue.Queue(maxsize=1)
        self._waiters[request_id] = waiter
        envelope = {**payload, "id": request_id}
        try:
            self._write(envelope)
        except Exception as exc:
            self._waiters.pop(request_id, None)
            return {"ok": False, "status": "unreachable", "error": f"写入 sidecar 失败：{exc}"}
        try:
            return waiter.get(timeout=timeout or self.spec.send_timeout)
        except queue.Empty:
            self._waiters.pop(request_id, None)
            return {"ok": False, "status": "unknown", "error": "sidecar 未回执"}

    def react(self, chat_id: str, message_id: str, phase: str) -> bool:
        if not self.capabilities.reactions or not message_id:
            return False
        resp = self.request({"type": "react", "chatId": chat_id, "messageId": message_id, "phase": phase}, timeout=5.0)
        return bool(resp.get("ok"))

    def set_typing(self, chat_id: str, typing: bool, *, peer_id: str = "") -> bool:
        if not self.capabilities.typing or not (chat_id or peer_id):
            return False
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            self._write({
                "type": "typing",
                "to": chat_id,
                "peerId": peer_id or chat_id,
                "typing": bool(typing),
            })
            return True
        except Exception:
            return False

    def download_attachment(self, message_id: str, file_key: str, *, kind: str = "file",
                            file_name: str = "", target_dir: str = "") -> str:
        resp = self.request({
            "type": "download",
            "messageId": message_id,
            "fileKey": file_key,
            "kind": kind,
            "fileName": file_name,
            "targetDir": target_dir,
        }, timeout=120.0)
        if not resp.get("ok"):
            raise RuntimeError(str(resp.get("error") or "下载附件失败"))
        return str((resp.get("data") or {}).get("path") or resp.get("path") or "")

    # ------------------------------------------------------------------ 出站
    def send(self, delivery: Delivery) -> SendResult:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self.failed += 1
            return SendResult(SendOutcome.UNREACHABLE, "sidecar 未运行")
        started = time.perf_counter()
        meta = delivery.meta or {}
        payload: dict[str, Any] = {
            "type": "send",
            "to": delivery.conversation.chat_id,
            "conversationKind": delivery.conversation.kind,
            "text": delivery.text,
            "kind": delivery.kind,
        }
        if delivery.attachments:
            payload["media"] = [att.to_wire() for att in delivery.attachments]
        if delivery.reply_to:
            payload["replyTo"] = delivery.reply_to
        if meta.get("rich_post"):
            payload["richPost"] = True
        if isinstance(meta.get("post_content"), dict):
            payload["postContent"] = meta["post_content"]
            if len(delivery.attachments) == 1:
                # 兼容旧 worker 单附件字段
                payload["mediaItem"] = delivery.attachments[0].to_wire()
        card = meta.get("card")
        if card and (self.capabilities.buttons or self.capabilities.cards):
            payload.update({"type": "card", "card": card})
        token = meta.get("context_token") or meta.get("contextToken")
        if token:
            payload["contextToken"] = token
        if meta.get("post"):
            payload["post"] = meta["post"]
        if meta.get("sticker_key"):
            payload["stickerKey"] = meta["sticker_key"]

        send_timeout = max(self.spec.send_timeout, 90.0) if delivery.attachments else self.spec.send_timeout
        result = self.request(payload, timeout=send_timeout)
        total_ms = round((time.perf_counter() - started) * 1000)
        api_ms = result.get("apiMs")
        timing = f"api={api_ms}ms pipe={total_ms - int(api_ms)}ms" if isinstance(api_ms, int) else f"total={total_ms}ms"
        if result.get("ok"):
            self.sent += 1
            return SendResult(
                SendOutcome.ACKED,
                timing,
                via=str(result.get("via") or self.id),
                message_id=str(result.get("serverMessageId") or result.get("messageId") or ""),
            )
        detail = str(result.get("error") or "发送失败")
        code = str(result.get("code") or "")
        status = str(result.get("status") or "").lower()
        self.failed += 1
        self.last_error = detail
        if status == "unknown":
            return SendResult(SendOutcome.UNKNOWN, detail, code=code)
        if status == "failed":
            return SendResult(SendOutcome.FAILED, detail, code=code)
        if status == "retryable":
            return SendResult(SendOutcome.RETRYABLE, detail, code=code)
        return SendResult(SendOutcome.UNREACHABLE, detail, code=code)

    def verify(self, delivery: Delivery) -> SendResult:
        return SendResult(SendOutcome.UNREACHABLE, "sidecar 通道不做回读确认")

    def health(self) -> dict:
        proc = self._proc
        return {
            "channel": self.id,
            "account": self.account,
            "started": self.started,
            "ready": self.ready,
            "alive": bool(proc and proc.poll() is None),
            "stale_token": self.stale_token,
            "sent": self.sent,
            "failed": self.failed,
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ 内部
    def _write(self, payload: dict) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("sidecar 未启动")
        with self._lock:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()

    def _next_id(self) -> str:
        with self._lock:
            self._seq += 1
            return f"req-{self._seq}"

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            line = line.strip()
            if line:
                if "connected" in line.lower() or "error" in line.lower():
                    LOG.info("%s: %s", self.id, line[:300])
                else:
                    LOG.debug("%s stderr: %s", self.id, line[:300])
