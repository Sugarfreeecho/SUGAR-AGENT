"""统一消息模型：进站 Inbound、出站 Delivery、附件 Attachment、通道能力表。"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal

ChatKind = Literal["p2p", "group"]
DeliveryKind = Literal["progress", "final", "approval", "error", "prompt", "ack", "status"]


@dataclass(frozen=True)
class ChannelId:
    """通道 + 账号。同一家 IM 可以并存多个 bot。"""

    channel: str
    account: str = "default"

    def __str__(self) -> str:
        return f"{self.channel}:{self.account}"


@dataclass(frozen=True)
class ConversationRef:
    chat_id: str
    kind: ChatKind = "p2p"
    thread_id: str | None = None

    def key(self) -> str:
        return f"{self.chat_id}#{self.thread_id}" if self.thread_id else self.chat_id


@dataclass(frozen=True)
class Principal:
    channel: str
    user_id: str
    display: str = ""

    def key(self) -> str:
        return f"{self.channel}:{self.user_id}"


@dataclass
class Attachment:
    kind: Literal["image", "file", "voice", "video", "sticker"]
    path: str = ""
    size: int = 0
    name: str = ""
    file_key: str = ""
    message_id: str = ""
    downloaded: bool = False
    mime: str = ""
    url: str = ""
    transcript: str = ""
    duration_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "kind": self.kind,
            "path": self.path,
            "size": self.size,
            "name": self.name,
            "fileKey": self.file_key,
            "messageId": self.message_id,
            "downloaded": self.downloaded,
            "mime": self.mime,
            "url": self.url,
        }
        if self.transcript:
            wire["transcript"] = self.transcript
        if self.duration_ms:
            wire["durationMs"] = self.duration_ms
        return wire


@dataclass
class Inbound:
    channel: ChannelId
    conversation: ConversationRef
    sender: Principal
    message_id: str
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: str | None = None
    received_at: float = field(default_factory=time.time)
    raw: Any = None
    # v2 扩展元数据（均有默认值，兼容旧调用）
    quoted_text: str = ""
    quoted_sender: str = ""
    quoted_time: str = ""
    mentions: list[dict[str, Any]] = field(default_factory=list)
    is_mention_all: bool = False
    sender_meta: dict[str, Any] = field(default_factory=dict)
    merged_message_ids: list[str] = field(default_factory=list)
    source: str = "im"

    def dedupe_key(self) -> str:
        """幂等键：同一通道同一条消息必须落在这里，重投递也只会得到同一个 op。"""
        return f"{self.channel.channel}:{self.channel.account}:{self.message_id}"


class SendOutcome(str, Enum):
    ACKED = "acked"            # 平台明确确认成功
    READBACK = "readback"      # 只读回查确认成功
    RETRYABLE = "retryable"    # 瞬时失败，可安全退避重试
    FAILED = "failed"          # 确定失败（业务/权限/参数），绝不重试
    UNKNOWN = "unknown"        # 状态未知（超时/已点发送未回查到），绝不重试
    UNREACHABLE = "unreachable"  # 兼容旧语义：可试满 max_attempts 后判不可达


@dataclass
class SendResult:
    outcome: SendOutcome = SendOutcome.ACKED
    detail: str = ""
    code: str = ""
    via: str = ""
    message_id: str = ""


@dataclass(frozen=True)
class Capabilities:
    """通道能力表。Core 只根据它降级，不允许写 if channel == "wechat"。"""

    text: bool = True
    markdown: bool = False
    media_in: frozenset[str] = frozenset()
    media_out: frozenset[str] = frozenset()
    threads: bool = False
    mentions: bool = False
    buttons: bool = False
    cards: bool = False
    reactions: bool = False
    typing: bool = False
    streaming: bool = False
    edit_message: bool = False
    proactive: bool = True
    group: bool = False
    max_reply_chars: int = 3000
    quota: Literal["none", "window10", "rate"] = "none"


@dataclass
class Delivery:
    id: str
    channel: ChannelId
    conversation: ConversationRef
    kind: DeliveryKind = "final"
    text: str = ""
    attachments: list[Attachment] = field(default_factory=list)
    reply_to: str | None = None
    idempotency_key: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    attempts: int = 0
    status: str = "queued"  # queued | acked | readback | failed | unknown | unreachable
    last_error: str = ""
    error_code: str = ""
    via: str = ""
    message_id: str = ""
