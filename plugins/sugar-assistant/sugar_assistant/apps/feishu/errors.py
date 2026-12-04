"""飞书应用专属错误码表与跨租户判定。"""
from __future__ import annotations

from ...results import Status, extract_code, register_errors

CROSS_TENANT_CODES = frozenset({"230002", "230027", "230038"})
RETRYABLE_CODES = frozenset({"230020"})

FEISHU_ERRORS: dict[str, tuple[Status, str]] = {
    "230002": ("failed", "机器人不在该会话，改用账户主身份或拉机器人进群"),
    "230013": ("failed", "目标不在应用可用范围，去开发者后台补可用范围"),
    "230020": ("failed", "触发限频，稍后再发"),
    "230027": ("failed", "外部会话受限；跨租户单聊将走浏览器兜底"),
    "230038": ("failed", "跨租户单聊禁止走 API；将走浏览器兜底"),
    "230053": ("failed", "对方已停止接收机器人消息"),
    "230001": ("failed", "参数不合法，检查接收者 ID 与消息类型"),
}

register_errors(FEISHU_ERRORS)


def is_cross_tenant_error(detail: str, code: str = "") -> bool:
    if code in CROSS_TENANT_CODES:
        return True
    text = str(detail or "")
    return any(c in text for c in CROSS_TENANT_CODES)


def is_retryable_error(detail: str, code: str = "") -> bool:
    if code in RETRYABLE_CODES:
        return True
    text = str(detail or "")
    return any(c in text for c in RETRYABLE_CODES)


def parse_code(detail: str) -> str:
    return extract_code(detail)
