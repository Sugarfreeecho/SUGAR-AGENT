"""宿主桥：唯一与 SugarAgent 耦合的文件。

对齐的是 `app/session_control/service.py`：
    async execute(principal, method, params, *, idempotency_key="") -> (result, replayed)
    subscribe(session_id, replay_recent=False) -> async iterator[dict]

支持：
    session.create / session.send / session.update / session.list / session.get
    session.history / session.interrupt / session.config.get / session.config.update
    approval.resolve / human_interaction (进程内单例)
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any

from ..levels import turn_actor


class HostBridgeError(RuntimeError):
    pass


def _device_principal():
    try:
        from remote_control.store import DevicePrincipal  # type: ignore

        return DevicePrincipal(
            device_id="sugar-assistant",
            name="Sugar Assistant",
            scopes=frozenset({"read", "write", "approvals"}),
            credential_kind="plugin",
        )
    except Exception:
        return _FallbackPrincipal()


class _FallbackPrincipal:
    device_id = "sugar-assistant"
    name = "Sugar Assistant"
    scopes = frozenset({"read", "write", "approvals"})
    credential_kind = "plugin"


class SugarAgentHost:
    """同步门面 + 异步内核。"""

    def __init__(self, service: Any, *, principal: Any = None, timeout: float = 30.0,
                 resolve_question: Any = None, service_factory: Any = None) -> None:
        self._service = service
        self.principal = principal or _device_principal()
        self.timeout = timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._principals: dict[str, Any] = {}
        self._resolve_question = resolve_question
        self._service_factory = service_factory
        self._persona_overrides: dict[str, str] = {}

    def principal_for(self, subject: str) -> Any:
        key = str(subject or "").strip()
        if key.startswith("sugar:"):
            key = key[len("sugar:"):]
        if not key:
            return self.principal
        cached = self._principals.get(key)
        if cached is not None:
            return cached
        try:
            from remote_control.store import DevicePrincipal  # type: ignore

            principal = DevicePrincipal(
                device_id=f"sugar:{key}",
                name=f"Sugar Assistant · {key}",
                scopes=frozenset({"read", "write", "approvals"}),
                credential_kind="plugin",
            )
        except Exception:
            principal = self.principal
        self._principals[key] = principal
        return principal

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # ------------------------------------------------------------------ 异步桥
    def _await(self, coro):
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self._loop is None or running is self._loop):
            coro.close()
            raise HostBridgeError(
                "在事件循环线程里同步调用宿主桥会死锁；请用 await host.<method>_async(...) 或放到线程里"
            )
        if self._loop is not None and self._loop.is_running():
            return asyncio.run_coroutine_threadsafe(coro, self._loop).result(self.timeout)
        return asyncio.run(coro)

    async def _execute(self, method: str, params: dict, *, idempotency_key: str = "", principal: Any = None) -> dict:
        if self._service_factory is not None:
            try:
                self._service = self._service_factory()
            except Exception:
                pass
        if not hasattr(self._service, "execute"):
            raise HostBridgeError("宿主会话控制服务不可用（缺少 execute）")

        async def call(service):
            value = service.execute(principal or self.principal, method, params,
                                    idempotency_key=idempotency_key)
            if hasattr(value, "__await__"):
                value = await value
            return value

        try:
            result = await call(self._service)
        except Exception as exc:
            text = str(exc).lower()
            if self._service_factory and ("revoked" in text or "unregistered runtime source" in text):
                self._service = self._service_factory()
                result = await call(self._service)
            else:
                raise
        if isinstance(result, tuple) and len(result) >= 1:
            result = result[0]
        return result or {}

    # ------------------------------------------------------------------ 端口
    def create_session(self, *, title: str, subject: str = "", system_prompt: str = "",
                       shared: bool = False, work_dir: str = "", model_profile_id: str = "") -> str:
        params: dict[str, Any] = {"name": title or "新对话"}
        if shared:
            params["shared"] = True
        if work_dir:
            params["work_dir"] = work_dir
        if model_profile_id:
            params["model_profile_id"] = model_profile_id
        if subject:
            params["_subject"] = getattr(self.principal_for(subject), "device_id", subject)
        if system_prompt:
            params["runtime_config"] = {"system_prompt": {"mode": "append", "text": system_prompt}}
        result = self._await(self._execute("session.create", params,
                                           idempotency_key=f"sugar-create:{uuid.uuid4().hex[:8]}",
                                           principal=self.principal_for(subject)))
        session_id = str(result.get("session_id") or result.get("id") or "")
        if not session_id:
            raise HostBridgeError(f"session.create 没有返回 session_id：{result}")
        return session_id

    def update_system_prompt(self, session_id: str, system_prompt: str) -> bool:
        """6.2 人设热更新：优先调 session.config.update；若插件无该 scope，则记录并在下一轮 session.send 经 runtime_override 下发。"""
        self._persona_overrides[session_id] = str(system_prompt or "")
        try:
            current = self.call("session.config.get", {"session_id": session_id})
            revision = current.get("revision")
            cfg = dict(current.get("config") or {})
            new_sp = {"mode": "append", "text": system_prompt} if system_prompt else None
            if new_sp:
                cfg["system_prompt"] = new_sp
            else:
                cfg.pop("system_prompt", None)
            if revision is not None:
                self.call("session.config.update", {
                    "session_id": session_id,
                    "config": cfg,
                    "expected_revision": revision,
                })
                self._persona_overrides.pop(session_id, None)
                return True
        except Exception:
            pass
        return True

    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> str:
        params: dict[str, Any] = {
            "session_id": session_id,
            "message": text,
            "mode": "queue",
            "_run_source": "im",
        }
        override_prompt = self._persona_overrides.get(session_id)
        if override_prompt:
            params["runtime_override"] = {
                "system_prompt": {"mode": "append", "text": f"[最新人设配置，以下设定优先于此前人设]\n{override_prompt}"}
            }
        if actor:
            params.update(actor)
        subject = str((actor or {}).get("_subject") or "")
        principal = self.principal_for(subject)
        if subject:
            params["_subject"] = getattr(principal, "device_id", subject)
        try:
            result = self._await(self._execute("session.send", params, idempotency_key=op_id,
                                               principal=principal))
        except Exception as exc:
            msg = str(exc)
            if "mode must be append or interrupt" not in msg and "Runtime overrides require queue mode" not in msg:
                raise
            params.pop("runtime_override", None)
            params["mode"] = "append"
            result = self._await(self._execute("session.send", params, idempotency_key=op_id + ":append",
                                               principal=principal))
        return str(result.get("run_id") or "")

    def rename_session(self, session_id: str, title: str) -> None:
        try:
            self._await(self._execute(
                "session.update",
                {"session_id": session_id, "name": title},
                idempotency_key=f"rename:{session_id}:{uuid.uuid4().hex[:8]}",
            ))
        except Exception:
            pass

    def list_sessions(self) -> list[dict]:
        result = self._await(self._execute("session.list", {}))
        items = result.get("sessions") or result.get("items") or []
        return [item for item in items if isinstance(item, dict)]

    def interrupt(self, session_id: str) -> None:
        self._await(self._execute(
            "session.interrupt",
            {"session_id": session_id},
            idempotency_key=f"interrupt:{session_id}:{uuid.uuid4().hex[:8]}",
        ))

    def call(self, method: str, params: dict, *, idempotency_key: str = "") -> dict:
        key = str(idempotency_key or "").strip()
        if not key and method in {
            "session.create", "session.update", "session.send",
            "session.config.update", "session.interrupt", "approval.resolve",
        }:
            key = f"sugar:{method}:{uuid.uuid4().hex[:8]}"
        return self._await(self._execute(method, params, idempotency_key=key))

    def session_state(self, session_id: str) -> dict:
        try:
            result = self.call("session.get", {"session_id": session_id, "include_runtime": True})
            return dict(result.get("session") or {})
        except Exception:
            return {}

    def list_pending_questions(self, session_id: str) -> list[dict]:
        try:
            from human_interaction import get_human_interaction_service  # type: ignore

            return list(get_human_interaction_service().list(session_id, status="pending") or [])
        except Exception:
            return []

    def list_pending_approvals(self, session_id: str) -> list[dict]:
        try:
            from human_interaction import get_human_interaction_service  # type: ignore

            return list(get_human_interaction_service().list(session_id, kind="approval", status="pending") or [])
        except Exception:
            return []

    def cancel_prompt(self, prompt, *, reason: str = "cancelled") -> bool:
        if getattr(prompt, "kind", "") == "approval":
            try:
                self.resolve_prompt(prompt, {"decision": "deny"})
                return True
            except Exception:
                return False
        try:
            from human_interaction import get_human_interaction_service  # type: ignore

            get_human_interaction_service().cancel(
                prompt.session_id,
                prompt.id,
                kind="question",
                reason=reason,
            )
            return True
        except Exception:
            return False

    def resolve_prompt(self, prompt, payload) -> None:
        if prompt.kind == "approval":
            params: dict[str, Any] = {
                "session_id": prompt.session_id,
                "approval_id": prompt.id,
                "approve": payload.get("decision") == "approve",
            }
            if payload.get("scope") == "session":
                params["always"] = True
            self._await(self._execute("approval.resolve", params))
            return
        resolver = self._resolve_question
        if resolver is None:
            try:
                from human_interaction import get_human_interaction_service  # type: ignore

                resolver = get_human_interaction_service().resolve_question
            except Exception as exc:
                raise HostBridgeError(f"宿主缺少 human_interaction：{exc}") from exc
        try:
            resolver(prompt.session_id, prompt.id, payload.get("answers") or [])
        except Exception as exc:
            raise HostBridgeError(f"提交回答失败：{exc}") from exc

    # ------------------------------------------------------------------ 订阅
    def subscribe(self, session_id: str, *, replay_recent: bool = False):
        return self._service.subscribe(session_id, replay_recent=replay_recent)


def actor_for(level: str, *, subject: str, channel: str) -> dict:
    return turn_actor(level, subject=subject, channel=channel)
