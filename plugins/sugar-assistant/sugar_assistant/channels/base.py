"""Adapter / App 协议：每家 IM 实现核心 5 方法 + 能力表 + 可选应用钩子。

Core 不允许出现 `if channel == "feishu"` 或 `if channel == "wechat"`；
所有平台差异必须通过 `capabilities` 与下述可选钩子表达。
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Protocol

from ..models import Capabilities, Delivery, Inbound, SendResult

InboundSink = Callable[[Inbound], Awaitable[None]]


class ChannelAdapter(Protocol):
    id: str
    capabilities: Capabilities

    async def start(self, sink: InboundSink) -> None: ...
    async def stop(self) -> None: ...
    def send(self, delivery: Delivery) -> SendResult: ...
    def verify(self, delivery: Delivery) -> SendResult: ...
    def health(self) -> dict: ...


class ChannelAppBase:
    """应用级基类：为可选钩子提供安全默认实现，新 IM 接入时按需覆盖。"""

    id: str = ""
    capabilities: Capabilities = Capabilities()

    def normalize_account(self, account: str) -> str:
        """归一化会话映射中的 account 键（如飞书将 bot/user 归并到 default）。"""
        return account or "default"

    def assistant_display_name(self) -> str:
        """助手在本平台的界面显示名（用于 1.1 会话命名）；空则回退全局默认。"""
        return ""

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        """新会话首轮可选拉取平台最近历史（正序文本）；不支持则返回空串。"""
        return ""

    def classify_error(self, detail: str) -> tuple[str, str]:
        """将平台错误原文归一为 (sent|unknown|failed, 建议)。"""
        from ..results import classify

        return classify(detail)

    def sanitize_outbound(self, text: str, *, kind: str = "final") -> str:
        """出站净化（12.5/12.6）：按平台规则转义或剥离不可见字符。"""
        return text

    def react(self, chat_id: str, message_id: str, phase: str) -> bool:
        """标签回执（7.1）：phase 为 'received' 或 'done'；不支持时返回 False。"""
        return False

    def download_attachment(self, message_id: str, file_key: str, *, kind: str = "file",
                            file_name: str = "", target_dir: str = "") -> str:
        """按需下载附件到指定目录（15.1/15.4）；返回本地路径，不支持则抛错。"""
        raise NotImplementedError(f"[{self.id}] 不支持按需下载附件")

    def resolve_mentions(self, chat_id: str, text: str, mentions: list[dict[str, Any]] | None = None) -> str:
        """被 @ 人画像补全（5.4/5.5）：仅查当前群成员；不支持则原样返回。"""
        return text

    def sender_profile(self, user_id: str, *, chat_id: str = "") -> dict[str, Any]:
        """发送者画像补全（5.1）：不支持或无权限时返回空字典，绝不编造。"""
        return {}

    def config_warnings(self) -> list[str]:
        """应用级配置与通道健康告警。"""
        return []


class AdapterError(RuntimeError):
    """通道层错误：带上通道名，便于 Core 直接写进审计。"""

    def __init__(self, channel: str, message: str) -> None:
        super().__init__(f"[{channel}] {message}")
        self.channel = channel
