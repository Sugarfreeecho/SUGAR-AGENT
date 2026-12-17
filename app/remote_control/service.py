"""Shared remote-transport error & dependency contract types.

所有会话控制与审批分发已彻底收敛到 ``session_control.service.SessionControlService``；
本模块仅保留轻量协议异常与依赖容器定义，不再维护第二套控制服务实现。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class RemoteControlError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


@dataclass(frozen=True)
class ControlDependencies:
    session_manager: Any
    astream_events: Callable[..., Any]
    reserve_start: Callable[[str, str], str | None]
    release_start: Callable[[str, str], None]
    is_stream_active: Callable[[str], bool]


__all__ = ["ControlDependencies", "RemoteControlError"]
