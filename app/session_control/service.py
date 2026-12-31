"""One application service for CLI, transports and durable session admissions."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import logging
import math
import os
import threading
import time
import uuid

from .configuration import (ConfigRepository, apply_metadata, configure_repository, filter_registry,
                            from_metadata, ref_key, resolve_config, runtime_scope, tool_ref, validate_config)
from .errors import ControlError
from .policy import Principal, READ, check_session, workspace_key
from .store import digest
from tool_registry import REMOVED_TOOL_ERRORS
from agent_local_timing import LocalOperationTrace, local_step

log = logging.getLogger(__name__)
TERMINAL = {"succeeded", "failed", "stopped", "interrupted", "unknown", "cancelled", "coalesced", "rejected"}
# URL constraints are only accepted from in-process tools that attest to their
# own redirect validation: the core file tools, or the bundled
# web-search-providers plugin that now owns web_fetch / web_download.
_URL_CONSTRAINT_TOOLS = frozenset({"web_fetch", "web_download"})
_URL_CONSTRAINT_OWNERS = frozenset({"core.tools", "web-search-providers"})


class SessionControlService:
    def __init__(self, dependencies, store, identities, *, callbacks=None):
        self.deps, self.store, self.identities = dependencies, store, identities
        self.manager = dependencies.session_manager
        self.configs = ConfigRepository(self.manager)
        from .coordinator import SessionExecutionCoordinator
        self.coordinator = SessionExecutionCoordinator(dependencies)
        self.callbacks = callbacks or {}
        self.loop = None
        self.task = None
        self.workers = {}
        self._pending_steers = {}
        self.cancellations = {}
        self.locks = {}
        self.closing = False
        self.engine = None
        self.legacy_scan_at = 0.
        self.created_at = time.time()
        self._dispatch_lock = asyncio.Lock()
        self._dispatch_task = None
        self._dispatch_requested = False
        self._dispatch_retry = None
        self._dispatch_retry_at = None
        self._busy_retry_streak = 0
        from .resources import ControlResources
        from .monitors import MonitorKey, SharedMonitorHub
        self.monitor_key = MonitorKey.make("control", str(self.store.path), namespace="@control")
        self.resources = ControlResources(on_complete=self._runtime_ready)
        self.monitor_enabled = lambda namespace: namespace.startswith("@") or self.callbacks.get("source_enabled", lambda _: True)(namespace)
        self.monitors = SharedMonitorHub(self.resources, enabled=self.monitor_enabled)

    def _session_summary(self, sid):
        summary = self.manager.get_session_summary(sid)
        if summary:
            return summary
        # Nested children intentionally stay out of the root session index.
        # Address them by their real metadata, as the main UI detail API does.
        try:
            sid = self.manager._normalize_session_id(sid)
            meta = self.manager._load_metadata(sid) or {}
            deleted = getattr(self.manager, "_is_deleted_session", lambda _sid: False)(sid)
        except (ValueError, OSError):
            return None
        if deleted or not meta.get("is_subagent") or not meta.get("parent_session_id"):
            return None
        fields = ("name", "created_at", "updated_at", "pinned", "favorite", "archived", "is_subagent", "parent_session_id", "subagent_description", "subagent_type")
        return {"id": sid, **{key: meta[key] for key in fields if key in meta}}

    def authorize(self, principal, method, params):
        if os.getenv("MYAGENT_SESSION_CONTROL_ENABLED", "1").lower() in {"0", "false", "no"}:
            raise ControlError("control_disabled", "Session control is disabled by the host", status=403)
        self.identities.ensure_live(principal)
        if not principal.permits(method):
            raise ControlError("forbidden", "Capability is not granted: " + method, status=403)
        self._enforce_actor_control(principal, method, params)
        sid = params.get("session_id")
        needs_session = (
            method.startswith("session.")
            and method not in {"session.list", "session.search", "session.create", "session.import", "session.send_batch"}
        ) or method == "approval.resolve"
        if needs_session and not sid:
            raise ControlError("invalid_params", "session_id is required")
        if sid:
            if not isinstance(sid, str) or not self._session_summary(sid):
                raise ControlError("session_not_found", "Session not found", status=404)
            check_session(principal, sid, self.manager)
            self._enforce_actor_scope(principal, params, sid)
        sources = [*principal.source_ancestors, *([params["_source"]] if params.get("_source") else [])]
        seen_sources = set()
        for source in sources:
            binding = (source["id"], source["epoch"], source.get("kind", "plugin"))
            if binding in seen_sources:
                continue
            seen_sources.add(binding)
            live = self.store.get("host_sources", source["id"])
            enabled = self.callbacks.get("source_enabled")
            persistent_browser = source.get("kind") == "browser-pairing"
            if persistent_browser:
                identity = principal.parent_id or principal.id
                record = self.store.get("browser_connections", identity)
                if source["id"] != "browser-use" or not record or record.get("revoked"):
                    raise ControlError("unauthorized", "Browser pairing was revoked", status=401)
            if source.get("kind") == "runtime":
                from .public import RUNTIME_SOURCES
                if source["id"] not in RUNTIME_SOURCES:
                    raise ControlError("forbidden", "Unregistered runtime source", status=403)
                enabled = None
            if not live or not live["enabled"] or (not persistent_browser and live["epoch"] != source["epoch"]) or (enabled is not None and not enabled(source["id"])):
                raise ControlError("source_disabled", "Plugin authorization was revoked", status=403)
        if params.get("_automation_id"):
            task = self.store.get("automations", params["_automation_id"])
            if not task or task.get("deleted"):
                raise ControlError("authorization_revoked", "Automation was deleted", status=403)
            origin = Principal(**task["_principal"])
            self._check_schedule_actor(principal, task)
            self.authorize(origin, method, {"session_id": sid} if sid else {})
            if sid:
                check_session(Principal(task["owner"], policy=task["policy"]), sid, self.manager)
            if not Principal(task["owner"], policy=task["policy"]).permits(method):
                raise ControlError("authorization_revoked", "Automation capability was revoked", status=403)

    def principal(self, p):
        if isinstance(p, Principal):
            return p
        # Existing trusted transport adapters carry authenticated DevicePrincipal.
        caps = ["read"] if p.permits("read") else []
        if p.permits("write"):
            # 插件需要 session.update 才能改标题/模型/目录、给群会话打共享标记
            caps += ["session.create", "session.send", "session.steer", "session.interrupt", "session.update"]
            # 窄接口与定时任务仅放给可信进程内插件（不给远程配对设备 device）；
            # 插件入站用户的身份分级（private/whitelist 可建、group/stranger 禁建，
            # private 仅限自身工作目录）由 _enforce_actor_control 与 _turn_principal 共同守卫。
            if getattr(p, "credential_kind", "") == "plugin":
                caps += [
                    "session.prompt.set",
                    "session.config.update",
                    "automation.create", "automation.update", "automation.pause",
                    "automation.resume", "automation.run", "automation.delete",
                ]
        if p.permits("approvals"):
            caps += ["approval.list", "approval.resolve"]
        return Principal(p.device_id, p.name, p.permits("admin"), {"scope": "all", "capabilities": caps}, p.credential_kind)

    async def execute(self, principal, method, params, *, idempotency_key=""):
        principal = self.principal(principal)
        if not isinstance(params, dict):
            raise ControlError("invalid_params", "params must be an object")
        if len(json.dumps(params, ensure_ascii=False).encode()) > 1024 * 1024:
            raise ControlError("request_too_large", "Request exceeds 1 MiB", status=413)
        if method in {"operation.get", "operation.wait"}:
            # Goal/transport waiters poll on the HTTP loop. Source checks may
            # acquire the same SQLite/file locks as an active writer.
            await asyncio.to_thread(self.authorize, principal, method, params)
        else:
            self.authorize(principal, method, params)
        # 审批列表与设备/审计读取不放入通用 READ 集合（避免仅持 "read" scope 的主体越权读取），
        # 在此处经由统一的 authorize() 放行后直接处理。
        if method == "approval.list":
            from security.approvals import list_pending_approvals

            sid_filter = str(params.get("session_id") or "").strip() or None
            rows = await asyncio.to_thread(list_pending_approvals, sid_filter)
            visible = []
            for row in rows:
                target_sid = str(row.get("session_id") or "")
                try:
                    if target_sid:
                        check_session(principal, target_sid, self.manager)
                        self._enforce_actor_scope(principal, params, target_sid)
                except ControlError:
                    continue
                visible.append(row)
            return {"approvals": visible}, False
        if method == "device.list":
            return {"devices": await asyncio.to_thread(self.identities.remote.list_devices)}, False
        if method == "audit.list":
            limit = max(1, min(int(params.get("limit", 100)), 1000))
            return {"entries": await asyncio.to_thread(self.identities.remote.list_audit, limit=limit)}, False
        if method == "session.send_batch":
            rows = params.get("requests")
            if not isinstance(rows, list) or not 1 <= len(rows) <= 8:
                raise ControlError("invalid_params", "Batch requires 1-8 requests")
            admissions = []
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("message"), str) or not row["message"].strip():
                    raise ControlError("invalid_params", "Each batch input requires a message")
                if set(row) - {"session_id", "message", "ui_message", "mode", "runtime_override"}:
                    raise ControlError("invalid_params", "Unsupported batch input fields")
                request = {**row, "_principal": dataclasses.asdict(principal)}
                if params.get("_source"):
                    request["_source"] = params["_source"]
                self.authorize(principal, "session.send", request)
                if request.get("mode", "queue") != "queue":
                    raise ControlError("invalid_params", "Batch inputs require queue mode")
                admissions.append(request)
            operations = await asyncio.to_thread(self.store.admit_many, principal.id, idempotency_key, admissions)
            await self.start()
            self._request_dispatch()
            return {"accepted": True, "operations": [self.receipt(op) for op in operations]}, False
        auto_steer_mode = steer_run_id = ""
        if method == "session.send":
            if not isinstance(params.get("message"), str) or not params["message"].strip():
                raise ControlError("invalid_params", "message must be non-empty text")
            if params.get("mode", "queue") not in {"queue", "append", "interrupt"}:
                raise ControlError("invalid_params", "Invalid message mode")
            # Capture the owner before attachment processing, admission or the
            # principal lock can yield to a different turn by the same actor.
            if (
                params.get("mode", "queue") == "queue"
                and not params.get("_automation_id")
                and self._same_turn_actor(principal, params)
            ):
                self.authorize(principal, "session.steer", params)
                auto_steer_mode = "interrupt" if self._is_im_channel_call(principal, params) else "append"
                if auto_steer_mode == "interrupt":
                    self.authorize(principal, "session.interrupt", params)
                    worker = self.workers.get(params["session_id"])
                    if worker:
                        steer_run_id = worker[1]["run_id"]
                method = "session.steer"
            if "attachments" in params:
                from .attachments import prepare_message_attachments
                params = await asyncio.to_thread(prepare_message_attachments, principal, params, self.store)
            if params.get("mode", "queue") != "queue":
                self.authorize(principal, "session.steer", params)
                if params.get("mode") == "interrupt":
                    self.authorize(principal, "session.interrupt", params)
                if params.get("runtime_override"):
                    raise ControlError("invalid_params", "Runtime overrides require queue mode")
                previous = await asyncio.to_thread(self.store.find_operation, principal.id, idempotency_key)
                if previous and previous["method"] in {"session.send", "session.steer"}:
                    # Preserve the original route across a run ending or starting.
                    # admit() still verifies all arguments for this key.
                    method = previous["method"]
                elif self.deps.is_stream_active(params["session_id"]):
                    method = "session.steer"
        if method == "session.steer" and params.get("mode") == "interrupt":
            self.authorize(principal, "session.interrupt", params)
        if method in READ:
            return await self._read(principal, method, params), False
        operation, replayed = await asyncio.to_thread(self.store.admit, principal.id, idempotency_key, method,
                                                      {**params, "_principal": dataclasses.asdict(principal)},
                                                      steer_run_id=steer_run_id)
        if replayed:
            if operation["method"] not in {"session.send", "session.continue", "session.recover"} and operation["status"] in {"failed", "rejected"} and operation["error"]:
                raise ControlError(**operation["error"])
            return self.receipt(operation), True
        if method in {"session.send", "session.continue", "session.recover"}:
            await self.start()
            self._request_dispatch()
            return self.receipt(operation), False
        if method == "automation.run":
            # fire() may create a session under the same identity. The operation
            # CAS owns this dispatch; holding the identity lock would deadlock
            # its nested session.create mutation.
            await self._apply(operation)
        else:
            async with self.locks.setdefault(principal.id, asyncio.Lock()):
                await self._apply(operation, auto_steer_mode=auto_steer_mode)
        return self.receipt(self.store.get_operation(operation["id"])), False

    @staticmethod
    def receipt(operation):
        return {**(operation.get("result") or {}), "operation_id": operation["id"],
                "execution_id": (operation.get("result") or {}).get("execution_id", operation["id"]), "accepted": operation["status"] not in {"failed", "rejected"},
                "status": operation["status"], "delivery_status": operation["delivery"],
                "created_at": operation["created"], "updated_at": operation["updated"],
                "session_id": operation["session_id"] or (operation.get("result") or {}).get("session_id", ""), "run_id": (operation.get("result") or {}).get("run_id", operation["run_id"]),
                "error": operation.get("error")}

    @staticmethod
    def _compose_origin(source_id: str, sub_channel: str = "") -> str:
        """把可信插件来源与具体应用子通道拼为 `<source_id>:<channel>`（如 `sugar-assistant:feishu`）。"""
        src = str(source_id or "").strip()
        raw_sub = str(sub_channel or "").strip().lower()
        # 仅保留合法子通道字符，防止伪造其它插件前缀。
        if src and raw_sub.startswith(src + ":"):
            raw_sub = raw_sub[len(src) + 1:]
        sub = "".join(ch for ch in raw_sub if ch.isalnum() or ch in {"-", "_"})
        if not src:
            return sub
        if not sub or sub == src:
            return src
        return f"{src}:{sub}"

    @staticmethod
    def _subagent_wakeup(principal, params):
        """Only the registered runtime adapter may restore a single parent's batch."""
        source = params.get("_source") or {}
        batch = params.get("_subagent_batch")
        return (
            isinstance(params.get("_subagent_actor"), dict)
            and getattr(principal, "credential_kind", "") == "host"
            and principal.id == "host:@runtime/subagents"
            and source.get("kind") == "runtime" and source.get("id") == "@runtime/subagents"
            and source in principal.source_ancestors
            and principal.policy.get("scope") == "sessions"
            and principal.policy.get("session_ids") == [params.get("session_id")]
            and params.get("_source_lifecycle") is True
            and params.get("_require_pending_subagents") is True
            and params.get("_continuation_source") == "subagent-results"
            and isinstance(batch, list) and bool(batch)
        )

    def _actor_fields(self, principal, params):
        """当轮身份。显式声明 `_level` 或由 Principal 继承的 `actor` 才建身份，缺省保持既有本机行为。"""
        from session_permissions import level_rank, normalize_level, subagent_actor_snapshot

        if "_subagent_actor" in (params or {}):
            if not self._subagent_wakeup(principal, params):
                raise ControlError("forbidden", "Untrusted subagent identity", status=403)
            # The source lifecycle verifies these fields against the persisted
            # rows before the model runs. Preserve empty desktop fields too.
            actor = subagent_actor_snapshot(params.get("_subagent_actor"))
            if not actor or actor["level"] == "stranger":
                raise ControlError("forbidden", "Missing or invalid subagent identity", status=403)
            return actor

        inherited = getattr(principal, "actor", None) or {}
        raw_param = str((params or {}).get("_level") or "").strip()
        raw_inherited = str(inherited.get("level") or "").strip()
        if not raw_param and not raw_inherited:
            return None
        level = normalize_level(raw_param or raw_inherited, default="stranger")
        if raw_param and raw_inherited:
            inh_level = normalize_level(raw_inherited, default="stranger")
            if level_rank(inh_level) < level_rank(level):
                level = inh_level
        # 插件与自动化不能自称机主：只有管理员身份能拿到 owner。
        if level == "owner" and not principal.admin:
            level = "stranger"
        source = (params or {}).get("_source") or {}
        source_id = str(source.get("id") or "")
        sub_channel = str((params or {}).get("_channel") or "").strip().lower()
        if source_id and sub_channel:
            channel = self._compose_origin(source_id, sub_channel)
        elif source_id:
            inh_channel = str(inherited.get("channel") or "")
            channel = inh_channel if inh_channel.startswith(source_id + ":") else source_id
        else:
            channel = str(inherited.get("channel") or sub_channel or "")
        subject = str((params or {}).get("_subject") or inherited.get("subject") or principal.id or "")
        label = str((params or {}).get("_label") or inherited.get("label") or principal.name or "")
        fields = {"level": level, "subject": subject, "channel": channel, "label": label}
        # A delegated principal is a complete snapshot. Never patch a missing
        # sender from a later request (or a different member of the same chat).
        sender = inherited.get("sender") if inherited else (params or {}).get("_sender")
        if not inherited and getattr(principal, "credential_kind", "") == "feishu" and principal.id.startswith("feishu:"):
            if not principal.id.removeprefix("feishu:").strip() or (sender and sender != principal.id):
                raise ControlError("forbidden", "Invalid Feishu sender identity", status=403)
            sender = principal.id
        account = inherited.get("account") if inherited else (params or {}).get("_account")
        if account:
            if not isinstance(account, str) or not account.strip():
                raise ControlError("forbidden", "Invalid account identity", status=403)
            fields["account"] = account
        if inherited and (
            (channel, subject) != (inherited.get("channel", ""), inherited.get("subject", ""))
            or any((params or {}).get("_" + key) and params["_" + key] != inherited.get(key)
                   for key in ("sender", "account"))
        ):
            raise ControlError("forbidden", "Delegated identity cannot be changed", status=403)
        if sender:
            if not isinstance(sender, str) or not sender.strip():
                raise ControlError("forbidden", "Invalid sender identity", status=403)
            fields["sender"] = sender
        return fields

    def _enforce_actor_control(self, principal, method, params):
        """控制面能力与身份控制轴取交集：声明了 `_level` 的非管理员必须同时满足 `control_allowed`。"""
        fields = self._actor_fields(principal, params)
        if "_subagent_actor" in params or (
            method == "session.continue" and principal.id == "host:@runtime/subagents"
        ):
            if method != "session.continue" or not self._subagent_wakeup(principal, params):
                raise ControlError("forbidden", "Invalid subagent wakeup", status=403)
            # The host can deliver a result for group without granting group
            # session.continue. Normal capability, source and scope checks stay on.
            return
        if not fields or principal.admin:
            return
        from session_permissions import control_allowed

        level = fields["level"]
        # 宿主内建 HostSessionClient 在已绑定会话上代投零工具文本回复（如 B站陌生人评论）：
        # 仅放行单次文本投递与查询，仍由执行层按 stranger 锁死零工具与作用域 1。
        if (
            principal.credential_kind == "host"
            and level == "stranger"
            and method in {"session.send", "operation.get", "operation.wait", "operation.cancel"}
            and principal.policy.get("scope") == "sessions"
        ):
            return
        if not control_allowed(level, method):
            raise ControlError(
                "forbidden",
                f"Identity level '{level}' is not permitted to invoke {method}",
                status=403,
            )

    def _enforce_actor_scope(self, principal, params, sid):
        """作用域 1/2/3 运行时判定。未声明身份的调用保持旧行为。"""
        fields = self._actor_fields(principal, params)
        if not fields or principal.admin:
            return
        from session_permissions import axes_for

        axis = axes_for(fields["level"]).scope
        if axis >= 4:
            return
        meta = self.manager._load_metadata(sid) or {}
        if axis == 3:
            source = str(fields.get("channel") or "").strip()
            if source:
                meta_origin = str(meta.get("origin") or "").strip()
                base = source.split(":", 1)[0]
                # 严格隔离其他插件、本机与同插件下其他应用子通道；仅兼容迁移前同插件裸 origin 的既有会话。
                legacy_same_plugin = (
                    ":" in source
                    and meta_origin == base
                    and str(meta.get("created_by") or "") == fields["subject"]
                )
                if meta_origin != source and not legacy_same_plugin:
                    raise ControlError("scope_denied", "Session belongs to another identity", status=403)
            return
        # 判据与内置读工具（history_context / ls / read_file / grep）共用同一个函数，
        # 避免两套规则再次漂移：档 2 认本人 + shared + 同来源群，档 1 额外只认当前会话。
        from session_visibility import can_see_session

        current = str(principal.policy.get("current_session") or "")
        anchor = current if axis <= 1 else ""
        allowed = can_see_session(
            self.manager,
            anchor,
            sid,
            level=fields["level"],
            subject=fields["subject"],
            channel=fields["channel"],
            meta=meta,
        )
        if not allowed:
            raise ControlError("scope_denied", "Session belongs to another identity", status=403)

    def _same_turn_actor(self, principal, params):
        fields = self._actor_fields(principal, params)
        if not fields or not params.get("session_id"):
            return False
        if not self.deps.is_stream_active(params["session_id"]):
            return False
        # A group chat shares one subject. Its members still have distinct
        # authenticated principals and must not steer one another's turns.
        worker = self.workers.get(params["session_id"])
        if not worker or worker[0].done() or worker[1].get("_steer_closed") or worker[1]["principal"] != principal.id:
            return False
        from session_permissions import get_turn_actor, same_subagent_actor

        current = get_turn_actor(params["session_id"], default="")
        return same_subagent_actor(current, fields)

    @staticmethod
    def _is_im_channel_call(principal, params):
        """Whether this call was initiated by an IM channel account.

        Mirrors `_resolve_run_source` precedence: an explicit `_run_source`
        wins, so desktop/webui/automation calls are never mistaken for IM
        merely because they travel through a plugin source.
        """
        p = params if isinstance(params, dict) else {}
        explicit = str(p.get("_run_source") or "").strip().lower()
        if explicit:
            return explicit == "im"
        if p.get("_automation_id"):
            return False
        im_sources = {"sugar-assistant", "feishu-transport"}
        source = p.get("_source")
        source_id = str(source.get("id") if isinstance(source, dict) else "").strip().lower()
        if source_id in im_sources:
            return True
        principal_id = (
            str(principal.get("id") or principal.get("device_id") or "")
            if isinstance(principal, dict)
            else str(getattr(principal, "id", "") or getattr(principal, "device_id", "") or "")
        )
        recorded = p.get("_principal")
        recorded_id = (
            str(recorded.get("id") or recorded.get("device_id") or "")
            if isinstance(recorded, dict) else ""
        )
        if any(value.strip().lower().startswith(("sugar:", "feishu:")) for value in (principal_id, recorded_id)):
            return True
        ancestors = principal.get("source_ancestors") if isinstance(principal, dict) else getattr(principal, "source_ancestors", None)
        for ancestor in reversed(ancestors or ()):
            if isinstance(ancestor, dict) and str(ancestor.get("id") or "").strip().lower() in im_sources:
                return True
        return False

    def _apply_turn_actor(self, principal, params, sid):
        """每轮开始都覆盖写入身份。

        缺省写 owner：本机 UI / 未声明身份的调用不会继承上一轮的低档位，
        避免筛下来的权限残留到下一轮。
        """
        from session_permissions import set_turn_actor

        default_channel = "remote" if getattr(principal, "credential_kind", "") == "device" else ""
        fields = self._actor_fields(principal, params) or {
            "level": "owner", "subject": str(principal.id or ""), "channel": default_channel,
            "label": str(principal.name or ""),
        }
        return set_turn_actor(sid, **fields)

    def _turn_principal(self, principal, params, sid):
        """把当轮身份与目录边界收束到执行上下文 Principal，供工具、子代理、定时任务与 CLI 令牌继承。"""
        fields = self._actor_fields(principal, params)
        if not fields or principal.admin:
            return principal
        from session_permissions import axes_for

        axes = axes_for(fields["level"])
        policy = copy.deepcopy(principal.policy)
        if axes.control < 3 and "capabilities" in policy:
            blocked = {
                "automation.create", "automation.update", "automation.pause",
                "automation.resume", "automation.run", "automation.delete",
            }
            policy["capabilities"] = [cap for cap in policy["capabilities"] if cap not in blocked]
        if axes.scope <= 2 and policy.get("scope") in {"all", "workspaces"}:
            from agent_harness import session_work_root

            meta = self.manager._load_metadata(sid) or {}
            policy["scope"] = "workspace"
            policy["workspace"] = workspace_key(session_work_root(meta))
            policy["workspaces"] = []
        # DevicePrincipal adapters supply their registered source on the
        # request, rather than in source_ancestors. Retain its revocation epoch
        # when this turn delegates to a child, a grant or a scheduled task.
        ancestors = list(principal.source_ancestors)
        source = params.get("_source")
        if (getattr(principal, "credential_kind", "") in {"plugin", "feishu"} and source
                and source.get("epoch") is not None and source not in ancestors):
            ancestors.append(copy.deepcopy(source))
        return dataclasses.replace(principal, policy=policy, actor=fields, source_ancestors=ancestors)

    async def _read(self, principal, method, p):
        sid = p.get("session_id", "")
        if method == "system.health":
            return {"ok": True, "protocol_version": 1, "service": "session-control", "backend_owned": True,
                    "features": ["sessions", "configuration", "presets", "schedules", "events", "webhooks", "shared_monitors", "bounded_workers", "fair_queues"],
                    "resources": self.resources.snapshot(), "monitors": self.monitors.snapshot()}
        if method == "auth.status":
            return {"principal": {"id": principal.id, "name": principal.name, "admin": principal.admin, "policy": principal.policy}}
        if method == "session.list":
            rows = await asyncio.to_thread(self.manager.list_sessions, include_archived=bool(p.get("include_archived")))
            allowed = []
            for row in rows:
                try:
                    check_session(principal, row["id"], self.manager)
                    allowed.append(row)
                except ControlError:
                    continue
            return {"sessions": allowed, "count": len(allowed)}
        if method == "session.get":
            summary = self._session_summary(sid)
            if p.get("include_runtime"):
                from agent_harness import session_work_root
                meta = self.manager._load_metadata(sid)
                summary = {**summary, "work_dir": str(session_work_root(meta)),
                    "model_profile_id": meta.get("model_profile_id", ""), "reasoning_effort": meta.get("reasoning_effort", ""),
                    "stream_active": bool(self.deps.is_stream_active(sid))}
            return {"session": summary}
        if method == "session.history":
            limit = max(1, min(int(p.get("limit", 50)), 500))
            def history_page():
                from runtime_v2 import runtime_v2_primary
                if runtime_v2_primary():
                    from runtime_v2.ui_projection import RuntimeUiProjection
                    projection = RuntimeUiProjection(self.manager.sessions_dir, path_resolver=self.manager._resolve_session_path)
                    return projection.read_ui_page(sid, limit=limit, before_index=p.get("before_index"), turns=p.get("turns"))
                return self.manager.get_ui_events_page(sid, limit=limit, before_index=p.get("before_index"), turns=p.get("turns"))
            page = await asyncio.to_thread(history_page)
            return {"session_id": sid, **page}
        if method == "session.search":
            return await asyncio.to_thread(self._search, principal, p)
        if method == "session.attach":
            return {"session": self._session_summary(sid), "history": await self._read(principal, "session.history", p),
                    "cursor": self.store.cursor("event_highwater", 0)}
        if method == "session.detach":
            return {"detached": True, "session_id": sid}
        if method == "session.config.get":
            return self.configs.get(sid)
        if method == "session.config.preview":
            cfg = resolve_config(self.configs.get(sid)["config"], p.get("runtime_override"))
            registry = await self.catalog(sid, cfg)
            meta = self.manager._load_metadata(sid)
            with runtime_scope(sid, cfg):
                from agent_loop import _build_static_segments_for_session, compute_context_tokens_for_session, normalize_prompt_language
                segments = _build_static_segments_for_session(sid, apply_metadata(sid, meta), normalize_prompt_language(meta.get("prompt_language")))
                tokens = await asyncio.to_thread(compute_context_tokens_for_session, sid, registry.definitions())
            return {"config": cfg, "system_segments": list(segments), "tools": registry.definitions(),
                    "token_estimate": tokens, "config_digest": digest(cfg), "effective_from": "next_turn"}
        if method.startswith("tool_catalog."):
            cfg = self.configs.get(sid)["config"] if sid else validate_config({})
            registry = await self.catalog(sid, cfg, unfiltered=True)
            rows = [{"tool_ref": tool_ref(d), "schema_digest": digest(d.openai_definition()["function"].get("parameters", {})),
                     "definition": d.openai_definition(), "effect": d.effect, "available": d.executable}
                    for d in registry._descriptors.values()]
            if method.endswith("describe"):
                rows = [r for r in rows if r["tool_ref"] == p.get("tool_ref") or r["tool_ref"]["name"] == p.get("name")]
            return {"tools": rows}
        if method in {"operation.get", "operation.wait"}:
            oid = p.get("id") or p.get("operation_id")
            timeout = float(p.get("timeout", 30))
            if not math.isfinite(timeout) or timeout < 0:
                raise ControlError("invalid_params", "timeout must be a non-negative finite number")
            deadline = time.monotonic() + min(timeout, 300)
            def read_checked_operation():
                op = self.store.get_operation(oid)
                if not op:
                    raise ControlError("not_found", "Execution not found", status=404)
                if not principal.admin and op["principal"] != principal.id:
                    raise ControlError("forbidden", "Execution belongs to another caller", status=403)
                self._check_schedule_operation(principal, op)
                if op["session_id"]:
                    check_session(principal, op["session_id"], self.manager)
                return op
            while True:
                op = await asyncio.to_thread(read_checked_operation)
                if method.endswith("get") or op["status"] in TERMINAL:
                    value = self.receipt(op)
                    value["runtime_config"] = op.get("snapshot")
                    return value
                if time.monotonic() >= deadline:
                    raise ControlError("wait_timeout", "Wait expired; execution remains active", status=408,
                                       details=self.receipt(op))
                await asyncio.sleep(.25)
        if method == "automation.history":
            rows = self.store.operations(session_id=p.get("session_id"), automation_id=p.get("id"), limit=p.get("limit", 100), newest=True)
            visible = []
            for row in rows:
                if not principal.admin and row["principal"] != principal.id:
                    continue
                if p.get("id") and row["request"].get("_automation_id") != p["id"]:
                    continue
                try:
                    if not principal.admin:
                        self._check_schedule_actor(principal, {"_principal": row["request"].get("_principal"),
                                                               "owner": row["principal"]})
                    if row["session_id"]:
                        check_session(principal, row["session_id"], self.manager)
                except ControlError:
                    continue
                visible.append(self.receipt(row))
            return {"executions": visible}
        family = {"automation": "automations", "config_preset": "presets", "event_source": "sources"}.get(method.split(".")[0])
        if family:
            if method.endswith("list"):
                rows = self.store.list(family)
                items = []
                for r in rows:
                    if r.get("deleted") or not (principal.admin or r.get("owner") == principal.id):
                        continue
                    if family == "automations":
                        if p.get("kind_filter") and (r["trigger"]["kind"] == "event") != (p["kind_filter"] == "event"):
                            continue
                        try:
                            self._check_automation_scope(principal, r)
                        except ControlError:
                            continue
                    items.append(self.public_document(r, family))
                return {"items": items}
            row = self.require_document(family, p.get("id"), principal)
            if method == "automation.test":
                from .scheduling import match_condition
                trigger = row["trigger"]
                event = p.get("event", {})
                matched = trigger["kind"] == "event" and event.get("type") in trigger["types"] and match_condition(trigger.get("condition"), event)
                return {"matched": matched, "target": row["target"], "action": row["action"], "runtime_override": row.get("runtime_override", {})}
            if method == "event_source.test":
                return {"enabled": row.get("enabled", True), "endpoint": "/api/automation/v1/hooks/" + row["id"], "executed": False}
            if family == "presets" and p.get("revision") is not None:
                row = self.store.get("preset_versions", row["id"] + ":" + str(p["revision"]))
                if not row:
                    raise ControlError("not_found", "Preset version not found", status=404)
            return self.public_document(row, family)
        raise ControlError("method_not_found", "Unknown method: " + method, status=404)

    @staticmethod
    def public_document(row, family):
        value = copy.deepcopy(row)
        for key in ("secret", "_principal", "credential", "target_session_epoch"):
            value.pop(key, None)
        if family == "sources":
            value["endpoint"] = "/api/automation/v1/hooks/" + row["id"]
        return value

    @staticmethod
    def _check_schedule_actor(principal, row):
        from session_permissions import same_schedule_origin

        caller = {"id": principal.id, "actor": principal.actor, "source_ancestors": principal.source_ancestors}
        if not same_schedule_origin(row.get("owner"), row.get("_principal") or {}, caller):
            raise ControlError("scope_denied", "Scheduled task identity cannot be verified", status=403)

    def _check_schedule_operation(self, principal, op):
        if principal.admin:
            return
        request = op["request"]
        if request.get("_automation_id") or op["method"].startswith("automation."):
            self._check_schedule_actor(principal, {"_principal": request.get("_principal"), "owner": op["principal"]})

    def _check_automation_scope(self, principal, row):
        if principal.admin:
            return
        self._check_schedule_actor(principal, row)
        for delegated in principal.delegated_policies:
            self._check_automation_scope(dataclasses.replace(principal, policy=delegated, delegated_policies=[]), row)
        scope = principal.policy.get("scope", "workspace")
        target = row.get("target") or {}
        if scope in {"workspace", "workspaces"}:
            if row.get("workspace"):
                self.check_workspace(principal, row["workspace"])
        elif scope in {"self", "tree", "sessions"}:
            if target.get("mode") == "existing" and target.get("session_id"):
                check_session(principal, target["session_id"], self.manager)
            elif row.get("workspace"):
                self.check_workspace(principal, row["workspace"])

    def require_document(self, family, identity, principal):
        row = self.store.get(family, identity)
        if row is None:
            raise ControlError("not_found", "Object not found", status=404)
        if not principal.admin and row.get("owner") != principal.id:
            raise ControlError("forbidden", "Object belongs to another caller", status=403)
        if family == "automations":
            self._check_automation_scope(principal, row)
        return row

    async def catalog(self, sid, config=None, *, unfiltered=False):
        provider = self.callbacks.get("catalog")
        if not provider:
            from agent_loop import build_combined_tool_registry_for_session
            provider = build_combined_tool_registry_for_session
        meta = self.manager._load_metadata(sid) if sid else {}
        if unfiltered:
            meta = {**meta, "session_runtime_config": validate_config({})}
        with runtime_scope(sid, validate_config({}) if unfiltered else config or from_metadata(meta)):
            registry = await provider(sid, session_meta=meta, include_mcp=True)
        return registry if unfiltered else filter_registry(registry, config or from_metadata(meta))

    async def validate_bindings(self, sid, config):
        resolve_config(config)  # Detect incompatible constraint layers before saving.
        if config.get("model_profile_id"):
            import model_profiles
            from agent_harness import PROJECT_ROOT
            if not model_profiles.is_usable_profile(model_profiles.get_profile(PROJECT_ROOT, config["model_profile_id"])):
                raise ControlError("invalid_config", "Unknown model_profile_id")
        if config.get("reasoning_effort"):
            import model_profiles
            if config["reasoning_effort"] not in model_profiles.REASONING_EFFORTS:
                raise ControlError("invalid_config", "Invalid reasoning_effort")
        tools = config.get("tools", {})
        if not tools.get("allow") and not tools.get("deny") and not tools.get("bindings"):
            return config
        registry = await self.catalog(sid, unfiltered=True)
        present = {ref_key(tool_ref(d)): d for d in registry._descriptors.values()}
        optional = {ref_key(b["tool_ref"]) for b in tools.get("bindings", []) if b.get("required") is False}
        for ref in tools.get("allow", []) + tools.get("deny", []):
            if ref_key(ref) not in present and ref_key(ref) not in optional:
                raise ControlError("tool_not_found", REMOVED_TOOL_ERRORS.get(ref["name"]) or "Unknown tool: " + ref["name"], status=409)
        bindings = tools.setdefault("bindings", [])
        bound = {ref_key(b["tool_ref"]) for b in bindings}
        for ref in tools.get("allow", []):
            if ref_key(ref) not in bound:
                bindings.append({"tool_ref": copy.deepcopy(ref), "required": True})
        for binding in tools.get("bindings", []):
            key = ref_key(binding["tool_ref"])
            if key in {ref_key(r) for r in tools.get("deny", [])} or (tools.get("mode") == "custom" and key not in {ref_key(r) for r in tools.get("allow", [])}):
                continue
            d = present.get(ref_key(binding["tool_ref"]))
            if d is None:
                if binding.get("required") is False:
                    continue
                raise ControlError("tool_not_found", REMOVED_TOOL_ERRORS.get(binding["tool_ref"]["name"], "Unknown bound tool"), status=409)
            schema = d.openai_definition()["function"].get("parameters", {})
            fingerprint = digest(schema)
            if binding.get("schema_digest") not in {None, fingerprint}:
                if binding.get("required") is False:
                    continue
                raise ControlError("schema_changed", "Tool schema changed", status=409)
            if config.get("read_only") and binding.get("required", True) and d.effect != "read":
                raise ControlError("invalid_config", "Required tool conflicts with read_only: " + d.execution_name)
            properties = schema.get("properties", {})
            from jsonschema import Draft202012Validator, ValidationError
            for field in set(binding.get("defaults", {})) | set(binding.get("fixed", {})):
                if field not in properties:
                    raise ControlError("invalid_config", "Bound parameter is absent from tool schema: " + field)
                for source in (binding.get("defaults", {}), binding.get("fixed", {})):
                    if field in source:
                        try:
                            Draft202012Validator(properties[field]).validate(source[field])
                        except ValidationError as exc:
                            raise ControlError("invalid_config", "Bound value has the wrong type: " + field) from exc
            for rule in binding.get("constraints", []):
                first = rule["pointer"].split("/")[1]
                if first not in properties:
                    raise ControlError("invalid_config", "Constrained parameter is absent from tool schema")
                if first not in schema.get("required", []) and "default" not in properties[first] and first not in binding.get("defaults", {}) and first not in binding.get("fixed", {}):
                    raise ControlError("unsupported_constraint", "Optional constrained parameters require an explicit default or fixed value")
                node = schema
                for segment in rule["pointer"][1:].split("/"):
                    segment = segment.replace("~1", "/").replace("~0", "~")
                    if node.get("type") == "array" and segment.isdigit():
                        node = node.get("items", {})
                    elif segment in node.get("properties", {}):
                        node = node["properties"][segment]
                    else:
                        raise ControlError("unsupported_constraint", "Parameter path is not declared by the tool schema")
                if rule["kind"] == "url":
                    # Remote/MCP implementations cannot attest to redirects.
                    url_capable = (
                        d.execution_name in _URL_CONSTRAINT_TOOLS
                        and d.owner in _URL_CONSTRAINT_OWNERS
                        and d.invocation_kind.value in {"host", "host_service"}
                    )
                    if not url_capable or rule["pointer"] != "/url":
                        raise ControlError("unsupported_constraint", "URL semantics are not declared for this tool")
                if rule["kind"] == "path":
                    names = {"read_file": {"path", "file_path"}, "write_file": {"path", "file_path"},
                             "delete_file": {"path", "file_path"},
                             "ls": {"path"}, "glob": {"path", "root"}, "grep": {"path"},
                             "run_shell": {"workdir", "working_dir"}, "terminal_open": {"cwd", "workdir"}}
                    trusted = (d.invocation_kind.value == "host" and d.owner == "core.tools") or (d.invocation_kind.value == "host_service" and d.owner == "execution-tools" and d.execution_name == "terminal_open")
                    if not trusted or rule["pointer"] != "/" + first or first not in names.get(d.execution_name, set()):
                        raise ControlError("unsupported_constraint", "Path semantics are not declared for this tool")
            binding["schema_digest"] = fingerprint
        return config

    async def _apply(self, operation, *, auto_steer_mode=""):
        if not self.store.update_operation(operation["id"], expected="queued", status="applying"):
            return
        p = {k: v for k, v in operation["request"].items() if not k.startswith("_")}
        principal = Principal(**operation["request"]["_principal"])
        method, sid = operation["method"], operation["session_id"]
        target = (operation.get("result") or {}).get("target_run_id")
        try:
            self.authorize(principal, method, operation["request"])
            if auto_steer_mode:
                # Admission and the principal lock both yield to other runs.
                worker = self.workers.get(sid)
                changed_turn = target and (not worker or worker[1]["run_id"] != target)
                if changed_turn or not self._same_turn_actor(principal, operation["request"]):
                    raise ControlError("session_not_running", "The sender's turn has ended", status=409)
                if auto_steer_mode == "interrupt":
                    self.authorize(principal, "session.interrupt", operation["request"])
                # Preserve the queue request for replay, convert only at execution.
                p["mode"] = auto_steer_mode
            result = await self._mutate(principal, method, p, operation)
            if target:
                # An inbox entry is not a delivery receipt. The owner may
                # already be past its last checkpoint for consuming steers.
                self.store.update_operation(operation["id"], expected="applying",
                                            result={**result, "target_run_id": target})
                self._pending_steers[operation["id"]] = (sid, target)
                self._request_dispatch()
                return
            self.store.update_operation(operation["id"], status="succeeded", delivery="committed", result=result,
                                        session_id=result.get("session_id", sid))
        except Exception as exc:
            if target and isinstance(exc, ControlError) and exc.code == "session_not_running":
                self.store.requeue_auto_steer(operation["id"], target)
                self._request_dispatch()
                return
            error = exc if isinstance(exc, ControlError) else ControlError("invalid_params" if isinstance(exc, (ValueError, TypeError)) else "internal_error", str(exc))
            self.store.update_operation(operation["id"], status="failed", delivery="rejected",
                                        error={"code": error.code, "message": error.message, "status": error.status, "details": error.details})
            raise error

    @staticmethod
    def _trusted_source_id(principal, raw_request) -> str:
        raw_source = (raw_request or {}).get("_source")
        if isinstance(raw_source, dict):
            source_id = str(raw_source.get("id") or "").strip()
            if source_id:
                return source_id
        for ancestor in reversed(getattr(principal, "source_ancestors", None) or ()):
            if isinstance(ancestor, dict):
                source_id = str(ancestor.get("id") or "").strip()
                if source_id:
                    return source_id
        return ""

    @staticmethod
    def _created_by_matches_source(created_by: str, source_id: str) -> bool:
        owner = str(created_by or "").strip()
        src = str(source_id or "").strip()
        if not owner or not src or src == "control":
            return False
        prefixes = (src, f"host:{src}", f"sugar:{src}")
        return any(owner == prefix or owner.startswith(prefix + ":") for prefix in prefixes)

    async def _mutate(self, principal, method, p, operation):
        sid = p.get("session_id", "")
        if method == "session.create":
            if p.get("runtime_config") is not None:
                validate_config(p["runtime_config"])
            if p.get("shared"):
                # IM 群聊会话在创建时就标记共享，避免创建后还要一次 session.update
                pass
            workspace = p.get("work_dir") or principal.policy.get("workspace")
            if not workspace:
                from agent_harness import WORK_DIR
                workspace = str(WORK_DIR)
            self.check_workspace(principal, workspace)
            target = str(uuid.uuid5(uuid.UUID(operation["id"]), "session"))
            if not self.manager.get_session_summary(target):
                if hasattr(self.manager, "create_session_with_id"):
                    raw_request = operation.get("request") or {}
                    inherited_actor = getattr(principal, "actor", None) or {}
                    base_origin = self._trusted_source_id(principal, raw_request)
                    sub_channel = str(raw_request.get("_channel") or "").strip().lower()
                    if base_origin:
                        origin = self._compose_origin(base_origin, sub_channel)
                    else:
                        origin = str(inherited_actor.get("channel") or sub_channel or "control")
                    created_by = str(raw_request.get("_subject") or inherited_actor.get("subject") or principal.id or "")
                    await asyncio.to_thread(self.manager.create_session_with_id, target, work_dir=workspace,
                                            model_profile_id=p.get("model_profile_id", ""),
                                            created_by=created_by, origin=origin)
                else:
                    raise ControlError("unsupported_backend", "Backend lacks deterministic session creation", status=409)
            if p.get("name"):
                await asyncio.to_thread(self.manager.set_session_name, target, str(p["name"])[:160])
            if p.get("shared"):
                await asyncio.to_thread(self.manager.set_session_shared, target, True)
            if p.get("runtime_config"):
                cfg = validate_config(p["runtime_config"])
                await self.validate_bindings(target, cfg)
                current = self.configs.get(target)
                if current["config"] != cfg:
                    self.configs.update(target, cfg, current["revision"])
            return {"session_id": target, "session": self.manager.get_session_summary(target)}
        if method == "session.config.update":
            cfg = validate_config(p.get("config"))
            await self.validate_bindings(sid, cfg)
            if "expected_revision" not in p:
                raise ControlError("revision_required", "expected_revision is required", status=409)
            result = self.configs.update(sid, cfg, p["expected_revision"])
            return {**result, "effective_from": "next_turn"}
        if method == "session.prompt.set":
            unknown = set(p) - {"session_id", "system_prompt", "expected_revision"}
            if unknown:
                raise ControlError(
                    "invalid_params",
                    "Unsupported session.prompt.set fields: " + ", ".join(sorted(unknown)),
                    status=400,
                )
            if "system_prompt" not in p:
                raise ControlError("invalid_params", "system_prompt is required", status=400)
            if "expected_revision" not in p or p["expected_revision"] is None:
                raise ControlError("revision_required", "expected_revision is required", status=409)
            if type(p["expected_revision"]) is not int or p["expected_revision"] < 0:
                raise ControlError("invalid_params", "expected_revision must be a non-negative integer", status=400)
            source_id = self._trusted_source_id(principal, operation.get("request"))
            if not source_id or source_id == "control":
                raise ControlError(
                    "forbidden",
                    "session.prompt.set requires a trusted non-control plugin source",
                    status=403,
                )
            meta = self.manager._load_metadata(sid) or {}
            meta_origin = str(meta.get("origin") or "").strip()
            if meta_origin and meta_origin != "control":
                if meta_origin != source_id and not meta_origin.startswith(source_id + ":"):
                    raise ControlError(
                        "forbidden",
                        "Session belongs to another source; cannot update system_prompt",
                        status=403,
                    )
            elif not self._created_by_matches_source(meta.get("created_by", ""), source_id):
                raise ControlError(
                    "forbidden",
                    "Session origin is missing and created_by does not match this plugin; please create a new session",
                    status=403,
                )
            result = self.configs.update_system_prompt(sid, p["system_prompt"], p["expected_revision"])
            return {**result, "effective_from": "next_turn"}
        if method == "session.fork":
            result = await asyncio.to_thread(self.manager.branch_session_at_event_index, sid, int(p.get("before_index", self.manager.get_ui_event_count(sid))),
                                            branch_after_seq=p.get("after_seq"))
            if not result or result.get("ok") is False:
                raise ControlError("fork_failed", "Unable to fork at this history position", status=409, details=result)
            child = result["session_id"]
            cfg = self.configs.get(sid)["config"]
            self.configs.update(child, cfg, self.configs.get(child)["revision"])
            return result
        if method == "session.update":
            if any(field in p for field in ("model_profile_id", "reasoning_effort")):
                self.authorize(principal, "session.config.update", p)
            unknown = set(p) - {"session_id", "name", "pinned", "favorite", "todo", "work_dir", "model_profile_id",
                                "reasoning_effort", "shared"}
            if unknown:
                raise ControlError("invalid_params", "Unsupported session fields")
            if "shared" in p:
                meta = self.manager._load_metadata(sid) or {}
                owner = str(meta.get("created_by") or "")
                if not principal.admin and owner and owner != str(principal.id):
                    if owner != str((self._actor_fields(principal, p) or {}).get("subject") or ""):
                        raise ControlError("scope_denied", "Only the creator can change sharing", status=403)
                await asyncio.to_thread(self.manager.set_session_shared, sid, bool(p["shared"]))
            for key, func in (("name", self.manager.set_session_name), ("pinned", self.manager.set_session_pinned), ("favorite", self.manager.set_session_favorite), ("todo", self.manager.set_session_todo)):
                if key in p:
                    await asyncio.to_thread(func, sid, p[key])
            if "work_dir" in p:
                if self.deps.is_stream_active(sid):
                    raise ControlError("session_busy", "Cannot change workspace during execution", status=409)
                self.check_workspace(principal, p["work_dir"])
                await asyncio.to_thread(self.manager.set_session_work_dir, sid, p["work_dir"])
            for key in ("model_profile_id", "reasoning_effort"):
                if key in p:
                    callback = self.callbacks.get(key)
                    if not callback:
                        raise ControlError("unsupported_backend", "Backend cannot update " + key, status=409)
                    await callback(sid, p[key])
            return {"session_id": sid, "session": self.manager.get_session_summary(sid)}
        if method in {"session.archive", "session.delete"}:
            if method == "session.delete" and not principal.admin:
                fields = self._actor_fields(principal, p)
                if fields:
                    meta = self.manager._load_metadata(sid) or {}
                    owner = str(meta.get("created_by") or "")
                    if owner and owner != fields["subject"]:
                        raise ControlError("scope_denied", "Deleting another identity's session requires the owner", status=403)
            if method == "session.delete" or p.get("archived", True):
                await self.stop_session(sid)
            if method.endswith("archive"):
                archived = p.get("archived", True)
                await asyncio.to_thread(self.manager.set_session_archived, sid, archived)
                if not archived:
                    self._request_dispatch()
            else:
                await asyncio.to_thread(self.manager.delete_session, sid)
            return {"session_id": sid, "ok": True}
        if method == "session.interrupt":
            await self.stop_session(sid)
            return {"session_id": sid, "stopped": True}
        if method == "session.steer":
            return await self._apply_steer(
                sid,
                {**p, "client_id": operation["id"]},
                user_content=operation["request"].get("_legacy_user_content"),
                source=self._resolve_run_source(operation, operation["request"]),
                target_run_id=(operation.get("result") or {}).get("target_run_id", ""),
            )
        if method == "session.steer.cancel":
            original = self.store.get_operation(p.get("client_id"))
            if not original or original["session_id"] != sid or (not principal.admin and original["principal"] != principal.id):
                raise ControlError("forbidden", "Steer belongs to another caller", status=403)
            from agent_loop import remove_session_steer
            return remove_session_steer(sid, client_id=p["client_id"])
        if method == "session.notice":
            if not isinstance(p.get("message"), str) or not p["message"].strip():
                raise ControlError("invalid_params", "Notice requires text")
            from runtime_v2.event_log import SessionEventLog
            events = SessionEventLog(self.manager.sessions_dir, self.manager._resolve_session_path)
            with events.session_transaction(sid):
                receipt = self.store.receipt(sid, operation["id"])
                if not receipt:
                    event = events._append_unlocked(sid, "ui_event", {"type": "status", "content": p["message"],
                                                    "operation_id": operation["id"]})
                    self.store.receipt(sid, operation["id"], {"seq": event.seq})
            return {"session_id": sid, "notice_written": True}
        if method == "approval.resolve":
            approval_id = str(p.get("approval_id") or "").strip()
            if not approval_id:
                raise ControlError("invalid_params", "approval_id is required")
            from human_interaction import (
                HumanInteractionConflict,
                HumanInteractionNotFound,
                HumanInteractionValidationError,
            )
            from security.approvals import resolve_approval

            try:
                outcome = await resolve_approval(
                    sid,
                    approval_id,
                    decision=p.get("decision", ""),
                    approve=p.get("approve"),
                    always=bool(p.get("always")),
                    scope=str(p.get("scope") or ""),
                    resolver={
                        "channel": "session_control",
                        "principal_id": principal.id,
                        "principal_name": principal.name,
                        "credential_kind": principal.credential_kind,
                    },
                    rejection_reason=str(p.get("rejection_reason") or ""),
                    expected_request_digest=str(p.get("request_digest") or ""),
                )
            except HumanInteractionNotFound as exc:
                raise ControlError("approval_not_pending", str(exc), status=404) from exc
            except HumanInteractionConflict as exc:
                raise ControlError("approval_conflict", str(exc), status=409) from exc
            except (HumanInteractionValidationError, ValueError) as exc:
                raise ControlError("invalid_params", str(exc), status=422) from exc
            if not outcome.ok:
                raise ControlError(
                    "approval_not_pending",
                    outcome.error or "approval is no longer pending",
                    status=outcome.status_code,
                    details={"approval": outcome.approval},
                )
            return {
                "ok": True,
                "session_id": sid,
                "approval_id": approval_id,
                "approval": outcome.approval,
                "recovered": outcome.recovered,
                "recovery_scheduled": outcome.recovery_scheduled,
            }
        if method == "device.revoke":
            device_id = str(p.get("device_id") or "").strip()
            if not device_id:
                raise ControlError("invalid_params", "device_id is required")
            revoked = await asyncio.to_thread(self.identities.remote.revoke_device, device_id)
            return {"ok": bool(revoked), "device_id": device_id}
        if method in {"session.export", "session.import"}:
            if not principal.admin:
                raise ControlError("forbidden", "Import/export requires an administrative identity", status=403)
            callback = self.callbacks.get(method)
            if not callback:
                raise ControlError("unsupported_backend", "Import/export adapter unavailable", status=409)
            return await asyncio.to_thread(callback, p)
        if method == "operation.cancel":
            target = self.store.get_operation(p.get("id") or p.get("operation_id"))
            if not target:
                raise ControlError("not_found", "Execution not found", status=404)
            if not principal.admin and target["principal"] != principal.id:
                raise ControlError("forbidden", "Execution belongs to another caller", status=403)
            self._check_schedule_operation(principal, target)
            if target["session_id"]:
                check_session(principal, target["session_id"], self.manager)
            if target["status"] == "queued":
                if self.store.update_operation(target["id"], expected="queued", status="cancelled", delivery="cancelled") and target["request"].get("_automation_id"):
                    self.monitors.wake(self.monitor_key)
            elif target["status"] == "applying" and target["id"] in self._pending_steers:
                self._cancel_auto_steer(target["session_id"], target["id"])
            elif target["status"] not in TERMINAL:
                self.mark_cancelled(target)
                self.manager.request_interrupt(target["session_id"], target["run_id"], reason="control_cancel")
            return {"cancel_requested": True, "execution_id": target["id"]}
        if method.startswith("config_preset."):
            return await self._preset(principal, method.split(".")[1], p, operation)
        if method.startswith("automation.") or method.startswith("event_source."):
            if self.engine is None:
                from .automation import AutomationService
                self.engine = AutomationService(self)
            return await self.engine.mutate(principal, method, p, operation)
        if method == "auth.logout":
            self.identities.revoke(p.get("token", ""))
            return {"logged_out": True}
        raise ControlError("method_not_found", "Unknown method: " + method, status=404)

    def check_workspace(self, principal, workspace):
        for policy in principal.delegated_policies:
            self.check_workspace(Principal("delegation", policy=policy), workspace)
        if principal.admin or principal.policy.get("scope") == "all":
            return
        roots = principal.policy.get("workspaces", []) if principal.policy.get("scope") == "workspaces" else [principal.policy.get("workspace")]
        if workspace_key(workspace) not in roots:
            raise ControlError("scope_denied", "Workspace is outside caller scope", status=403)

    async def _preset(self, principal, action, p, op):
        identity = p.get("id") or str(uuid.uuid5(uuid.UUID(op["id"]), "preset"))
        if action == "delete":
            self.require_document("presets", identity, principal)
            return {"deleted": self.store.delete("presets", identity)}
        if action == "apply":
            self.authorize(principal, "session.config.update", p)
            row = self.require_document("presets", identity, principal)
            if p.get("revision") is not None:
                version = self.store.get("preset_versions", identity + ":" + str(p["revision"]))
                if not version:
                    raise ControlError("not_found", "Preset version not found", status=404)
                row = version
            sid = p["session_id"]
            await self.validate_bindings(sid, row["config"])
            return self.configs.update(sid, row["config"], p.get("expected_revision"))
        cfg = validate_config(p.get("config"))
        if action == "update":
            self.require_document("presets", identity, principal)
            if "expected_revision" not in p:
                raise ControlError("revision_required", "expected_revision is required", status=409)
        row = self.store.put("presets", identity, {"name": str(p.get("name", "Preset")), "owner": principal.id, "config": cfg},
                             expected=0 if action == "create" else p["expected_revision"])
        self.store.put("preset_versions", identity + ":" + str(row["revision"]), {"config": cfg, "owner": principal.id,
                       "name": row["name"], "preset_id": identity, "preset_revision": row["revision"]}, expected=0)
        return row

    def _search(self, principal, params):
        service = self.callbacks.get("search")
        if not service:
            raise ControlError("unsupported_backend", "Search adapter unavailable", status=409)
        ctx = service.prepare({"q": params.get("query", ""), "scope": params.get("scope", "all"),
                               "phase": params.get("phase", "all"), "include_tools": params.get("include_tools", False),
                               "cursor": params.get("cursor")})
        # Filter before indexing or extracting any unauthorized transcript.
        rows = ctx.get("sessions", [])
        visible = []
        for row in rows:
            try:
                check_session(principal, row["id"], self.manager)
                visible.append(row)
            except ControlError:
                continue
        ctx["sessions"] = visible
        return {"events": list(service.search(ctx, threading.Event()))}

    @staticmethod
    def _resolve_run_source(op, p) -> str:
        explicit = str((p or {}).get("_run_source") or "").strip().lower()
        if explicit:
            return explicit
        if (p or {}).get("_automation_id"):
            return "automation"
        source_id = str(((p or {}).get("_source") or {}).get("id") or "").strip().lower()
        principal_id = str(((p or {}).get("_principal") or {}).get("id") or "").strip().lower()
        method = str((op or {}).get("method") or "")
        if method in {"session.send", "session.steer"}:
            if source_id in {"sugar-assistant", "feishu-transport"} or principal_id.startswith("sugar"):
                return "im"
            return source_id or "control"
        # session.continue / session.recover: inherit the originating chat turn's
        # source inside astream_events_continuation unless explicitly overridden.
        return ""

    async def _apply_steer(self, sid, params, *, user_content=None, source: str = "", target_run_id=""):
        message = str(params.get("message") or "").strip()
        if not message:
            raise ControlError("invalid_params", "message is required")
        if not self.deps.is_stream_active(sid):
            raise ControlError("session_not_running", "session is not running", status=409)
        mode = str(params.get("mode") or os.getenv("MYAGENT_STEER_MODE", "append")).strip().lower()
        if mode not in {"append", "interrupt"}:
            raise ControlError("invalid_params", "mode must be append or interrupt")
        client_id = str(params.get("client_id") or "").strip()
        if not client_id:
            raise ControlError("invalid_params", "client_id is required")
        from agent_loop import abort_session_steer_run, enqueue_session_steer, transition_session_steer
        from attachments.request_budget import walk_images

        ui_attachments = [block["attachment"] for block in walk_images(user_content)]
        result = enqueue_session_steer(
            sid,
            message,
            client_id=client_id,
            ui_content=str(params.get("ui_message") or message),
            source_run_id=str(params.get("source_run_id") or ""),
            target_run_id=target_run_id,
            mode=mode,
            source=source,
            promote_after_turn=True,
            user_content=user_content,
            ui_attachments=ui_attachments,
        )
        if not result.get("ok"):
            raise ControlError("steer_rejected", str(result.get("error") or "steer rejected"), details=result)
        item = result.get("item") if isinstance(result.get("item"), dict) else {}
        if result.get("deduplicated"):
            return {**result, "restart": False, "aborted": False}
        if str(item.get("mode") or mode) == "append":
            return {**result, "aborted": False, "restart": False}
        aborted = abort_session_steer_run(sid, reason="steer", expected_run_id=target_run_id)
        try:
            from agent_subagent import subagent_registry

            if subagent_registry.is_running(sid):
                return {**result, "aborted": bool(aborted), "restart": False}
        except Exception:
            pass
        if aborted:
            transitioned = transition_session_steer(sid, str(item.get("id") or ""), {"queued"}, "interrupting")
            if transitioned.get("ok"):
                result["item"] = transitioned.get("item")
        return {**result, "aborted": bool(aborted), "restart": False}

    def _cancel_auto_steer(self, sid, oid):
        from agent_loop import remove_session_steer
        if remove_session_steer(sid, client_id=oid).get("ok"):
            self.store.update_operation(oid, expected="applying", status="cancelled", delivery="cancelled")
            self._pending_steers.pop(oid, None)

    async def stop_session(self, sid):
        self.manager.request_interrupt(sid, reason="control_stop")
        for oid, (session_id, _) in list(self._pending_steers.items()):
            if session_id == sid:
                self._cancel_auto_steer(sid, oid)
        for op in self.store.operations(session_id=sid, status="queued", limit=1000):
            if op["method"] in {"session.send", "session.continue", "session.recover"}:
                self.store.update_operation(op["id"], expected="queued", status="cancelled", delivery="cancelled")
        for op in self.store.operations(session_id=sid, status="running", limit=1000):
            self.mark_cancelled(op)
        interrupt_cb = self.callbacks.get("interrupt_session")
        if callable(interrupt_cb):
            await interrupt_cb(sid, reason="control_stop")
            return
        self.manager.mark_session_unread_result(sid, status="failed")
        descendants = self.manager.list_subagent_descendants(sid)
        try:
            from agent_subagent import subagent_registry
            from session_lifecycle import cancel_run_tasks

            for child_sid in descendants:
                self.manager.request_interrupt(child_sid, reason="control_stop")
            await subagent_registry.cancel_for_parent(sid, also_ids=set(descendants))
            await cancel_run_tasks([sid, *descendants])
        except Exception:
            pass
        try:
            from session_event_bus import publish_session_event

            await publish_session_event(
                sid,
                {"type": "run_interrupted", "run_id": "", "reason": "control_stop", "ephemeral": True},
            )
        except Exception:
            pass
        try:
            from execution_services.integration import stop_execution

            await stop_execution([sid, *descendants], reason="control_stop")
        except ImportError:
            pass

    def mark_cancelled(self, operation):
        self.cancellations.setdefault(operation["id"], threading.Event()).set()
        self.store.update_operation(operation["id"], expected="running", status="cancelling")

    async def start(self):
        if self.task and not self.task.done():
            return
        self.loop = asyncio.get_running_loop()
        self.closing = False
        if self.resources.runtime.closed or (self.monitors.loop is not None and self.monitors.loop is not self.loop):
            if self.monitors._listener:
                from session_event_bus import remove_event_listener
                remove_event_listener(self.monitors._listener)
            self.resources.close()
            from .resources import ControlResources
            from .monitors import SharedMonitorHub
            self.resources = ControlResources(on_complete=self._runtime_ready)
            self.monitors = SharedMonitorHub(self.resources, enabled=self.monitor_enabled)
            self._dispatch_lock = asyncio.Lock()
        from .automation import AutomationService
        self.engine = self.engine or AutomationService(self)
        configure_repository(self.configs)
        for status in ("queued", "applying"):
            for op in self.store.operations(status=status, limit=1000):
                if op["created"] < self.created_at and op["method"] not in {"session.send", "session.continue", "session.recover"}:
                    target = (op.get("result") or {}).get("target_run_id")
                    if op["method"] == "session.steer" and target:
                        if status == "queued":
                            self.store.update_operation(op["id"], expected=status, status="applying")
                        self._pending_steers[op["id"]] = (op["session_id"], target)
                        continue
                    self.store.update_operation(op["id"], expected=status, status="unknown",
                        error={"code": "process_interrupted", "message": "Mutation outcome is unknown; inspect its target before retrying"})
        # A process restart must reconcile started work rather than replay it.
        reconcile = self.callbacks.get("reconcile_operations")
        if reconcile:
            # The host knows about other processes' fences and startup grace.
            await reconcile(self)
        else:
            for op in self.store.operations(status="running", limit=1000) + self.store.operations(status="cancelling", limit=1000):
                if not self.deps.is_stream_active(op["session_id"]):
                    self.store.update_operation(op["id"], expected=op["status"], status="unknown",
                        error={"code": "process_interrupted", "message": "Inspect or recover the original run"})
        await self.monitors.start()
        if self.monitor_key not in self.monitors.sources:
            # Deadlines and domain events wake this source directly; the
            # interval is only a safety net for clock jumps and external rows.
            self.monitors.subscribe(self.monitor_key, "@control", self._tick, interval=30.,
                events=("run_finished", "run_failed", "run_interrupted", "assistant_final_committed",
                        "subagent_finished", "subagent_failed", "user_turn_committed", "interaction_resolved", "lifecycle_changed"))
        self.engine.rearm()
        self.task = self.monitors.task
        self._request_dispatch()

    async def close(self):
        self.closing = True
        if self._dispatch_retry is not None:
            self._dispatch_retry.cancel()
            self._dispatch_retry = None
            self._dispatch_retry_at = None
        self._busy_retry_streak = 0
        dispatch, self._dispatch_task = self._dispatch_task, None
        if dispatch and dispatch is not asyncio.current_task():
            dispatch.cancel()
            await asyncio.gather(dispatch, return_exceptions=True)
        await self.monitors.close()
        self.task = None
        for sid, (task, op) in list(self.workers.items()):
            self.mark_cancelled(op)
            self.manager.request_interrupt(sid, op["run_id"], reason="backend_shutdown")
        if self.workers:
            await asyncio.wait([x[0] for x in self.workers.values()], timeout=5)
        if self.engine and self.engine._listener:
            from session_event_bus import remove_event_listener
            remove_event_listener(self.engine._listener)
            self.engine._listener = None
        if self.engine:
            self.engine.cancel_wake()
        self.resources.close()

    def _runtime_ready(self):
        self.monitors.wake(self.monitor_key)
        self._request_dispatch()

    def _request_dispatch(self):
        """Wake durable admissions without waiting for unrelated event bridging."""
        if self.closing or not self.loop or not self.loop.is_running():
            return
        self._dispatch_requested = True
        if self._dispatch_task and not self._dispatch_task.done():
            return
        async def drain():
            while self._dispatch_requested and not self.closing:
                self._dispatch_requested = False
                await self._dispatch_pending()
        self._dispatch_task = asyncio.create_task(drain(), name='control-dispatch-ready')
        def finished(task):
            if not task.cancelled():
                try:
                    task.result()
                except Exception:
                    log.exception('Immediate control dispatch failed; durable queue retained')
        self._dispatch_task.add_done_callback(finished)

    def _schedule_dispatch_retry(self, delay=.5):
        """Retry only while admitted work has a timed/transient blocker, never on parked or idle queues."""
        if self.closing or not self.loop or not self.loop.is_running():
            return
        delay = max(.05, float(delay))
        target = self.loop.time() + delay
        if self._dispatch_retry is not None:
            if self._dispatch_retry_at is not None and self._dispatch_retry_at <= target:
                return
            self._dispatch_retry.cancel()
        self._dispatch_retry_at = target
        self._dispatch_retry = self.loop.call_later(delay, self._dispatch_retry_fire)

    def _dispatch_retry_fire(self):
        self._dispatch_retry = None
        self._dispatch_retry_at = None
        self._busy_retry_streak = min(self._busy_retry_streak + 1, 4)
        self._request_dispatch()

    def _reap_workers(self):
        for sid, (task, operation) in list(self.workers.items()):
            if task.done():
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.exception("Control worker failed")
                self.workers.pop(sid, None)
                self.cancellations.pop(operation["id"], None)

    def _settle_auto_steer(self, oid, sid, target):
        """Only settle after the owner exits. No other run can claim this item."""
        from agent_loop import get_session_steer, transition_session_steer

        op = self.store.get_operation(oid)
        if not op or op["status"] != "applying":
            return
        result = op["result"]
        item = get_session_steer(sid, client_id=oid).get("item") or {}
        state = item.get("state")
        consumed = state == "consumed"
        if state in (None, "claimed"):
            # A crash can land between the durable user turn and the inbox
            # acknowledgement. Terminal rows can also age out of the inbox.
            from runtime_v2.event_log import SessionEventLog
            history = SessionEventLog(self.manager.sessions_dir, self.manager._resolve_session_path)
            steer_id = item.get("id") or (result.get("item") or {}).get("id")
            consumed = any(
                event.type == "user_turn_committed" and event.run_id == target
                and (event.payload.get("client_id") == oid
                     or (steer_id and event.payload.get("operation_id") == steer_id))
                for event in history.iter_events(sid)
            )
        if consumed:
            if state == "claimed":
                transition_session_steer(sid, item["id"], {"claimed"}, "consumed",
                                         expected_claimant=target, consumed_by=target)
            receipt = {**(result.get("item") or {}), **item, "state": "consumed"}
            self.store.update_operation(oid, expected="applying", status="succeeded", delivery="committed",
                                        result={**result, "item": receipt})
            return
        owner = self.store.operation_for_run(sid, target) or {}
        stopped = owner.get("status") in {"stopped", "cancelled", "cancelling"}
        if state in {"queued", "interrupting", "deferred", "claimed"}:
            # Persist the reason so a restart between cancellation and the
            # SQLite update can complete the handoff without a second input.
            changed = transition_session_steer(sid, item["id"], {state}, "cancelled",
                                               requeued=not stopped)
            if not changed["ok"]:
                raise RuntimeError("Steer changed while settling its owner")
        elif state == "cancelled" and not item.get("requeued"):
            stopped = True
        if stopped or state == "failed":
            self.store.update_operation(oid, expected="applying", status="cancelled" if stopped else "failed",
                                        delivery="cancelled" if stopped else "rejected",
                                        error={"code": "steer_not_delivered",
                                               "message": item.get("error") or "Follow-up was cancelled"})
            return
        self.store.requeue_auto_steer(oid, target)

    async def _dispatch_pending(self):
        async with self._dispatch_lock:
            if self.closing:
                return
            self._reap_workers()
            for oid, (sid, target) in list(self._pending_steers.items()):
                if sid in self.workers or self.deps.is_stream_active(sid):
                    continue
                try:
                    await asyncio.to_thread(self._settle_auto_steer, oid, sid, target)
                except Exception:
                    log.exception("Could not reconcile session follow-up %s", oid)
                    self._schedule_dispatch_retry(1.)
                else:
                    self._pending_steers.pop(oid, None)
            retry_delay = None
            busy_retry = False
            started_any = False
            for op in self.resources.fair.ordered(self.store.pending_heads())[:32]:
                if not self.resources.runtime.available():
                    break
                if op["session_id"] in self.workers:
                    continue
                outcome = await self._dispatch(op)
                if outcome == "bridge_more":
                    # A full bridge batch advanced the durable dedup cursor.
                    # Drain the next batch without another maintenance cycle.
                    self._request_dispatch()
                elif outcome == "started":
                    started_any = True
                elif isinstance(outcome, tuple) and outcome[0] == "retry":
                    if outcome[1] == "busy":
                        busy_retry = True
                    else:
                        delay = float(outcome[1])
                        retry_delay = delay if retry_delay is None else min(retry_delay, delay)
            if started_any or not busy_retry:
                self._busy_retry_streak = 0
            if busy_retry:
                # Active streams wake on run_finished/run_failed; bounded
                # backoff acts only as a safety net for non-bus stream locks.
                delay = min(2.0, 0.5 * (2 ** min(self._busy_retry_streak, 3)))
                retry_delay = delay if retry_delay is None else min(retry_delay, delay)
            if retry_delay is not None:
                self._schedule_dispatch_retry(retry_delay)

    async def _tick(self):
        if self.closing:
            return
        await self._dispatch_pending()
        await self.engine.tick()
        await self.adopt_followups()
        await self._dispatch_pending()

    async def _dispatch(self, op):
        trace = LocalOperationTrace('control_dispatch', session_id=op.get('session_id', ''), run_id=op.get('run_id', ''))
        with trace.bind():
            try:
                return await self._dispatch_operation(op)
            finally:
                trace.finish(slow_ms=100)

    def _missing_source_lifecycle(self, p):
        return bool(p.get("_source_lifecycle") and p.get("_source", {}).get("id") not in self.callbacks.get("source_before_run", {}))

    async def _dispatch_operation(self, op):
        from .resources import source_key
        sid = op["session_id"]
        p = op["request"]
        source = source_key(op)
        if self.closing or not self.resources.runtime.available(source):
            return "parked"
        task_id = p.get("_automation_id")
        if task_id and sum(not future.done() and item["request"].get("_automation_id") == task_id for future, item in self.workers.values()) >= self.resources.per_task:
            return "parked"
        token = None
        retry = self.store.get("dispatch_retries", op["id"]) or {}
        now = time.time()
        if retry.get("next_at", 0) > now:
            return ("retry", max(.05, retry["next_at"] - now))
        try:
            principal = Principal(**p["_principal"])
            with local_step('authorize'):
                self.authorize(principal, op["method"], p)
            if self._missing_source_lifecycle(p):
                return ("retry", 2.0)  # Restored domain inputs wait for their lifecycle adapter.
            with local_step('load_metadata'):
                meta = await self.resources.io.run("@dispatch", self.manager._load_metadata, sid)
            if self._missing_source_lifecycle(p):
                return ("retry", 2.0)
            if meta.get("archived"):
                return "parked"
            with local_step('pending_human'):
                pending = self.callbacks.get("pending_human", lambda _: 0)(sid)
            if pending:
                return "parked"
            if self.deps.is_stream_active(sid):
                return ("retry", "busy")
            if p.get("_respect_stop") and self.callbacks.get("manually_stopped", lambda _: False)(sid):
                self.store.update_operation(op["id"], status="cancelled", delivery="cancelled")
                return "done"
            if op["method"] != "session.send":
                from workflow_extensions import session_workflows
                job_notice = p.get("_source", {}).get("id") == "execution-tools" and p.get("_continuation_source") == "tool-jobs"
                child_notice = self._subagent_wakeup(principal, p)
                if not (job_notice or child_notice) and not self.manager.can_continue_react_session(sid) and not session_workflows.continuation_source(sid):
                    raise ControlError("nothing_to_continue", "Session has no unfinished turn or active workflow", status=409)
            if self.engine:
                with local_step('durable_event_bridge'):
                    bridging = await self.resources.io.run("@dispatch", self.engine._bridge_session, sid)
                if bridging:
                    return "bridge_more"  # Finish the durable dedup index before delivery.
            if self.store.receipt(sid, p.get("_legacy_followup_id", op["id"])):
                self.store.update_operation(op["id"], status="unknown", delivery="committed",
                    error={"code": "already_committed", "message": "Original input is committed; recover its run instead of resending"})
                return "done"
            cfg = op.get("snapshot") or resolve_config(from_metadata(meta), p.get("runtime_override"))
            if principal.runtime_ceiling:
                cfg = resolve_config(cfg, principal.runtime_ceiling)
            with local_step('validate_bindings'):
                await self.validate_bindings(sid, cfg)
            if p.get("_automation_id") and self.callbacks.get("manually_stopped", lambda _: False)(sid):
                return "parked"
            if self._missing_source_lifecycle(p):
                return ("retry", 2.0)
            with local_step('reserve_run'):
                token = await self.coordinator.reserve_async(sid, op["run_id"], pool=self.resources.io)
            if not token:
                return ("retry", "busy")
            if self._missing_source_lifecycle(p):
                self.coordinator.release(sid, token)
                return ("retry", 2.0)
            if p.get("_legacy_followup_id"):
                from agent_loop import transition_session_steer
                claimed = transition_session_steer(sid, p["_legacy_followup_id"], {"queued"}, "claimed",
                    claimed_by=op["run_id"], claimed_at=time.time(), replacement_run_id=op["run_id"])
                if not claimed.get("ok"):
                    self.coordinator.release(sid, token)
                    self.store.update_operation(op["id"], status="coalesced", delivery="coalesced")
                    return "done"
            if not self.store.update_operation(op["id"], expected="queued", expected_updated=op["updated"], status="running", snapshot=cfg):
                self.coordinator.release(sid, token)
                return "done"
            self.cancellations.setdefault(op["id"], threading.Event())
            from agent_async_runtime import shared_runs
            worker = self._run_async if shared_runs() else self._run
            future = self.resources.runtime.try_submit(source, worker, op, cfg, token)
            if future is None:
                self.coordinator.release(sid, token)
                self.store.update_operation(op["id"], expected="running", status="queued")
                return ("retry", .5)
            self.workers[sid] = (future, op)
            return "started"
        except asyncio.CancelledError:
            if token:
                self.coordinator.release(sid, token)
            raise
        except Exception as exc:
            if token:
                self.coordinator.release(sid, token)
            if getattr(exc, "code", "") == "work_pool_full":
                return ("retry", .5)
            transient = isinstance(exc, (TimeoutError, ConnectionError)) or getattr(exc, "code", "") in {"backend_unavailable", "provider_unavailable", "catalog_unavailable"}
            attempts = retry.get("attempts", 0) + 1
            if transient and attempts <= 3:
                backoff = float(2 ** (attempts - 1))
                self.store.put("dispatch_retries", op["id"], {"attempts": attempts, "next_at": time.time() + backoff,
                    "error": {"code": getattr(exc, "code", "temporary_dispatch_failure"), "message": str(exc)}})
                return ("retry", backoff)
            self.store.update_operation(op["id"], status="failed", delivery="rejected",
                                        error={"code": getattr(exc, "code", "dispatch_failed"), "message": str(exc)})
            return "done"

    def _run(self, op, cfg, token):
        """Compatibility entry for the blocking run pool."""
        asyncio.run(self._run_async(op, cfg, token))

    async def _run_async(self, op, cfg, token):
        try:
            # Set identity only after reservation. A parked or busy operation
            # must never replace the actor of a still-running user turn.
            request = op["request"]
            await asyncio.to_thread(self._apply_turn_actor, Principal(**request["_principal"]), request, op["session_id"])
            await self._run_owned(op, cfg)
        except BaseException as exc:
            await asyncio.to_thread(self.store.update_operation, op["id"], status="unknown", error={"code": "worker_interrupted", "message": str(exc)})
        finally:
            # 轮次结束即清身份：卡片、审计仍按当时的记录，但下一轮重新判定。
            from session_permissions import clear_turn_actor
            clear_turn_actor(op["session_id"])
            hook = self.callbacks.get("source_after_run", {}).get(op["request"].get("_source", {}).get("id"))
            if hook:
                try:
                    await asyncio.to_thread(
                        lambda: hook(op["session_id"], op["run_id"], self.store.get_operation(op["id"])))
                except Exception:
                    log.exception("Plugin result accounting failed")
            self.coordinator.release(op["session_id"], token)

    async def _run_owned(self, op, cfg):
        sid, p = op["session_id"], op["request"]
        final, failure = None, None
        committed = False
        cancellation = self.cancellations.setdefault(op["id"], threading.Event())
        if cancellation.is_set():
            await asyncio.to_thread(self.store.update_operation, op["id"], status="stopped")
            return
        preparation = LocalOperationTrace('control_run_prepare', session_id=sid, run_id=op['run_id'])
        preparation_logged = False
        def should_stop(s):
            return cancellation.is_set() or self.manager.is_interrupt_requested(s, op["run_id"])
        from runtime_v2.event_log import SessionEventLog
        events = SessionEventLog(self.manager.sessions_dir, self.manager._resolve_session_path)
        with preparation.step('history_tail'):
            tail = await asyncio.to_thread(events.read_latest, sid, 1)
        start_seq = tail[-1].seq if tail else 0
        turn_id = p.get("_legacy_followup_id", op["id"]) if op["method"] == "session.send" else op["run_id"]
        def committed_final():
            for event in events.iter_after_seq(sid, start_seq):
                if event.type == "assistant_final_committed" and event.run_id == op["run_id"] and event.payload.get("operation_id") == "final:" + turn_id:
                    return event.payload.get("ui_content", event.payload.get("content", ""))
            return None
        async def consume():
            nonlocal final, failure, committed
            run_source = self._resolve_run_source(op, p)
            if op["method"] == "session.send":
                generator = self.deps.astream_events(p["message"], session_id=sid, run_id=op["run_id"],
                    user_operation_id=p.get("_legacy_followup_id", op["id"]), ui_user_content=p.get("ui_message", p["message"]),
                    user_content=p.get("_legacy_user_content"),
                    should_stop=should_stop, run_source=run_source)
            else:
                generator = self.callbacks["continue"](sid, run_id=op["run_id"], require_pending_subagents=p.get("_require_pending_subagents", False),
                    continuation_source=p.get("_continuation_source", "session-control"), recovery_reason=p.get("_recovery_reason", "control_recovery" if op["method"].endswith("recover") else ""),
                    **({"subagent_batch": p["_subagent_batch"]} if self._subagent_wakeup(principal, p) else {}),
                    should_stop=should_stop, run_source=run_source)
            turn_complete = False
            async for event in generator:
                kind = event.get("type")
                if (kind is None and event.get("protocol") == "runtime_v2" and event.get("skip_ui")
                        and (event.get("runtime_event") or {}).get("type") == "user_turn_committed"):
                    kind = "user_turn_committed"
                if kind in {"final", "assistant_final_committed", "error", "run_failed", "run_interrupted"}:
                    op["_steer_closed"] = True
                if not turn_complete and kind in {"run_started", "user_steer", "llm_response", "tool_pending", "tool_call", "approval_requested", "tool_approval_required", "question_requested", "final", "error", "run_failed"}:
                    value = copy.deepcopy(event)
                    if kind == "final":
                        answer = await asyncio.to_thread(committed_final)
                        if answer is None:
                            continue
                        value["content"] = answer
                        turn_complete = True
                    for field in ("content", "result"):
                        if kind not in {"final", "llm_response"} and isinstance(value.get(field), str):
                            value[field] = value[field][:64000]
                    value = json.loads(json.dumps(value, ensure_ascii=False, default=str))
                    if kind not in {"final", "llm_response"} and len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 256 * 1024:
                        value = {k: v for k, v in value.items() if k in {"type", "tool", "tool_call_id", "approval_id", "execution_status", "content"}}
                        value["result"] = "[Large tool payload omitted from operation transport]"
                    value["run_id"] = op["run_id"]
                    await asyncio.to_thread(self.store.append_operation_event, op["id"], value)
                    if kind in {"approval_requested", "tool_approval_required", "question_requested"} and p.get("_automation_id"):
                        self.monitors.wake(self.monitor_key)
                if kind in {"user", "user_turn_committed"}:
                    committed = True
                    await asyncio.to_thread(self.store.update_operation, op["id"], delivery="committed")
                if kind in {"final", "assistant_final_committed"} and final is None:
                    final = event.get("content", event.get("payload", {}).get("content", ""))
                if kind in {"error", "run_failed"}:
                    failure = str(event.get("content") or event.get("error") or "Run failed")
        try:
            principal = Principal(**p["_principal"])
            def authority():
                if cancellation.is_set():
                    raise ControlError("execution_cancelled", "Execution was cancelled", status=403)
                self.authorize(principal, op["method"], p)
            with preparation.step('clear_interrupt'):
                await asyncio.to_thread(self.manager.clear_interrupt, sid, op["run_id"])
            turn_principal = await asyncio.to_thread(self._turn_principal, principal, p, sid)
            with runtime_scope(sid, cfg, authority, turn_principal):
                from contextlib import ExitStack
                with ExitStack() as scopes:
                    if p.get("_automation_id") and op["method"] == "session.send":
                        from agent_subagent_schedule import scheduled_delivery
                        scopes.enter_context(scheduled_delivery(self.store, op, turn_principal, cfg))
                    if p.get("_run_scope_context"):
                        from agent_loop import set_run_tool_scope, clear_run_tool_scope
                        scope = set_run_tool_scope(sid, run_id=op["run_id"], context=p["_run_scope_context"])
                        scopes.callback(clear_run_tool_scope, sid, scope)
                    hook = self.callbacks.get("source_before_run", {}).get(p.get("_source", {}).get("id"))
                    if self._subagent_wakeup(principal, p) and not hook:
                        raise ControlError("forbidden", "Subagent batch verifier unavailable", status=403)
                    if hook:
                        with preparation.step('source_before_run'):
                            await asyncio.to_thread(hook, sid, op["run_id"], {**p, "_operation_id": op["id"]})
                    preparation.finish(slow_ms=100)
                    preparation_logged = True
                    await consume()
            # Only this operation's durable turn can complete its execution.
            final = await asyncio.to_thread(committed_final)
            stopped = should_stop(sid)
            status = "succeeded" if final is not None else "stopped" if stopped else "failed" if failure else "unknown"
            await asyncio.to_thread(self.store.update_operation, op["id"], status=status, result={"content": final, "turn_id": turn_id},
                                        error={"code": "run_failed", "message": failure} if failure and final is None else None)
        except BaseException as exc:
            if not preparation_logged:
                preparation.finish(slow_ms=100)
            final = await asyncio.to_thread(committed_final)
            await asyncio.to_thread(self.store.update_operation, op["id"], status="succeeded" if final is not None else "coalesced" if getattr(exc, "code", "") == "intent_obsolete" else "stopped" if cancellation.is_set() else "interrupted" if isinstance(exc, asyncio.CancelledError) else "failed",
                result={"content": final, "turn_id": turn_id}, error=None if final is not None else {"code": "run_failed", "message": str(exc)})

    async def adopt_followups(self):
        """Consume accepted browser followups even when the browser has left."""
        state = self.callbacks.get("followup_state")
        if not state:
            return
        remaining = self.legacy_scan_at - time.monotonic()
        if remaining > 0:
            if getattr(self, "monitors", None):
                self.monitors.wake_in(self.monitor_key, remaining + .05)
            return
        self.legacy_scan_at = time.monotonic() + 2
        from agent_loop import list_session_steers
        busy_sessions = set(self.workers)

        def read_candidates():
            # Directory resolution, queue locks and file reads can stall for
            # seconds on Windows. Keep the whole scan off the HTTP loop, not
            # just the readiness check for the rare nonempty queue.
            candidates = []
            for session in self.manager.list_sessions(include_archived=False):
                sid = session["id"]
                if sid in busy_sessions:
                    continue
                entries = [item for item in list_session_steers(sid).get("items", [])
                           if item.get("after_turn") and item.get("state") == "queued"]
                if entries:
                    candidates.append((sid, entries))
            return candidates

        candidates = await self.resources.io.run("@followups", read_candidates)
        self.legacy_scan_at = time.monotonic() + 2
        for sid, entries in candidates:
            if sid in self.workers:
                continue
            # The readiness callback can rebuild historical UI projections.
            # No queued followup means there is nothing to admit or recover.
            if not entries or await self.resources.io.run("@followups", state, sid) != "ready":
                continue
            for item in entries:
                principal = Principal("webui:" + sid, "Accepted WebUI followup", False,
                    {"scope": "self", "current_session": sid, "capabilities": ["read", "session.send"]}, "webui")
                params = {"session_id": sid, "message": str(item.get("content") or ""),
                          "ui_message": item.get("ui_content", item.get("content", "")),
                          "_legacy_followup_id": item["id"], "_legacy_user_content": item.get("user_content")}
                await self.execute(principal, "session.send", params, idempotency_key="followup:" + item["id"])
                break

    def subscribe(self, sid, *, replay_recent=True):
        from session_event_bus import subscribe_session_events
        return subscribe_session_events(sid, replay_recent=replay_recent)
