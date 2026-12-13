"""宿主桥：唯一与 SugarAgent 耦合的文件。

对齐的是 `app/session_control/service.py`：
    async execute(principal, method, params, *, idempotency_key="") -> (result, replayed)
    subscribe(session_id, replay_recent=False) -> async iterator[dict]

支持：
    session.create / session.send / session.update / session.list / session.get
    session.history / session.interrupt / session.config.get / session.prompt.set / session.config.update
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
        self._prompt_writeback_errors: dict[str, str] = {}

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

    def pop_prompt_writeback_error(self, session_id: str) -> str:
        return self._prompt_writeback_errors.pop(session_id, "")

    def update_system_prompt(self, session_id: str, system_prompt: str) -> bool:
        """6.2 人设热更新：优先调窄接口 session.prompt.set；若宿主不支持或写回失败则返回 False，并缓存一次性 runtime_override 供下一轮 session.send 下发。"""
        text = str(system_prompt or "")
        if text:
            self._persona_overrides[session_id] = text
        else:
            self._persona_overrides.pop(session_id, None)
        self._prompt_writeback_errors.pop(session_id, None)
        try:
            current = self.call("session.config.get", {"session_id": session_id})
            revision = current.get("revision")
            if revision is None:
                self._prompt_writeback_errors[session_id] = "session.config.get returned no revision"
                return False
            self.call("session.prompt.set", {
                "session_id": session_id,
                "system_prompt": {"mode": "append", "text": text},
                "expected_revision": revision,
            })
            self._persona_overrides.pop(session_id, None)
            return True
        except Exception as exc:
            self._prompt_writeback_errors[session_id] = str(exc)[:200] or type(exc).__name__
            return False

    def submit(self, session_id: str, text: str, *, op_id: str, actor: dict | None = None) -> str:
        params: dict[str, Any] = {
            "session_id": session_id,
            "message": text,
            "mode": "queue",
            "_run_source": "im",
        }
        override_prompt = self._persona_overrides.pop(session_id, None)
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
            "session.prompt.set", "session.config.update",
            "session.interrupt", "approval.resolve",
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
            from tool_approval_gate import list_pending_approvals as _list_live  # type: ignore

            return list(_list_live(session_id) or [])
        except Exception:
            pass
        try:
            from human_interaction import get_human_interaction_service  # type: ignore

            return list(get_human_interaction_service().list(session_id, kind="approval", status="pending") or [])
        except Exception:
            return []

    def _publish_session_event(self, session_id: str, event: dict[str, Any]) -> None:
        try:
            from session_event_bus import publish_session_event  # type: ignore
        except Exception:
            return
        try:
            loop = self._loop
            if loop is not None and loop.is_running():
                asyncio.run_coroutine_threadsafe(publish_session_event(session_id, event), loop)
                return
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is not None and running.is_running():
                running.create_task(publish_session_event(session_id, event))
            else:
                asyncio.run(publish_session_event(session_id, event))
        except Exception:
            pass

    def cancel_prompt(self, prompt, *, reason: str = "cancelled") -> bool:
        if getattr(prompt, "kind", "") == "approval":
            try:
                self.resolve_prompt(prompt, {"decision": "deny", "rejection_reason": reason})
                return True
            except Exception:
                try:
                    from human_interaction import get_human_interaction_service  # type: ignore

                    record = get_human_interaction_service().cancel(
                        prompt.session_id,
                        prompt.id,
                        kind="approval",
                        reason=reason,
                    )
                    self._publish_session_event(prompt.session_id, {"type": "approval_cancelled", **record})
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
            self._resolve_approval_prompt(prompt, payload or {})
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

    def _resolve_approval_prompt(self, prompt, payload: dict[str, Any]) -> None:
        raw_decision = str(payload.get("decision") or "").strip().lower()
        scope = str(payload.get("scope") or "once").strip().lower()
        if raw_decision in {
            "allow_once",
            "allow_session",
            "allow_always",
            "allow_external_workspace",
            "allow_external_workspace_once",
        }:
            approve = True
            host_decision = raw_decision
        elif raw_decision in {"approve", "allow"}:
            approve = True
            host_decision = "allow_session" if scope == "session" else "allow_once"
        else:
            approve = False
            host_decision = "deny"
        rejection_reason = str(payload.get("rejection_reason") or "").strip() if not approve else ""

        params: dict[str, Any] = {
            "session_id": prompt.session_id,
            "approval_id": prompt.id,
            "approve": approve,
        }
        if host_decision in {"allow_session", "allow_always"}:
            params["always"] = True
        if rejection_reason:
            params["rejection_reason"] = rejection_reason
        idem_key = f"approval-resolve:{prompt.session_id}:{prompt.id}:{host_decision}"

        # 宿主进程内审批：必须先落盘 human_interaction 与 security grant，再唤醒等待协程并广播 approval_resolved，
        # 否则 agent_loop 二次鉴权会因找不到 grant 拒绝执行，或始终允许无法按会话生效。
        hi_service = None
        record: dict[str, Any] | None = None
        try:
            from human_interaction import get_human_interaction_service  # type: ignore

            hi_service = get_human_interaction_service()
            record = hi_service.get(prompt.session_id, prompt.id, kind="approval")
        except Exception:
            hi_service = None
            record = None

        if hi_service is not None and isinstance(record, dict):
            status = str(record.get("status") or "").strip().lower()
            if status in {"resolved", "cancelled", "expired"}:
                if not approve:
                    return
                raise HostBridgeError("该审批已在其他端处理或已过期，无需重复确认。")

            live_waiter = False
            resolve_live_direct = None
            has_live_fn = None
            try:
                from tool_approval_gate import (  # type: ignore
                    has_live_approval_waiter,
                    resolve_tool_approval,
                )

                has_live_fn = has_live_approval_waiter
                resolve_live_direct = resolve_tool_approval
                live_waiter = bool(has_live_approval_waiter(prompt.session_id, prompt.id))
            except Exception:
                live_waiter = False

            if live_waiter:
                try:
                    resolved_record = hi_service.resolve_approval(
                        prompt.session_id,
                        prompt.id,
                        host_decision,
                        resolver={"channel": "sugar-assistant"},
                        rejection_reason=rejection_reason,
                    )
                except Exception as exc:
                    if type(exc).__name__ == "HumanInteractionValidationError":
                        raise HostBridgeError("该高危操作仅支持单次同意（回 1/同意）或拒绝（回 2/拒绝）。") from exc
                    raise HostBridgeError(f"提交审批失败：{exc}") from exc

                if approve:
                    try:
                        from security import add_approval_grant, add_permission_rule  # type: ignore

                        security_digest = str(
                            resolved_record.get("security_request_digest")
                            or record.get("security_request_digest")
                            or ""
                        ).strip()
                        rule_action = str(
                            resolved_record.get("rule_action") or record.get("rule_action") or ""
                        ).strip()
                        rule_pattern = str(
                            resolved_record.get("rule_pattern") or record.get("rule_pattern") or ""
                        ).strip()
                        if host_decision == "allow_always" and rule_action and rule_pattern:
                            add_permission_rule(
                                behavior="allow",
                                action=rule_action,
                                pattern=rule_pattern,
                                source="user",
                                session_id=prompt.session_id,
                            )
                        elif host_decision in {"allow_once", "allow_session", "allow_always"}:
                            grant_digest = (
                                str(
                                    resolved_record.get("security_grant_digest")
                                    or record.get("security_grant_digest")
                                    or ""
                                ).strip()
                                if host_decision == "allow_session"
                                else ""
                            ) or security_digest
                            if grant_digest:
                                add_approval_grant(prompt.session_id, grant_digest, host_decision)
                    except Exception as exc:
                        raise HostBridgeError(f"写入审批授权失败：{exc}") from exc

                try:
                    self._await(self._execute("approval.resolve", params, idempotency_key=idem_key))
                except Exception as exc:
                    still_live = bool(has_live_fn and has_live_fn(prompt.session_id, prompt.id))
                    if still_live and callable(resolve_live_direct):
                        resolve_live_direct(prompt.session_id, prompt.id, approve, rejection_reason)
                    elif "not_pending" not in str(exc).lower() and "no longer pending" not in str(exc).lower():
                        raise
                self._publish_session_event(prompt.session_id, {"type": "approval_resolved", **resolved_record})
                return

            # 持久化待审批但无活跃等待协程（如宿主重启或执行已中止）
            if not approve:
                try:
                    cancelled = hi_service.cancel(
                        prompt.session_id,
                        prompt.id,
                        kind="approval",
                        reason=rejection_reason or "approval_timeout",
                    )
                    self._publish_session_event(prompt.session_id, {"type": "approval_cancelled", **cancelled})
                except Exception:
                    resolved_record = hi_service.resolve_approval(
                        prompt.session_id,
                        prompt.id,
                        "deny",
                        resolver={"channel": "sugar-assistant"},
                        rejection_reason=rejection_reason,
                    )
                    self._publish_session_event(prompt.session_id, {"type": "approval_resolved", **resolved_record})
                return

            try:
                self._await(self._execute("approval.resolve", params, idempotency_key=idem_key))
                return
            except Exception as exc:
                msg = str(exc).lower()
                if "not_pending" in msg or "no longer pending" in msg:
                    raise HostBridgeError("原执行已结束，审批无法继续，请重新发起操作。") from exc
                raise

        self._await(self._execute("approval.resolve", params, idempotency_key=idem_key))

    # ------------------------------------------------------------------ 订阅
    def subscribe(self, session_id: str, *, replay_recent: bool = False):
        return self._service.subscribe(session_id, replay_recent=replay_recent)


def actor_for(level: str, *, subject: str, channel: str) -> dict:
    return turn_actor(level, subject=subject, channel=channel)
