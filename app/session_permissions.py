"""Identity-based turn permissions.

权限只绑身份、不绑会话：每次工具调用或控制调用都按"当轮发言者"的身份现算，
会话元数据不再保存 tools / read_only 这类权限项。

四轴（各 1-4 档）：会话控制、工具集、作用域、访问目录。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

OWNER = "owner"
WHITELIST = "whitelist"
PRIVATE = "private"
GROUP = "group"
STRANGER = "stranger"

LEVELS = (OWNER, WHITELIST, PRIVATE, GROUP, STRANGER)

_ALIASES = {
    "owner": OWNER, "host": OWNER, "admin": OWNER, "机主": OWNER,
    "whitelist": WHITELIST, "allow": WHITELIST, "白名单": WHITELIST,
    "private": PRIVATE, "dm": PRIVATE, "small": PRIVATE, "私聊": PRIVATE, "小群": PRIVATE,
    "group": GROUP, "chat": GROUP, "群聊": GROUP,
    "stranger": STRANGER, "guest": STRANGER, "unknown": STRANGER, "陌生": STRANGER,
}


@dataclass(frozen=True)
class Axes:
    control: int
    tools: int
    scope: int
    directory: int

    def as_dict(self) -> dict[str, int]:
        return {"control": self.control, "tools": self.tools, "scope": self.scope, "directory": self.directory}


MATRIX: dict[str, Axes] = {
    OWNER: Axes(4, 4, 4, 4),
    WHITELIST: Axes(3, 3, 3, 3),
    PRIVATE: Axes(3, 3, 2, 2),
    GROUP: Axes(2, 2, 2, 2),
    STRANGER: Axes(1, 1, 1, 1),
}

# 2 档"只读工具"的允许面：只列真正不产生副作用的内置工具。
READ_TOOLS = frozenset({
    "read_file", "ls", "glob", "grep", "web_search", "web_fetch",
    "tool_search", "tool_describe", "show_user", "ask_user",
    "history_context", "scheduled_tasks", "tool_status", "agent_browser_get_context",
})

# 身份序：owner > whitelist > private > group > stranger。工具轴区分不了
# whitelist 与 private（同为 3 档），这类按身份判的工具必须用序比较。
LEVEL_RANK: dict[str, int] = {name: len(LEVELS) - index for index, name in enumerate(LEVELS)}

# 信任面工具：private 及以下（private/group/stranger）不可用，仅机主与白名单可调。
# 它们改的是宿主全局/进程级状态：会话工作目录、重启后端、重载插件代码。
# 定时任务（manage_scheduled_task）按工具轴 3 档 + 控制轴 3 档放行到 private 及以上，
# 其中 private 仅能看见与修改自己工作目录下的定时任务。
TRUSTED_ONLY_TOOLS = frozenset({
    "switch_work_dir", "request_restart", "reload_plugin",
})
TRUSTED_MIN_RANK = LEVEL_RANK[WHITELIST]

# show_user 的展示事件由本机界面消费：本机入口 channel 为空，WebUI/桌面详情栏
# 能渲染。桥接通道（welink/feishu/wechat/qq…）没有渲染它的代码，调用只会拿到
# display_requested，用户端什么也看不到。通道必须显式登记后才放行。
SHOW_USER_CHANNELS: frozenset[str] = frozenset()

# 控制面方法 → 所需"会话控制"档；未列出的方法按 4 档处理（fail closed）。
CONTROL_LEVELS: dict[str, int] = {
    "session.list": 1, "session.get": 1, "session.history": 1, "session.search": 1,
    "session.attach": 1, "session.detach": 1, "session.config.get": 1,
    "session.config.preview": 1, "system.health": 1, "auth.status": 1,
    "tool_catalog.list": 1, "tool_catalog.describe": 1, "operation.get": 1,
    "automation.list": 1, "automation.get": 1, "automation.history": 1, "automation.test": 1,
    "session.send": 2, "session.send_batch": 2, "session.steer": 2,
    "session.steer.cancel": 2, "session.interrupt": 2, "session.notice": 2,
    "session.archive": 2, "operation.cancel": 2,
    "session.create": 3, "session.fork": 3, "session.update": 3, "session.delete": 3,
    "session.prompt.set": 3,
    "session.export": 3, "session.import": 3, "session.continue": 3, "session.recover": 3,
    "automation.create": 3, "automation.update": 3, "automation.pause": 3,
    "automation.resume": 3, "automation.run": 3, "automation.delete": 3,
    "session.config.update": 4, "approval.resolve": 4, "approval.list": 4,
    "device.list": 4, "device.revoke": 4, "audit.list": 4, "operation.wait": 1,
}

_ACTORS: dict[str, dict] = {}
_LOCK = threading.RLock()


def normalize_level(value: object, *, default: str = STRANGER) -> str:
    raw = str(value or "").strip().lower()
    return _ALIASES.get(raw, default)


def axes_for(level: object) -> Axes:
    return MATRIX[normalize_level(level)]


def level_rank(level: object) -> int:
    """身份序位：owner 5、whitelist 4、private 3、group 2、stranger 1。"""
    return LEVEL_RANK[normalize_level(level)]


def trusted_tools_allowed(level: object) -> bool:
    """信任面工具只有机主与白名单可调；private 及以下一律拒绝。"""
    return level_rank(level) >= TRUSTED_MIN_RANK


def describe(level: object) -> dict:
    normalized = normalize_level(level)
    return {"level": normalized, **axes_for(normalized).as_dict()}


def resolve_level(
    *,
    admin: bool = False,
    channel: str = "",
    whitelisted: bool = False,
    whitelisted_group: bool = False,
    group_size: int | None = None,
    direct: bool = False,
) -> str:
    """把一次外来触发折算成用户身份。

    channel 为空表示本机入口（WebUI/桌面壳/本机 CLI/本机扩展），直接落机主。
    群成员数拿不到（None）时按"≥5"处理，不降级为私聊。
    """
    if admin:
        return OWNER
    if not str(channel or "").strip():
        return OWNER
    if whitelisted:
        return WHITELIST
    if whitelisted_group:
        return PRIVATE
    if direct:
        return PRIVATE
    if group_size is not None and int(group_size) < 5:
        return PRIVATE
    return GROUP


def actor_key(*, level: str, subject: str = "", channel: str = "") -> str:
    """同一身份 + 同一主体的连续提问才允许合并成一轮。"""
    return "|".join((normalize_level(level), str(channel or ""), str(subject or "")))


def set_turn_actor(session_id: str, *, level: object, subject: str = "", channel: str = "", label: str = "") -> dict:
    actor = {
        "level": normalize_level(level),
        "subject": str(subject or ""),
        "channel": str(channel or ""),
        "label": str(label or ""),
        "key": actor_key(level=level, subject=subject, channel=channel),
    }
    if str(session_id or "").strip():
        with _LOCK:
            _ACTORS[str(session_id)] = actor
    return actor


def get_turn_actor(session_id: str, *, default: str = OWNER) -> dict:
    """未登记的会话按机主处理：本机 UI 的历史路径没有身份，保持既有行为。"""
    with _LOCK:
        actor = _ACTORS.get(str(session_id or ""))
    if actor:
        return actor
    return {"level": default, "subject": "", "channel": "", "label": "", "key": actor_key(level=default)}


def clear_turn_actor(session_id: str) -> None:
    with _LOCK:
        _ACTORS.pop(str(session_id or ""), None)


def turn_level(session_id: str) -> str:
    return get_turn_actor(session_id)["level"]


def control_level(method: str, params: dict | None = None) -> int:
    """方法所需最低控制档。`session.delete` 的"仅限本人创建"由调用方追加判断。"""
    if method in CONTROL_LEVELS:
        return CONTROL_LEVELS[method]
    return 4


def control_allowed(level: object, method: str) -> bool:
    return axes_for(level).control >= control_level(method)


def tool_allowset(level: object, *, allow: list | None = None, deny: list | None = None) -> frozenset[str] | None:
    """返回允许的工具集合；None 表示不受工具名白名单限制。"""
    axis = axes_for(level).tools
    deny_set = {str(name).strip() for name in (deny or []) if str(name or "").strip()}
    if axis <= 1:
        return frozenset()
    if axis == 2:
        allowed = READ_TOOLS
    elif axis == 3:
        allow_set = frozenset(str(name).strip() for name in (allow or []) if str(name or "").strip())
        if allow_set:
            allowed = allow_set
        else:
            return None
    else:
        return None
    if not trusted_tools_allowed(level):
        allowed = allowed - TRUSTED_ONLY_TOOLS
    return allowed - deny_set


def tool_decision(
    tool_name: str,
    level: object,
    *,
    allow: list | None = None,
    deny: list | None = None,
) -> tuple[bool, str, list[str]]:
    """(是否允许, 规则标识, 当前身份可用工具清单)。清单用于拒绝回执。"""
    name = str(tool_name or "").strip()
    axis = axes_for(level).tools
    allowset = tool_allowset(level, allow=allow, deny=deny)
    deny_set = {str(item).strip() for item in (deny or []) if str(item or "").strip()}
    available = ["*"] if allowset is None else sorted(allowset)
    if name in deny_set:
        return False, "identity.tool_denied.denylist", available
    if name in TRUSTED_ONLY_TOOLS and not trusted_tools_allowed(level):
        return False, "identity.tool_denied.trusted_only", available
    if axis == 2 and _mcp_declared_read(name):
        # MCP 工具给模型的名字是 mcp_<server>_<tool>，与 READ_TOOLS 的裸名
        # 不同层；只读与否以各自 MCP 配置声明的 effect 为准。
        return True, "", available
    if allowset is None:
        return True, "", available
    if name in allowset:
        return True, "", available
    rule = "identity.tool_denied.none" if axis <= 1 else (
        "identity.tool_denied.readonly" if axis == 2 else "identity.tool_denied.allowlist")
    return False, rule, available


def _mcp_declared_read(tool_name: str) -> bool:
    """True only when the MCP contract declares this tool read-only.

    Unknown or write-declaring tools stay denied (fail closed); the import is
    local because agent_mcp pulls in the harness at module load.
    """

    name = str(tool_name or "")
    if not name.startswith("mcp_"):
        return False
    try:
        from agent_mcp import get_tool_contract

        contract = get_tool_contract(name)
    except Exception:
        return False
    return str((contract or {}).get("effect") or "").strip().lower() == "read"


def available_tools(level: object, *, allow: list | None = None, deny: list | None = None) -> list[str]:
    """返回当前身份的可用工具清单；不受工具名限制（档 3 无 allow 或档 4）时返回 ['*']。"""
    allowset = tool_allowset(level, allow=allow, deny=deny)
    if allowset is None:
        return ["*"]
    return sorted(allowset)


def denial_payload(
    tool_name: str,
    level: object,
    rule: str,
    *,
    allow: list | None = None,
    deny: list | None = None,
) -> dict:
    """给模型的拒绝回执：说明谁被拒、还能用什么。"""
    normalized = normalize_level(level)
    available = available_tools(normalized, allow=allow, deny=deny)
    hint = ("该身份无权调用此工具；限制只作用于本轮，下一轮按新的发言者身份重新判定。"
            "需要确认当前可用范围时调用 `tool_status`；如需提权，请让机主把发起者加入白名单或改用本机入口。")
    if rule == "identity.tool_denied.trusted_only":
        hint = ("该工具仅机主与白名单身份可用（private 及以下不可用）；本轮已拒绝，"
                "下一轮按新的发言者身份重新判定。需要时请让机主把发起者加入白名单或改用本机入口。")
    payload = {
        "error": "tool_denied_by_identity",
        "tool": str(tool_name or ""),
        "denied_by": normalized,
        "rule": rule,
        "axes": axes_for(normalized).as_dict(),
        "available_tools": available,
        "unrestricted": available == ["*"],
        "hint": hint,
    }
    if available == ["*"] and not trusted_tools_allowed(normalized):
        payload["restricted_tools"] = sorted(TRUSTED_ONLY_TOOLS)
    return payload
