"""会话映射：把「哪个对话」映到「宿主里的哪个 session」。

五条硬规则（合并 v2 1.2 / 1.3 / 1.5 / 16.4）：
  1. 主键用 `channel:account:chat[:thread]`，不用标题、不用人名；
  2. 会话本体在宿主，这里只存映射 —— 删掉映射不会丢对话；
  3. 权限按当轮身份现算，绝不写进会话配置；
  4. 工作区目录名按对象 ID 生成（永不因改名新建目录），老会话下次活跃自动升级；
  5. 出站目标白名单以本映射表为准（防未绑定目标泄露文件/消息）。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

# 会话归属固定为插件自身：身份切换不改变归属，否则宿主判 another identity 而重建会话
OWNER_SUBJECT = "sugar-assistant:owner"

from .models import Inbound
from .storage import JsonStore

_SAFE_DIR_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class HostPort(Protocol):
    """宿主能力的唯一入口；测试里可以整体替换。"""

    def create_session(self, *, title: str, subject: str = "", system_prompt: str = "",
                       shared: bool = False, work_dir: str = "", model_profile_id: str = "") -> str: ...
    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> None: ...
    def rename_session(self, session_id: str, title: str) -> None: ...
    def list_sessions(self) -> list[dict]: ...
    def interrupt(self, session_id: str) -> None: ...


@dataclass
class Binding:
    key: str
    session_id: str
    title: str
    principal: str
    created_at: float
    last_used: float
    kind: str = "p2p"
    chat_name: str = ""
    work_dir: str = ""
    history_seen_ids: list[str] = field(default_factory=list)
    history_last_ts: int = 0
    history_initialized: bool = False

    def to_json(self) -> dict:
        data = {
            "session_id": self.session_id,
            "title": self.title,
            "principal": self.principal,
            "created_at": self.created_at,
            "last_used": self.last_used,
            "kind": self.kind,
            "chat_name": self.chat_name,
            "work_dir": self.work_dir,
        }
        if self.history_initialized or self.history_seen_ids or self.history_last_ts:
            data["history_seen_ids"] = list(self.history_seen_ids[-200:])
            data["history_last_ts"] = int(self.history_last_ts or 0)
            data["history_initialized"] = bool(self.history_initialized)
        return data


def workspace_dir_for(base_dir: str, inbound: Inbound) -> str:
    """1.2 工作区名用对象 ID，不用显示名（改名不产生新目录）。"""
    if not base_dir:
        return ""
    raw_id = inbound.conversation.chat_id or inbound.sender.user_id or "default"
    safe = _SAFE_DIR_RE.sub("_", f"{inbound.channel.channel}_{raw_id}").strip("_")[:80] or "default"
    return os.path.join(base_dir, safe)


class SessionMap:
    def __init__(
        self,
        store: JsonStore,
        host: HostPort,
        *,
        scope: str = "chat",
        account_normalizer: Callable[[str, str], str] | None = None,
    ) -> None:
        self._store = store
        self._host = host
        self.scope = scope if scope in {"chat", "thread", "user"} else "chat"
        self._normalize_account = account_normalizer
        self.defaults: dict = {}

    # ------------------------------------------------------------------ 键
    def key_for(self, inbound: Inbound) -> str:
        channel = inbound.channel.channel
        account = inbound.channel.account
        if self._normalize_account is not None:
            account = self._normalize_account(channel, account)
        base = f"{channel}:{account}"
        if self.scope == "user":
            return f"{base}:user:{inbound.sender.user_id}"
        if self.scope == "thread" and inbound.conversation.thread_id:
            return f"{base}:{inbound.conversation.chat_id}#{inbound.conversation.thread_id}"
        return f"{base}:{inbound.conversation.chat_id}"

    # ------------------------------------------------------------------ 读
    def get(self, key: str) -> Binding | None:
        raw = (self._store.read().get("sessions") or {}).get(key)
        if not isinstance(raw, dict) or not raw.get("session_id"):
            return None
        return Binding(
            key=key,
            session_id=str(raw["session_id"]),
            title=str(raw.get("title") or ""),
            principal=str(raw.get("principal") or ""),
            created_at=float(raw.get("created_at") or 0),
            last_used=float(raw.get("last_used") or 0),
            kind=str(raw.get("kind") or "p2p"),
            chat_name=str(raw.get("chat_name") or ""),
            work_dir=str(raw.get("work_dir") or ""),
            history_seen_ids=[str(x) for x in (raw.get("history_seen_ids") or []) if str(x).strip()][-200:],
            history_last_ts=int(raw.get("history_last_ts") or 0),
            history_initialized=bool(raw.get("history_initialized") or False),
        )

    def session_for_conversation(self, key: str) -> str | None:
        binding = self.get(key)
        return binding.session_id if binding else None

    def find_by_chat(self, chat_id: str, *, channel: str = "") -> "Binding | None":
        for key in (self._store.read().get("sessions") or {}):
            text = str(key)
            if channel and not text.startswith(f"{channel}:"):
                continue
            if text.endswith(f":{chat_id}") or f":{chat_id}#" in text:
                return self.get(text)
        return None

    def is_bound_target(self, channel: str, chat_id: str) -> bool:
        """16.4 出站目标白名单：仅允许向曾建立绑定的目标发消息/文件。"""
        if not chat_id:
            return False
        return self.find_by_chat(chat_id, channel=channel) is not None

    def conversations_for_session(self, session_id: str) -> list[str]:
        sessions = self._store.read().get("sessions") or {}
        return [key for key, raw in sessions.items() if isinstance(raw, dict) and raw.get("session_id") == session_id]

    def kind_of(self, key: str) -> str:
        binding = self.get(key)
        return binding.kind if binding else ""

    def current_conversation(self, session_id: str) -> str | None:
        keys = self.conversations_for_session(session_id)
        if not keys:
            return None
        return max(keys, key=lambda k: self.get(k).last_used if self.get(k) else 0)

    def resolve_work_dir(self, inbound: Inbound) -> str:
        workspace = self.defaults.get("workspace") or {}
        if workspace.get("mode") != "manual":
            return ""
        base = str(workspace.get("path") or "").strip()
        if not base:
            return ""
        if workspace.get("per_chat"):
            target = workspace_dir_for(base, inbound)
            try:
                os.makedirs(target, exist_ok=True)
            except OSError:
                pass
            return target
        return base

    # ------------------------------------------------------------------ 写
    def resolve(self, inbound: Inbound, *, title: str, system_prompt: str = "") -> tuple[Binding, bool]:
        """返回 (绑定, 是否新建)。"""
        key = self.key_for(inbound)
        existing = self.get(key)
        now = time.time()
        desired_dir = self.resolve_work_dir(inbound)
        if existing is not None:
            if not self._host_session_alive(existing.session_id):
                binding = self._create(key, title or existing.title, inbound, now, system_prompt, work_dir=desired_dir)
                return binding, True
            name = _chat_name(inbound)
            new_title = existing.title
            new_dir = existing.work_dir
            # 1.3 改名不新开会话，只更新显示名
            if title and title != existing.title:
                new_title = title
                rename = getattr(self._host, "rename_session", None)
                if callable(rename):
                    try:
                        rename(existing.session_id, title)
                    except Exception:
                        pass
            # 1.5 老会话按新规则自动升级工作区目录（空闲时）
            if desired_dir and desired_dir != existing.work_dir:
                call = getattr(self._host, "call", None)
                if callable(call):
                    try:
                        call("session.update", {"session_id": existing.session_id, "work_dir": desired_dir})
                        new_dir = desired_dir
                    except Exception:
                        pass
            if (name and name != existing.chat_name) or new_title != existing.title or new_dir != existing.work_dir:
                self._write(key, Binding(existing.key, existing.session_id, new_title,
                                         existing.principal, existing.created_at, now,
                                         existing.kind, name or existing.chat_name, new_dir,
                                         history_seen_ids=list(existing.history_seen_ids),
                                         history_last_ts=existing.history_last_ts,
                                         history_initialized=existing.history_initialized))
                existing = self.get(key) or existing
            self._touch(key, now)
            return existing, False
        binding = self._create(key, title, inbound, now, system_prompt, work_dir=desired_dir)
        return binding, True

    def bind(self, key: str, session_id: str, *, title: str, principal: str,
             kind: str = "p2p", chat_name: str = "", work_dir: str = "") -> Binding:
        now = time.time()
        binding = Binding(key, session_id, title, principal, now, now, kind=kind, chat_name=chat_name, work_dir=work_dir)
        self._write(key, binding)
        return binding

    def drop(self, key: str) -> None:
        def mutate(data):
            sessions = data.setdefault("sessions", {})
            sessions.pop(key, None)
            return data

        self._store.update(mutate)

    def update_history_cursor(
        self,
        key: str,
        *,
        seen_ids: list[str],
        last_ts: int,
        initialized: bool = True,
    ) -> None:
        """持久化群聊历史注入去重游标（按会话独立，/new 与 /clear 重绑后会自然重置）。"""
        capped = [str(x) for x in seen_ids if str(x).strip()][-200:]

        def mutate(data):
            raw = (data.get("sessions") or {}).get(key)
            if isinstance(raw, dict):
                raw["history_seen_ids"] = capped
                raw["history_last_ts"] = int(last_ts or 0)
                raw["history_initialized"] = bool(initialized)
            return data

        self._store.update(mutate)

    # ------------------------------------------------------------------ 内部
    def _create(self, key: str, title: str, inbound: Inbound, now: float,
                system_prompt: str = "", *, work_dir: str = "") -> Binding:
        resolved_title = (title or inbound.text or "新对话").strip()[:48] or "新对话"
        model = self.defaults.get("model") or {}
        session_id = self._host.create_session(
            title=resolved_title,
            subject=OWNER_SUBJECT,
            system_prompt=system_prompt,
            shared=inbound.conversation.kind == "group",
            work_dir=work_dir,
            model_profile_id=str(model.get("profile_id") or "") if model.get("mode") == "manual" else "",
        )
        binding = Binding(key, session_id, resolved_title, inbound.sender.key(), now, now,
                          inbound.conversation.kind, _chat_name(inbound), work_dir)
        self._write(key, binding)
        return binding

    def _write(self, key: str, binding: Binding) -> None:
        def mutate(data):
            data.setdefault("sessions", {})[key] = binding.to_json()
            return data

        self._store.update(mutate)

    def _touch(self, key: str, now: float) -> None:
        def mutate(data):
            raw = (data.get("sessions") or {}).get(key)
            if isinstance(raw, dict):
                raw["last_used"] = now
            return data

        self._store.update(mutate)

    def _host_session_alive(self, session_id: str) -> bool:
        try:
            sessions = self._host.list_sessions()
        except Exception:
            return True
        if not sessions:
            return True
        for item in sessions:
            if str(item.get("session_id") or item.get("id") or "") == session_id:
                return True
        return False


def _chat_name(inbound: Inbound) -> str:
    raw = inbound.raw
    if isinstance(raw, dict):
        return str(raw.get("chatName") or "")[:60]
    return ""
