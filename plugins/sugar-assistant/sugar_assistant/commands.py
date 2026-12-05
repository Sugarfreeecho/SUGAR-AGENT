"""通用命令层：与 5 档 4 轴的第 1 轴（会话控制 1～4 档）完全统一（9.4），支持群内 @ 前缀剥离（9.5）。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .levels import OWNER, axes_for

CommandKind = Literal["reply", "new", "use", "stop", "whoami", "list", "models", "model",
                      "dir", "history", "identity", "rename", "delete", "help"]

# 9.4 直接复用第 1 轴（会话控制 1～4 档），不再另设平行命令档位：
#   1 = 基础只读（stranger 及以上：/help /whoami）
#   2 = 常规对话（private/group 及以上：/new /stop /history）
#   3 = 白名单控制（whitelist 及以上：/model /models /rename）
#   4 = 全部会话控制（owner：/list /use /dir /identity /delete）
COMMAND_TIERS: dict[str, int] = {
    "help": 1,
    "whoami": 1,
    "new": 2,
    "stop": 2,
    "history": 2,
    "models": 3,
    "model": 3,
    "rename": 3,
    "list": 4,
    "use": 4,
    "dir": 4,
    "identity": 4,
    "delete": 4,
}

TIER_LABELS = {
    1: "基础只读",
    2: "常规对话",
    3: "白名单及以上",
    4: "账户主",
}

# 9.5 剥离群聊开头的一个或多个 @xxx（支持 `@助手 /help` 和 `@助手/help`）
_LEADING_AT = re.compile(r"^(?:@[^\s/／]+[\s\u2005\u00a0]*)+")

HELP = (
    "/new [标题]　开一个新对话\n"
    "/list　列出最近的对话（账户主）\n"
    "/use N　切到第 N 个（账户主）\n"
    "/whoami　看自己的身份与角色\n"
    "/stop　中止当前这一轮\n"
    "/history [N]　看最近 N 条消息\n"
    "/model [序号|id]　看/切模型\n"
    "/dir [路径]　看/切工作目录（账户主）\n"
    "/identity [bot|user]　看/切发送身份（账户主）\n"
    "/rename 名称　给当前会话改名\n"
    "/delete　删除当前会话绑定（需二次确认，账户主）\n"
    "/help　看这份说明"
)


@dataclass(frozen=True)
class Command:
    kind: CommandKind
    arg: str = ""


def strip_leading_mentions(text: str) -> str:
    """剥离消息开头的一个或多个 @xxx（只用于命令/卡片判定，不改动正文）。"""
    raw = (text or "").strip()
    if raw.startswith("@"):
        raw = _LEADING_AT.sub("", raw).strip()
    return raw


def command_tier(kind: str) -> int:
    return COMMAND_TIERS.get(kind, 4)


def actor_command_tier(level: str, *, is_owner: bool = False) -> int:
    """直接返回 5 档 4 轴第 1 轴（会话控制 1～4 档）。"""
    effective = OWNER if is_owner else level
    return axes_for(effective).control


def parse_command(text: str) -> Command | None:
    # 9.5 先剥群聊开头的 @助手，再归一全角斜杠与前导句号
    raw = strip_leading_mentions(text).replace("／", "/")
    if raw.startswith("。"):
        raw = raw[1:].lstrip()
    if not raw.startswith("/"):
        return None
    head, _, rest = raw.partition(" ")
    name = head[1:].strip().lower()
    rest = rest.strip()
    if name in {"help", ""}:
        return Command("help")
    if name == "new":
        return Command("new", rest)
    if name == "list":
        return Command("list")
    if name in {"use", "switch"}:
        return Command("use", rest)
    if name in {"stop", "cancel", "interrupt"}:
        return Command("stop")
    if name in {"whoami", "me"}:
        return Command("whoami")
    if name == "models":
        return Command("models")
    if name == "model":
        return Command("model", rest)
    if name == "dir":
        return Command("dir", rest)
    if name in {"history", "hist"}:
        return Command("history", rest)
    if name in {"identity", "id"}:
        return Command("identity", rest)
    if name in {"rename", "title"}:
        return Command("rename", rest)
    if name in {"delete", "del", "drop"}:
        return Command("delete", rest)
    return Command("help")
