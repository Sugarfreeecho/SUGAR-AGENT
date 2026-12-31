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

# 2 档"只读工具"的允许面：只列真正不产生副作用的内置工具（task 对 2 档放行后会在子代理入口自动降级为只读 explore）。
READ_TOOLS = frozenset({
    "read_file", "ls", "glob", "grep", "web_search", "web_fetch",
    "tool_search", "tool_describe", "show_user", "ask_user",
    "history_context", "scheduled_tasks", "tool_status", "agent_browser_get_context",
    "task",
})

# IM 主会话只直接放行「只读工具 + 小Sugar助手插件工具 + 调度/上下文/宿主专属工具」；
# 其余写工具在 IM 主会话执行层拦截，并引导改由后台 generalPurpose 子代理执行。
IM_DELEGATE_PLUGIN_PREFIXES = ("sugar-assistant",)
IM_DELEGATE_CHANNELS = frozenset({"feishu", "wechat", "qq"})
IM_MAIN_SESSION_DIRECT_TOOLS = READ_TOOLS | frozenset({
    "list_dir",
    "activate_skill",
    "context_manage",
    "update_todo",
    "reload_plugin",
    "request_restart",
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


def actor_key(*, level: str, subject: str = "", channel: str = "", sender: str = "", account: str = "") -> str:
    """同一身份 + 同一主体的连续提问才允许合并成一轮。"""
    key = "|".join((normalize_level(level), str(channel or ""), str(subject or "")))
    if account:
        key += "|account=" + account
    return f"{key}|{sender}" if sender else key


def set_turn_actor(
    session_id: str,
    *,
    level: object,
    subject: str = "",
    channel: str = "",
    label: str = "",
    sender: str = "",
    account: str = "",
    is_subagent: bool = False,
) -> dict:
    actor = {
        "level": normalize_level(level),
        "subject": str(subject or ""),
        "channel": str(channel or ""),
        "label": str(label or ""),
        "is_subagent": bool(is_subagent),
        "key": actor_key(level=level, subject=subject, channel=channel, sender=sender, account=account),
    }
    if sender:
        actor["sender"] = str(sender)
    if account:
        actor["account"] = str(account)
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
    return {
        "level": default,
        "subject": "",
        "channel": "",
        "label": "",
        "is_subagent": False,
        "key": actor_key(level=default),
    }


def clear_turn_actor(session_id: str) -> None:
    with _LOCK:
        _ACTORS.pop(str(session_id or ""), None)


def turn_level(session_id: str) -> str:
    return get_turn_actor(session_id)["level"]


def shared_im_subject(subject: object) -> bool:
    """Bridge-owned conversations and Feishu chats do not identify a human."""
    value = str(subject or "")
    return value in {"sugar:sugar-assistant:owner", "sugar-assistant:owner"} or value.startswith("feishu-chat:")


def subagent_actor_snapshot(actor: object) -> dict[str, str] | None:
    """Only persist explicit, canonical identities. A missing record is never owner."""
    if not isinstance(actor, dict) or actor.get("level") not in LEVELS:
        return None
    for name in ("subject", "channel", "sender", "account"):
        if name in actor and not isinstance(actor[name], str):
            return None
    if shared_im_subject(actor.get("subject")):
        sender = actor.get("sender", "")
        if not sender.strip():
            return None
        channel = actor.get("channel", "")
        if channel.startswith("sugar-assistant:") and (
            not sender.startswith(channel.split(":", 1)[1] + ":") or not sender.partition(":")[2].strip()
        ):
            return None
    return {
        "level": actor["level"],
        "subject": str(actor.get("subject") or ""),
        "channel": str(actor.get("channel") or ""),
        "label": str(actor.get("label") or ""),
        **({"sender": str(actor["sender"])} if actor.get("sender") else {}),
        **({"account": str(actor["account"])} if actor.get("account") else {}),
    }


def turn_identity(actor: object) -> tuple[str, str, str, str, str] | None:
    """A shared IM subject may have many senders. Display labels are not identity."""
    fields = subagent_actor_snapshot(actor)
    if not fields:
        return None
    return fields["level"], fields["channel"], fields["subject"], fields.get("sender", ""), fields.get("account", "")


def same_subagent_actor(left: object, right: object) -> bool:
    key = turn_identity(left)
    return key is not None and key == turn_identity(right)


def same_schedule_origin(owner: str, stored: dict, caller: dict) -> bool:
    """Compare both the member and its original source authorization on replays."""
    actor = stored.get("actor")
    shared = shared_im_subject(owner)
    if not (shared or actor or caller.get("actor")):
        # Desktop and service schedules use their normal principal/scope checks.
        return True
    return (
        owner == stored.get("id") == caller.get("id")
        and same_subagent_actor(actor, caller.get("actor"))
        and (not shared or actor.get("subject") == owner)
        and stored.get("source_ancestors", []) == caller.get("source_ancestors", [])
    )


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


def is_im_delegate_channel(channel: object) -> bool:
    """判断通道是否属于启用「主会话只读/插件工具 + 写任务委派后台子代理」策略的 IM 通道。"""
    raw = str(channel or "").strip().lower()
    if not raw:
        return False
    if raw in IM_DELEGATE_CHANNELS or raw in IM_DELEGATE_PLUGIN_PREFIXES:
        return True
    if ":" in raw:
        prefix, sub = raw.split(":", 1)
        if prefix in IM_DELEGATE_PLUGIN_PREFIXES or sub in IM_DELEGATE_CHANNELS:
            return True
    return False


def _is_sugar_assistant_mcp_tool(tool_name: str) -> bool:
    name = str(tool_name or "").strip()
    if not name.startswith("mcp_"):
        return False
    try:
        from agent_mcp import get_tool_plugin_id

        return get_tool_plugin_id(name).lower() in IM_DELEGATE_PLUGIN_PREFIXES
    except Exception:
        return False


def im_main_session_tool_allowed(tool_name: str) -> bool:
    """IM 主会话是否允许直接执行该工具（仅限只读工具、小Sugar插件工具及调度/主会话专属工具）。"""
    name = str(tool_name or "").strip()
    if not name:
        return False
    if name in IM_MAIN_SESSION_DIRECT_TOOLS:
        return True
    if _is_sugar_assistant_mcp_tool(name):
        return True
    if _mcp_declared_read(name):
        return True
    return False


def im_main_session_delegation_guidance(tool_name: str) -> str:
    """IM 主会话拦截写工具时返回给模型的明确引导文案（不暗示永久禁用）。"""
    return (
        f"请通过 task 后台委派本次 `{tool_name}` 操作，完成后系统会自动通知。"
        "已知同一目标的子代理 ID 时直接用 action=\"resume\" 和补充 prompt，运行中追加，空闲时继续。"
        "需要查找时用 action=\"status\" 按 query 查询目标或资源，带上 resume 指定的 ID 可查看进度或结果。"
        "独立任务用 action=\"start\"，填写简短的 description，"
        "选择 subagent_type=\"generalPurpose\" 和 run_in_background=true。"
        "在 prompt 中说明目标、路径、约束、验收标准及附件。"
    )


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
