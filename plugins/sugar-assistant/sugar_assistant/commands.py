"""通用命令层：与 5 档 4 轴的第 1 轴（会话控制 1～4 档）完全统一（9.4），支持群内 @ 前缀剥离（9.5）及按档位/通道动态过滤 /help。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .levels import OWNER, axes_for

CommandKind = Literal["reply", "new", "use", "stop", "whoami", "list", "models", "model",
                      "dir", "history", "identity", "rename", "delete", "help"]


@dataclass(frozen=True)
class CommandSpec:
    kind: CommandKind
    usage: str
    summary: str
    tier: int
    aliases: tuple[str, ...] = ()
    channels: frozenset[str] = frozenset()  # 空 = 全通道可用；非空 = 仅列出的通道可用
    hidden: bool = False


# 9.4 直接复用第 1 轴（会话控制 1～4 档），不再另设平行命令档位：
#   1 = 基础只读（stranger 及以上：/help /whoami）
#   2 = 常规对话（private/group 及以上：/new /stop /history /list /use；其中 /list 与 /use 额外受第 4 轴目录权限约束）
#   3 = 白名单控制（whitelist 及以上：/model /models /rename）
#   4 = 全部会话控制（owner：/dir /identity /delete）
COMMAND_SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("new", "/new [标题]", "开一个新对话", tier=2),
    CommandSpec("list", "/list", "列出当前目录权限范围内可访问的对话", tier=2),
    CommandSpec("use", "/use N", "切到第 N 个（数字来自 /list，受目录权限约束）", tier=2, aliases=("switch",)),
    CommandSpec("whoami", "/whoami", "看自己的身份与角色", tier=1, aliases=("me",)),
    CommandSpec("stop", "/stop", "中止当前这一轮", tier=2, aliases=("cancel", "interrupt")),
    CommandSpec("history", "/history [N]", "看最近 N 条消息", tier=2, aliases=("hist",)),
    CommandSpec("model", "/model [序号|id]", "看/切模型", tier=3),
    CommandSpec("models", "/models", "列出可用模型", tier=3, hidden=True),
    CommandSpec("dir", "/dir [路径]", "看/切工作目录（账户主）", tier=4),
    CommandSpec("identity", "/identity [bot|user]", "看/切发送身份（账户主）", tier=4, aliases=("id",), channels=frozenset({"feishu"})),
    CommandSpec("rename", "/rename 名称", "给当前会话改名", tier=3, aliases=("title",)),
    CommandSpec("delete", "/delete", "删除当前会话绑定（需二次确认，账户主）", tier=4, aliases=("del", "drop")),
    CommandSpec("help", "/help", "看这份说明", tier=1),
)

_SPEC_BY_KIND: dict[str, CommandSpec] = {spec.kind: spec for spec in COMMAND_SPECS}

COMMAND_TIERS: dict[str, int] = {spec.kind: spec.tier for spec in COMMAND_SPECS}

TIER_LABELS = {
    1: "基础只读",
    2: "常规对话",
    3: "白名单及以上",
    4: "账户主",
}

# 9.5 剥离群聊开头的一个或多个 @xxx（支持 `@助手 /help` 和 `@助手/help`）
_LEADING_AT = re.compile(r"^(?:@[^\s/／]+[\s\u2005\u00a0]*)+")


def command_supports_channel(kind: str, channel: str = "") -> bool:
    """判断命令是否适用于指定通道；未限定通道或未传通道名时返回 True。"""
    spec = _SPEC_BY_KIND.get(kind)
    if spec is None or not spec.channels:
        return True
    ch = str(channel or "").strip().lower()
    if not ch:
        return True
    return ch in spec.channels


def render_help(*, tier: int = 4, channel: str = "") -> str:
    """按发送者的会话控制档位与所在通道动态生成 /help，绝不向低档位或不支持通道暴露高档/专属命令。"""
    lines: list[str] = []
    for spec in COMMAND_SPECS:
        if spec.hidden:
            continue
        if spec.tier > tier:
            continue
        if not command_supports_channel(spec.kind, channel):
            continue
        lines.append(f"{spec.usage}　{spec.summary}")
    return "\n".join(lines)


HELP = render_help(tier=4, channel="")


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
