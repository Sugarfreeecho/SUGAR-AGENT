"""配置：一个文件管多通道；密钥只从环境变量读，不进配置文件。

权限不在这里配：身份四轴由 `levels.py` 按当轮身份现算，
配置里只有"谁算白名单/白名单群/群触发策略"这类判定证据。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

SECRET_MARKERS = ("secret", "token", "password", "apikey", "api_key")
OWNER_LABELS = frozenset({"机主", "owner", "admin", "主人", "账户主"})


@dataclass
class ChannelConfig:
    name: str
    enabled: bool = False
    bot_enabled: bool = True
    account: str = "default"
    quota: str = "none"
    allow: list[str] = field(default_factory=list)            # 白名单个人（UID / open_id）
    allow_groups: list[str] = field(default_factory=list)     # 白名单群（全员三档 private，高权限以高为准）
    group_members: dict[str, int] = field(default_factory=dict)  # 已知群人数；未知则不填
    # v2 群聊触发策略（3.1 / 3.1.1）
    group_trigger: str = "at"                                 # at | all | off
    allow_mention_all: bool = False                           # @所有人 默认不回复
    approval_allow: list[str] = field(default_factory=list)   # 审批白名单（8.3.2）

    def to_json(self) -> dict:
        return {
            "enabled": self.enabled,
            "bot_enabled": self.bot_enabled,
            "account": self.account,
            "quota": self.quota,
            "allow": list(self.allow),
            "allow_groups": list(self.allow_groups),
            "group_members": dict(self.group_members),
            "group_trigger": self.group_trigger,
            "allow_mention_all": self.allow_mention_all,
            "approval_allow": list(self.approval_allow),
        }


@dataclass
class Config:
    enabled: bool = True
    session_scope: str = "chat"
    assistant_name: str = ""                                  # 可覆盖默认助手显示名（1.1）
    push_intermediate: bool = True                            # 实时对话是否推送中途回复（默认开启；后台补推不受此项影响始终只发终态）
    max_private_progress: int = 0                             # 私聊中途回复条数上限（0 表示不限制）
    max_group_progress: int = 2                               # 群聊中途回复条数上限（默认 ≤2；0 表示不限制）
    attachment_merge_window_ms: int = 10_000                  # 纯附件合并等待窗（毫秒，默认 10 秒；0 = 仅走常规 0.4s 窗）
    auto_reply_attachments: bool = True                       # 纯附件超时后是否自动触发回复（False = 先攒着，等用户发文字一起处理）
    turn_budget_sec: float = 120.0                            # IM 单轮时间预算（秒，默认 120s；0 = 不限）
    turn_max_tool_calls: int = 20                             # IM 单轮工具调用次数预算（默认 20 次；0 = 不限）
    channels: dict[str, ChannelConfig] = field(default_factory=dict)
    principals: dict[str, str] = field(default_factory=dict)  # principal key → 备注（如 机主）
    delivery: dict = field(default_factory=lambda: {"max_attempts": 3, "backoff": [0.5, 2.0, 8.0], "readback": True})
    # 新会话默认值：workspace / model 各自可跟随宿主或手动指定（per_chat=True 按对象 ID 建子目录）
    defaults: dict = field(default_factory=lambda: {
        "workspace": {"mode": "host", "path": "", "per_chat": False},
        "model": {"mode": "host", "profile_id": ""},
    })

    # ------------------------------------------------------------------ 载入
    @classmethod
    def load(cls, path: str | os.PathLike[str] | None = None) -> "Config":
        paths.migrate_legacy()
        target = Path(path) if path else Path(paths.config_path())
        raw: dict = {}
        if target.exists():
            with open(target, "r", encoding="utf-8-sig") as fh:
                raw = json.load(fh)
            _reject_secrets(raw, str(target))
        channels = {}
        for name, item in (raw.get("channels") or {}).items():
            if isinstance(item, dict):
                trigger = str(item.get("group_trigger") or "at").strip().lower()
                if trigger not in {"at", "all", "off"}:
                    trigger = "at"
                channels[str(name)] = ChannelConfig(
                    name=str(name),
                    enabled=bool(item.get("enabled", False)),
                    bot_enabled=bool(item.get("bot_enabled", True)),
                    account=str(item.get("account") or "default"),
                    quota=str(item.get("quota") or "none"),
                    allow=[str(x) for x in (item.get("allow") or [])],
                    allow_groups=[str(x) for x in (item.get("allow_groups") or [])],
                    group_members={str(k): int(v) for k, v in (item.get("group_members") or {}).items()},
                    group_trigger=trigger,
                    allow_mention_all=bool(item.get("allow_mention_all", False)),
                    approval_allow=[str(x) for x in (item.get("approval_allow") or [])],
                )
        raw_defaults = raw.get("defaults") or {}
        ws_defaults = {"mode": "host", "path": "", "per_chat": False, **(raw_defaults.get("workspace") or {})}
        model_defaults = {"mode": "host", "profile_id": "", **(raw_defaults.get("model") or {})}
        return cls(
            enabled=bool(raw.get("enabled", True)),
            session_scope=str(raw.get("session_scope") or "chat"),
            assistant_name=str(raw.get("assistant_name") or "").strip(),
            push_intermediate=bool(raw.get("push_intermediate", True)),
            max_private_progress=max(0, int(raw.get("max_private_progress", 0) or 0)),
            max_group_progress=max(0, int(raw.get("max_group_progress", 2) if raw.get("max_group_progress") is not None else 2)),
            attachment_merge_window_ms=max(
                0,
                min(
                    3_600_000,
                    int(raw.get("attachment_merge_window_ms", 10_000) if raw.get("attachment_merge_window_ms") is not None else 10_000),
                ),
            ),
            auto_reply_attachments=bool(raw.get("auto_reply_attachments", True)),
            turn_budget_sec=max(
                0.0,
                float(raw.get("turn_budget_sec", 120.0) if raw.get("turn_budget_sec") is not None else 120.0),
            ),
            turn_max_tool_calls=max(
                0,
                int(raw.get("turn_max_tool_calls", 20) if raw.get("turn_max_tool_calls") is not None else 20),
            ),
            channels=channels,
            principals=dict(raw.get("principals") or {}),
            delivery={**{"max_attempts": 3, "backoff": [0.5, 2.0, 8.0], "readback": True}, **(raw.get("delivery") or {})},
            defaults={"workspace": ws_defaults, "model": model_defaults},
        )

    # ------------------------------------------------------------------ 查询
    def enabled_channels(self) -> set[str]:
        return {name for name, cfg in self.channels.items() if cfg.enabled}

    def allowed_principals(self) -> set[str]:
        """白名单个人：`channel:user_id` 与裸 user_id 两种写法都认；机主（Bot 主人 / User 账号）天然具备白名单权限。"""
        keys: set[str] = set(self.owner_principals())
        for name, cfg in self.channels.items():
            for entry in cfg.allow:
                keys.add(entry)
                if ":" not in entry:
                    keys.add(f"{name}:{entry}")
        return keys

    def owner_principals(self) -> set[str]:
        """账户主/机主标识集合（用于命令最高档与审批判定）。"""
        owners: set[str] = set()
        for key, label in (self.principals or {}).items():
            if str(label or "").strip().lower() in OWNER_LABELS:
                owners.add(str(key))
                if ":" in str(key):
                    owners.add(str(key).split(":", 1)[1])
        return owners

    def approval_principals(self) -> set[str]:
        """审批白名单（三级：环境变量 -> 通道配置 -> 机主兜底，8.3.2）。"""
        keys: set[str] = set(self.owner_principals())
        env_raw = os.getenv("SUGAR_APPROVAL_ALLOW", "").strip()
        if env_raw:
            for item in env_raw.replace("，", ",").split(","):
                val = item.strip()
                if val:
                    keys.add(val)
        for name, cfg in self.channels.items():
            for entry in cfg.approval_allow:
                keys.add(entry)
                if ":" not in entry:
                    keys.add(f"{name}:{entry}")
        return keys

    def allowed_groups(self) -> set[str]:
        groups: set[str] = set()
        for cfg in self.channels.values():
            groups.update(cfg.allow_groups)
        return groups

    def group_members(self) -> dict[str, int]:
        members: dict[str, int] = {}
        for cfg in self.channels.values():
            members.update(cfg.group_members)
        return members


def _reject_secrets(raw: dict, path: str) -> None:
    """配置文件里出现明文密钥就直接拒绝启动：这类错误一旦提交进仓库就收不回来。"""

    def walk(node, trail: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lower = str(key).lower()
                if any(marker in lower for marker in SECRET_MARKERS) and isinstance(value, str) and value.strip():
                    raise ValueError(f"{path}: 字段 {trail}/{key} 看起来是明文密钥；请改为环境变量（见 README）")
                walk(value, f"{trail}/{key}")
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{trail}[{index}]")

    walk(raw, "")
