"""通用命令层：沿用当前命令集，补齐三档权限分级（9.4）与群内 @ 前缀剥离（9.5）。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

CommandKind = Literal["reply", "new", "use", "stop", "whoami", "list", "models", "model",
                      "dir", "history", "identity", "rename", "help"]

# 9.4 命令三档权限：
#   1 = 公开（白名单以下可用）
#   2 = 白名单（仅操作当前自己会话）
#   3 = 最高档（账户主 / 跨会话 / 改工作目录 / 切身份）
COMMAND_TIERS: dict[str, int] = {
    "help": 1,
    "whoami": 1,
    "new": 2,
    "stop": 2,
    "history": 2,
    "models": 2,
    "model": 2,
    "rename": 2,
    "list": 3,
    "use": 3,
    "dir": 3,
    "identity": 3,
}

TIER_LABELS = {1: "公开", 2: "白名单", 3: "账户主（最高档）"}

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
    return COMMAND_TIERS.get(kind, 3)


def actor_command_tier(level: str, *, is_owner: bool = False) -> int:
    if is_owner or level == "owner":
        return 3
    if level == "whitelist":
        return 2
    return 1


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
    return Command("help")
