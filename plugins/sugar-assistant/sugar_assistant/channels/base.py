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


CHANNEL_DISPLAY_NAMES: dict[str, str] = {
    "feishu": "飞书",
    "wechat": "微信",
    "qq": "QQ",
}


class ChannelAppBase:
    """应用级基类：为可选钩子提供安全默认实现，新 IM 接入时按需覆盖。"""

    id: str = ""
    capabilities: Capabilities = Capabilities()

    def channel_display_name(self) -> str:
        """通道在会话命名中的显示名（如 飞书 / 微信 / QQ）；未覆写时按通道 ID 映射或回退原 ID。"""
        raw = str(self.id or "").strip()
        return CHANNEL_DISPLAY_NAMES.get(raw.lower(), raw)

    def normalize_account(self, account: str) -> str:
        """归一化会话映射中的 account 键（如飞书将 bot/user 归并到 default）。"""
        return account or "default"

    def assistant_display_name(self, *, account: str = "") -> str:
        """身份在本平台的显示名（用于 1.1 会话命名）：account='user' 取操作账号真实姓名，否则取机器人/助手显示名；空则回退全局默认。"""
        return ""

    def normalize_peer_name(self, name: str) -> str:
        """将平台回退占位名（如未生效国际化的默认账号名）归一为真实显示名；不支持则原样返回。"""
        return name

    def fetch_recent_history(self, chat_id: str, limit: int = 20) -> str:
        """群聊拉取平台最近历史（正序文本）；不支持则返回空串。"""
        return ""

    def fetch_recent_history_items(self, chat_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """群聊拉取结构化最近历史（含 id/ts/sender/is_self/line，用于去重与增量注入）；不支持则返回空列表。"""
        return []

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

    def set_typing(self, chat_id: str, typing: bool, *, peer_id: str = "") -> bool:
        """输入中状态（可选钩子）：不支持时返回 False。"""
        return False

    def download_attachment(self, message_id: str, file_key: str, *, kind: str = "file",
                            file_name: str = "", target_dir: str = "", chat_id: str = "",
                            max_bytes: int = 0) -> str:
        """按需下载附件到指定目录（15.1/15.4）；返回本地路径，不支持则抛错。"""
        raise NotImplementedError(f"[{self.id}] 不支持按需下载附件")

    def transcribe_voice(self, audio_path: str) -> dict[str, Any]:
        """语音转文字（可选钩子）：返回 {'ok': True, 'text': '...'} 或 {'ok': False, 'error': '...'}。"""
        return {"ok": False, "error": f"[{self.id}] 暂不支持自动语音转文字"}

    def resolve_mentions(self, chat_id: str, text: str, mentions: list[dict[str, Any]] | None = None) -> str:
        """被 @ 人画像补全（5.4/5.5）：仅查当前群成员；不支持则原样返回。"""
        return text

    def sender_profile(self, user_id: str, *, chat_id: str = "") -> dict[str, Any]:
        """发送者画像补全（5.1）：不支持或无权限时返回空字典，绝不编造。"""
        return {}

    def config_warnings(self) -> list[str]:
        """应用级配置与通道健康告警。"""
        return []

    def app_system_prompt(self, *, account: str = "", kind: str = "p2p") -> str:
        """应用级 + 通道级 System Prompt 片段（严格区分应用能力与通道身份/约束）。"""
        return ""


class AdapterError(RuntimeError):
    """通道层错误：带上通道名，便于 Core 直接写进审计。"""

    def __init__(self, channel: str, message: str) -> None:
        super().__init__(f"[{channel}] {message}")
        self.channel = channel
