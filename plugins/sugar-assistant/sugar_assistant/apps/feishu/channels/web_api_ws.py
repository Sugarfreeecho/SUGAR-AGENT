"""飞书通道 3（Web API）实时 WebSocket 入站监听（wss://msg-frontier.feishu.cn/ws/v2）。

彻底替代通道 2（lark-cli 轮询），基于登录 Cookie + frontier_ticket 直连飞书前端长连接：
  * 实时收消息：CMD_PUSH_MESSAGES(6) + CMD_PUSH_SID(6000) + 自动 ACK(1) + 30s 心跳(4)
  * 自回环与防双回：过滤已发送 msg_id、过滤机器人消息、过滤非指令的本人发信、跳过已由通道 1 接管的优选会话
  * 附件与引用：图片自动经 internal-api-lark-file 下载（供视觉读图），普通文件按需登记元数据，引用回复自动拉取原消息摘要
"""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import logging
import time
import urllib.parse
import zlib
from collections import deque
from typing import Any, Callable

from ....channels.base import InboundSink
from ....models import Attachment, ChannelId, ConversationRef, Inbound, Principal
from . import web_api

LOG = logging.getLogger("sugar_assistant.feishu.web_api_ws")

WS_URL = "wss://msg-frontier.feishu.cn/ws/v2"
CMD_ACK = 1
CMD_HEARTBEAT = 4
CMD_PUSH_MESSAGES = 6
CMD_PUSH_SID = 6000


def _wrap_frame(packet_bytes: bytes) -> bytes:
    """将 Packet 包装进 WS Frame（seqid/logid/service=1/method=1/headers/payloadType='pb'/payload）。"""
    sec = int(time.time())
    ms = str(int(time.time() * 1000))
    header_entry = web_api._str(1, "x-request-time") + web_api._str(2, ms)
    return (
        web_api._int(1, sec)
        + web_api._int(2, sec)
        + web_api._int(3, 1)
        + web_api._int(4, 1)
        + web_api._msg(5, header_entry)
        + web_api._str(7, "pb")
        + web_api._bytes(8, packet_bytes)
    )


def _packet_ack(sid: str) -> bytes:
    pkt = web_api._str(1, sid) + web_api._int(2, 1) + web_api._int(3, CMD_ACK) + web_api._bytes(5, b"\x08\x00")
    return _wrap_frame(pkt)


def _packet_heartbeat() -> bytes:
    pkt = web_api._int(2, 1) + web_api._int(3, CMD_HEARTBEAT)
    return _wrap_frame(pkt)


def parse_ws_frame(raw: bytes) -> tuple[str, int, bytes, list[str]]:
    """解析服务端 WS 帧，返回 (sid, cmd, payload_bytes, compacted_sids)。"""
    ff = web_api.parse_pb(raw)
    encoding = web_api.pb_str(ff, 6).lower()
    payload = web_api.pb_bytes(ff, 8)
    if not payload or encoding == "json":
        return "", 0, b"", []
    if encoding == "gzip" or (not encoding and payload[:2] == b"\x1f\x8b"):
        payload = gzip.decompress(payload)
    elif encoding in {"deflate", "zlib"}:
        payload = zlib.decompress(payload)
    pf = web_api.parse_pb(payload)
    sid = web_api.pb_str(pf, 1)
    cmd = web_api.pb_int(pf, 3)
    body = web_api.pb_bytes(pf, 5)
    compacted = [str(x) for x in (pf.get(13) or []) if x]
    return sid, cmd, body, compacted


def decode_push_messages(payload: bytes) -> list[dict[str, Any]]:
    """解码 PushMessagesRequest（field 1: messages map, field 9: messagesAtMe map）。"""
    if not payload:
        return []
    pmr = web_api.parse_pb(payload)
    at_me_ids: set[str] = set()
    for entry_b in pmr.get(9) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = web_api.parse_pb(entry_b)
        k = web_api.pb_str(ef, 1)
        v = web_api.pb_int(ef, 2, 0)
        if k and v:
            at_me_ids.add(k)
    messages: list[dict[str, Any]] = []
    for entry_b in pmr.get(1) or []:
        if not isinstance(entry_b, bytes):
            continue
        ef = web_api.parse_pb(entry_b)
        map_key = web_api.pb_str(ef, 1)
        mb = web_api.pb_bytes(ef, 2)
        if not mb:
            continue
        item = web_api.decode_message_entity(mb, at_me=(map_key in at_me_ids))
        if item.get("msg_id") in at_me_ids:
            item["at_me"] = True
        if item.get("msg_id") and item.get("chat_id"):
            messages.append(item)
    return messages


class FeishuWebApiListener:
    """通道 3（Feishu Web API）实时 WebSocket 监听客户端。"""

    def __init__(
        self,
        *,
        web_config_loader: Callable[[], dict[str, Any]],
        skip_chats_getter: Callable[[], set[str]] | None = None,
    ) -> None:
        self._load_config = web_config_loader
        self._skip_chats_getter = skip_chats_getter
        self._sink: InboundSink | None = None
        self._task: asyncio.Task | None = None
        self._stop_event: asyncio.Event | None = None
        self._seen_order: deque[str] = deque()
        self._seen_set: set[str] = set()
        self._last_msg_by_chat: dict[str, str] = {}

        # 健康指标
        self.alive: bool = False
        self.state: str = "idle"
        self.user_id: str = ""
        self.user_name: str = ""
        self.received: int = 0
        self.reconnects: int = 0
        self.connected_at: float = 0.0
        self.last_error: str = ""

    def last_message_id(self, chat_id: str) -> str:
        return self._last_msg_by_chat.get(str(chat_id), "")

    def health(self) -> dict[str, Any]:
        return {
            "ws_alive": self.alive,
            "ws_state": self.state,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "received": self.received,
            "reconnects": self.reconnects,
            "connected_at": int(self.connected_at) if self.connected_at else 0,
            "last_error": self.last_error,
        }

    async def start(self, sink: InboundSink) -> None:
        if self._task is not None and not self._task.done():
            return
        self._sink = sink
        self._stop_event = asyncio.Event()
        self.state = "starting"
        self.last_error = ""
        # 后台异步拉取用户信息与初始会话列表（不阻塞启动）
        self._task = asyncio.create_task(self._run_loop(), name="feishu-webapi-ws")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self.alive = False
        self.state = "stopped"

    def _mark_seen(self, msg_id: str) -> bool:
        if not msg_id or msg_id in self._seen_set:
            return False
        self._seen_set.add(msg_id)
        self._seen_order.append(msg_id)
        while len(self._seen_order) > 2000:
            old = self._seen_order.popleft()
            self._seen_set.discard(old)
        return True

    def _build_ws_url(self, cfg: dict[str, Any]) -> str:
        ticket, did = web_api.get_ticket(cfg)
        app_key, _ = web_api.fetch_app_meta(cfg)
        if not app_key or not did:
            raise RuntimeError("webapi ws: 缺少 appKey 或 passport_web_did")
        access_key = hashlib.md5(f"2{app_key}{did}f8a69f1719916z".encode("utf-8")).hexdigest()
        params = {
            "accept_encoding": "gzip",
            "sdk_version": "7.72.8",
            "version_code": "7.72.8",
            "type": "sdk_main",
            "platform": "",
            "terminal_type": "2",
            "device_model": "",
            "lark_version": "7.72.0",
            "net_status": "5",
            "lark_env": "online",
            "request_id": web_api._rid(),
            "aid": "1",
            "fpid": "2",
            "device_id": did,
            "access_key": access_key,
            "ticket": ticket,
        }
        return f"{WS_URL}?{urllib.parse.urlencode(params)}"

    async def _run_loop(self) -> None:
        import websockets

        backoff = 2.0
        while self._stop_event is not None and not self._stop_event.is_set():
            cfg = self._load_config()
            try:
                self.state = "connecting"
                user = await asyncio.to_thread(web_api.get_web_user, cfg, force=not bool(self.user_id))
                self.user_id = user.get("id") or self.user_id
                self.user_name = user.get("name") or self.user_name
                if not self.user_id:
                    raise RuntimeError("webapi: 无法获取当前登录 user_id（Cookie 可能已过期），拒绝启动监听防自回环")
                # 预热会话列表缓存（自动同步 openChatId / 名称）
                await asyncio.to_thread(web_api.discover_chats, cfg, count=40)
                ws_url = await asyncio.to_thread(self._build_ws_url, cfg)

                async with websockets.connect(ws_url, open_timeout=15, ping_interval=None) as ws:
                    self.alive = True
                    self.state = "connected"
                    self.connected_at = time.time()
                    self.last_error = ""
                    backoff = 2.0
                    LOG.info("飞书通道 3 WebSocket 已连接（user=%s %s）", self.user_name or "?", self.user_id)
                    hb_task = asyncio.create_task(self._heartbeat_loop(ws))
                    try:
                        async for raw in ws:
                            if self._stop_event.is_set():
                                break
                            if not isinstance(raw, (bytes, bytearray)):
                                continue
                            await self._on_raw_frame(ws, bytes(raw), cfg)
                    finally:
                        hb_task.cancel()
                        try:
                            await hb_task
                        except (asyncio.CancelledError, Exception):
                            pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self.alive = False
                self.state = "reconnecting"
                self.last_error = str(exc)[:240]
                self.reconnects += 1
                LOG.warning("飞书通道 3 WebSocket 断开/异常（%.0fs 后重连）：%s", backoff, exc)
            else:
                self.alive = False
                self.state = "reconnecting"
                self.reconnects += 1

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except asyncio.TimeoutError:
                backoff = min(30.0, backoff * 1.8)

        self.alive = False
        self.state = "stopped"

    async def _heartbeat_loop(self, ws) -> None:
        while True:
            await asyncio.sleep(30)
            await ws.send(_packet_heartbeat())

    async def _on_raw_frame(self, ws, raw: bytes, cfg: dict[str, Any]) -> None:
        try:
            sid, cmd, body, compacted = parse_ws_frame(raw)
        except Exception as exc:
            LOG.debug("通道 3 忽略异常 WS 帧：%s", exc)
            return
        if sid:
            try:
                await ws.send(_packet_ack(sid))
            except Exception:
                pass
        if cmd == CMD_PUSH_MESSAGES and body:
            for item in decode_push_messages(body):
                asyncio.create_task(self._dispatch_message(item, cfg))
        elif cmd == CMD_PUSH_SID:
            sids = list(dict.fromkeys(s for s in (sid, *compacted) if s))
            if sids:
                asyncio.create_task(self._pull_and_dispatch_sids(sids, cfg))

    async def _pull_and_dispatch_sids(self, sids: list[str], cfg: dict[str, Any]) -> None:
        packets = await asyncio.to_thread(web_api.pull_packets_by_sids, sids, cfg)
        for cmd, body in packets:
            if cmd == CMD_PUSH_MESSAGES and body:
                for item in decode_push_messages(body):
                    await self._dispatch_message(item, cfg)

    async def _dispatch_message(self, item: dict[str, Any], cfg: dict[str, Any]) -> None:
        if self._sink is None:
            return
        msg_id = str(item.get("msg_id") or "").strip()
        chat_id = str(item.get("chat_id") or "").strip()
        from_id = str(item.get("from_id") or "").strip()
        if not msg_id or not chat_id or not from_id:
            return
        if item.get("deleted") or int(item.get("msg_type") or 0) == 6:
            return
        if web_api.is_outbound_echo(chat_id, str(item.get("text") or ""), msg_id) or not self._mark_seen(msg_id):
            return

        # 优选通道 1 接管的会话不重复处理
        if callable(self._skip_chats_getter):
            try:
                if chat_id in (self._skip_chats_getter() or set()):
                    return
            except Exception:
                pass

        # 查发送者信息（区分人 vs 机器人，防止 bot↔user 死循环）
        chatters = await asyncio.to_thread(web_api.pull_chatters_by_ids, [from_id], cfg)
        chatter = chatters.get(from_id) or {}
        if chatter.get("is_bot") or int(item.get("from_type") or 0) == 2:
            return

        chat_info = await asyncio.to_thread(web_api.pull_chat_info, chat_id, cfg)
        is_group = bool(item.get("is_group") or chat_info.get("kind") == "group")
        is_self_sender = bool(self.user_id and from_id == self.user_id)
        is_self_note = (not is_group) and int(chat_info.get("member_count") or 0) == 1
        text = str(item.get("text") or "").strip()

        # 本人发出的普通消息默认不触发回复（除 / 指令或"和自己"的备忘会话外）
        if is_self_sender and not is_self_note and not text.startswith("/"):
            return

        # 群聊 @ 检测与结构化 mentions 补全（绝不扣掉 @别人）
        at_user_ids = [str(x) for x in (item.get("at_user_ids") or [])]
        bot_mentioned = bool(item.get("at_me") or (self.user_id and self.user_id in at_user_ids))
        is_mention_all = ("@所有人" in text) or ("@_all" in text)
        mentions_list: list[dict[str, Any]] = []
        if is_group and at_user_ids:
            try:
                at_chatters = await asyncio.to_thread(web_api.pull_chatters_by_ids, at_user_ids, cfg)
            except Exception:
                at_chatters = {}
            for uid in at_user_ids:
                ch_info = at_chatters.get(uid) or {}
                mname = str(ch_info.get("name") or "").strip()
                mentions_list.append({
                    "id": uid,
                    "open_id": uid,
                    "name": mname,
                    "is_bot": bool(ch_info.get("is_bot") or (self.user_id and uid == self.user_id)),
                })

        # 登记附件元数据（由 Core 在准入通过后对触发消息的 <30MB 图片/文件自动下载，非触发消息不浪费带宽）
        attachments: list[Attachment] = []
        for att in item.get("attachments") or []:
            kind = str(att.get("kind") or "file")
            fkey = str(att.get("file_key") or "")
            fname = str(att.get("name") or f"{msg_id}.{kind}")
            size = int(att.get("size") or 0)
            attachments.append(
                Attachment(
                    kind=kind,
                    path="",
                    name=fname,
                    file_key=fkey,
                    message_id=msg_id,
                    size=size,
                    downloaded=False,
                )
            )

        if not text and not attachments:
            return

        # 引用回复摘要、发出人、发出时间与引用附件元数据
        quoted_text = ""
        quoted_sender = ""
        quoted_sender_id = ""
        quoted_time = ""
        quoted_attachments: list[dict[str, Any]] = []
        parent_id = str(item.get("parent_id") or item.get("root_id") or "").strip()
        if parent_id and parent_id != "0" and parent_id != msg_id:
            try:
                parents = await asyncio.to_thread(web_api.pull_messages_by_ids, [parent_id], cfg)
                if parents:
                    p = parents[0]
                    ptxt = str(p.get("text") or "").strip()
                    p_from = str(p.get("from_id") or "").strip()
                    p_from_type = int(p.get("from_type") or 0)
                    p_ctime = int(p.get("create_time") or 0)
                    quoted_sender_id = p_from
                    if p_ctime > 0:
                        quoted_time = str(p_ctime)
                    if p_from_type == 2:
                        quoted_sender = "助手"
                    elif p_from:
                        try:
                            p_chatters = await asyncio.to_thread(web_api.pull_chatters_by_ids, [p_from], cfg)
                            p_ch = p_chatters.get(p_from) or {}
                            if p_ch.get("is_bot"):
                                quoted_sender = "助手"
                            else:
                                quoted_sender = str(p_ch.get("name") or p_from[-6:])
                        except Exception:
                            quoted_sender = p_from[-6:]
                    p_atts = list(p.get("attachments") or [])
                    att_hints: list[str] = []
                    for pa in p_atts:
                        pk = str(pa.get("kind") or "file")
                        pfk = str(pa.get("file_key") or "")
                        pfn = str(pa.get("name") or "")
                        psz = int(pa.get("size") or 0)
                        if pfk:
                            quoted_attachments.append({
                                "kind": pk,
                                "file_key": pfk,
                                "name": pfn or f"{parent_id}.{pk}",
                                "message_id": parent_id,
                                "size": psz,
                            })
                            if pk == "image":
                                att_hints.append(f"[图片:{pfk}]")
                            else:
                                att_hints.append(f"[文件:{pfn or pfk}，file_key={pfk}]")
                    parts = [x for x in (ptxt[:300], " ".join(att_hints)) if x]
                    if parts:
                        quoted_text = "\n".join(parts)
            except Exception:
                pass

        sender_name = str(chatter.get("name") or from_id[-6:])
        chat_name = str(chat_info.get("name") or (sender_name if not is_group else ""))
        self._last_msg_by_chat[chat_id] = msg_id
        self.received += 1

        inbound = Inbound(
            channel=ChannelId("feishu", "user"),
            conversation=ConversationRef(
                chat_id=chat_id,
                kind="group" if is_group else "p2p",
                thread_id=str(item.get("thread_id") or ""),
            ),
            sender=Principal("feishu", from_id, display=sender_name),
            message_id=msg_id,
            text=text,
            attachments=attachments,
            reply_to=parent_id if (parent_id and parent_id != "0") else "",
            quoted_text=quoted_text,
            quoted_sender=quoted_sender,
            quoted_time=quoted_time,
            mentions=mentions_list,
            is_mention_all=is_mention_all,
            raw={
                "via": "web_api_ws",
                "chatName": chat_name,
                "quotedText": quoted_text,
                "quotedSender": quoted_sender,
                "quotedSenderId": quoted_sender_id,
                "quotedTime": quoted_time,
                "quotedAttachments": quoted_attachments,
                "botMentioned": True if not is_group else bot_mentioned,
                "messageType": item.get("msg_type_name") or "text",
                "self": is_self_sender,
                "openChatId": chat_info.get("open_chat_id") or "",
            },
        )
        try:
            await self._sink(inbound)
        except Exception as exc:
            LOG.exception("通道 3 投递入站消息失败：%s", exc)
